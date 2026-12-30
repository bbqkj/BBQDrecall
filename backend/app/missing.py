"""失效索引的两件事：快速核对（只读） + 更新现有索引（改名 / 移动 / 删除）。

**快速核对** `quick_check()`：把索引里记录的路径，和磁盘上真实存在的文件对一遍。
不重扫目录树、不重新编码、不改库、不动磁盘 —— 纯只读。

为什么快（本机实测，267707 条索引 / 9894 个目录）：

| 做法 | 耗时 | 每个文件 |
|---|---|---|
| 逐个 `os.path.lexists` | **147.7 s** | 551 us（每次都要走一遍 Win32 调用 + 杀软文件过滤） |
| 按父目录 `os.scandir` | **0.88 s** | 3.9 us（一次列出整个目录的条目，再本地做集合比对） |

也就是 **快 ~168 倍**。多线程反而更慢（8 线程 1.9 s、16 线程 2.2 s，
全是 GIL 与线程调度开销），所以这里就是单线程顺序扫。

顺带免费检出的第二类「无用索引」：
目录条目里本来就带 `st_size`（Windows 上 `DirEntry.stat()` 直接读
`FindFirstFile` 返回的缓存，不会多一次系统调用），所以「文件还在、
但大小和索引里对不上 → 这份索引是旧的、该重建」也能一并报出来，零额外开销。

**更新现有索引** `plan_update()` / `apply_update()`（见文件后半段）：
在核对的基础上把「改名 / 移动 / 删除」真的同步回库里 —— 改名与移动只改
`files.path`（帧与向量原样保留，不重新编码），删除只把状态改成 missing。
磁盘文件一个都不动。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import config as cfgmod


def _item(r: Any, reason: str) -> Dict[str, Any]:
    p = str(r["path"])
    return {
        "id": int(r["id"]),
        "source": str(r["source"]),
        "path": p,
        "name": os.path.basename(p),
        "kind": str(r["kind"]),
        "size": int(r["size"] or 0),
        "n_frames": int(r["n_frames"] or 0),
        "status": str(r["status"]),
        "reason": reason,          # gone / dir_gone / size
    }


def quick_check(con, source: str = "", limit: int = 500) -> Dict[str, Any]:
    """对一遍磁盘，返回「已消失」和「内容变了」两类清单。只读，不改任何状态。

    source 非空时只查这一个语料来源（用于拔了某块盘、只想核这一块的情况）。
    limit 限制明细返回条数（总数仍然完整给出）。
    """
    t0 = time.perf_counter()
    limit = max(1, min(5000, int(limit or 500)))

    sql = ("SELECT id, source, path, kind, size, n_frames, status FROM files"
           " WHERE status <> 'missing'")
    args: Sequence[Any] = ()
    if source:
        sql += " AND source = ?"
        args = (source,)
    rows = con.execute(sql, args).fetchall()

    # 按父目录分组 —— 这一步是提速的关键：一个目录只开一次
    groups: Dict[str, List[Any]] = {}
    for r in rows:
        groups.setdefault(os.path.dirname(str(r["path"])), []).append(r)

    gone: List[Tuple[Any, str]] = []
    changed: List[Tuple[Any, str]] = []
    dead_dirs: List[str] = []

    for d, rs in groups.items():
        try:
            with os.scandir(d) as it:
                sizes: Dict[str, int] = {}
                for e in it:
                    try:
                        sizes[e.name.lower()] = e.stat().st_size
                    except OSError:                     # 条目读属性失败 → 当它不可用
                        sizes[e.name.lower()] = -1
        except OSError:
            # 整个目录都读不到（被删 / 盘没插 / 权限）→ 下面这些文件必然失效
            dead_dirs.append(d)
            gone.extend((r, "dir_gone") for r in rs)
            continue
        for r in rs:
            name = os.path.basename(str(r["path"])).lower()
            got = sizes.get(name)
            if got is None:
                gone.append((r, "gone"))
            elif got >= 0 and int(r["size"] or 0) and got != int(r["size"]):
                changed.append((r, "size"))

    gone.sort(key=lambda t: (str(t[0]["source"]), str(t[0]["path"])))
    changed.sort(key=lambda t: (str(t[0]["source"]), str(t[0]["path"])))

    by_source: Dict[str, Dict[str, int]] = {}
    for r, _why in gone:
        s = by_source.setdefault(str(r["source"]), {"gone": 0, "changed": 0})
        s["gone"] += 1
    for r, _why in changed:
        s = by_source.setdefault(str(r["source"]), {"gone": 0, "changed": 0})
        s["changed"] += 1

    already = int(
        con.execute("SELECT COUNT(*) FROM files WHERE status='missing'").fetchone()[0]
    )
    elapsed = (time.perf_counter() - t0) * 1000.0
    return {
        "checked": len(rows),
        "dirs": len(groups),
        "gone_total": len(gone),
        "changed_total": len(changed),
        "gone": [_item(r, why) for r, why in gone[:limit]],
        "changed": [_item(r, why) for r, why in changed[:limit]],
        "dead_dirs": dead_dirs[:20],
        "dead_dirs_total": len(dead_dirs),
        "by_source": by_source,
        "already_missing": already,
        "source": source,
        "elapsed_ms": round(elapsed, 1),
    }


def mark_missing(con, paths: Sequence[str]) -> int:
    """把这些路径标成失效（status='missing'）。只改状态，不删索引、不动磁盘。"""
    now = time.time()
    n = 0
    chunk: List[Tuple[float, str]] = []
    for p in paths:
        p = str(p or "")
        if not p:
            continue
        chunk.append((now, p))
        if len(chunk) >= 500:
            n += con.executemany(
                "UPDATE files SET status='missing', err='快速检索：文件已不存在', done_at=?"
                " WHERE path=? AND status<>'missing'",
                chunk,
            ).rowcount
            chunk = []
    if chunk:
        n += con.executemany(
            "UPDATE files SET status='missing', err='快速检索：文件已不存在', done_at=?"
            " WHERE path=? AND status<>'missing'",
            chunk,
        ).rowcount
    con.commit()
    return int(n)


# ---------------- 更新现有索引：改名 / 移动 / 删除 ----------------
#
# 和 quick_check 的分工：quick_check 只回答「还在不在」；这里多做一步 ——
# 对每条「路径已不在磁盘上」的索引，试着在磁盘上把它的新位置找回来（改名 / 移动），
# 找不回来才算真的被删了。
#
# 认领判据沿用 db.find_moved / db.upsert_file 那一套，四条都满足才认：
#   · 大小完全相同（字节相等，且 > 0）
#   · 修改时间相差 ≤ MTIME_TOL 秒
#   · 媒体类型一致（图片不会去认领一个视频）
#   · 这个磁盘文件还没被索引里别的记录认领（一条磁盘文件只能被认领一次）
# 多个候选时优先「同一个目录」（= 改名），其次「同名」（= 移动）。
#
# 代价：这里要真的走一遍来源目录树（而不是只 scandir 索引里出现过的目录），
# 本机实测 11602 个目录 / 269179 个文件约 5 秒（冷盘首跑会慢些）。
# 换来的是「文件搬到别的文件夹去了」也能认出来 —— 只扫索引目录是发现不了的。
#
# 只改元数据（files.path / source / status），**不删帧、不动向量、不碰磁盘**。

MTIME_TOL = 1.0     # 认领时的修改时间容差（秒）；与 db.find_moved 的 0.5 同量级，略放宽
SIZE_TOL = 0.5      # 判定「内容变了」的时间容差，对齐 db.upsert_file


def _kind_of(name: str) -> str:
    ext = os.path.splitext(str(name))[1].lower()
    if ext in cfgmod.IMAGE_EXT:
        return "image"
    if ext in cfgmod.VIDEO_EXT:
        return "video"
    return ""


def _norm(p: Any) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _walk_roots(roots: Sequence[Tuple[str, str]], follow: bool = False):
    """自己走来源目录树：每层 scandir 一次列全（Windows 上 DirEntry.stat() 免费带 size/mtime）。

    yield (目录, entries)；目录读不到时 entries 为 None，上层据此判定「整个目录失效」。
    跳过系统目录 / 隐藏目录（与 ingest.iter_media 同一套 SKIP_DIRS），同一个目录只走一次
    （来源目录互相嵌套时不会重复扫）。
    """
    seen: set = set()
    stack = [str(p) for _n, p in roots]
    while stack:
        d = stack.pop()
        k = _norm(d)
        if k in seen:
            continue
        seen.add(k)
        try:
            entries: Optional[List[Any]] = list(os.scandir(d))
        except OSError:
            entries = None
        yield d, entries
        if entries is None:
            continue
        for e in entries:
            try:
                if e.name in cfgmod.SKIP_DIRS or e.name.startswith("."):
                    continue
                if e.is_dir(follow_symlinks=follow):
                    stack.append(e.path)
            except OSError:
                continue


def _source_for(path: str, roots: Sequence[Tuple[str, str]]) -> str:
    """新路径落在哪个来源目录下（嵌套时取最长匹配）；都不在就返回空串（保留原来源）。"""
    p = _norm(path)
    best, bl = "", -1
    for name, root in roots:
        r = _norm(root)
        if (p == r or p.startswith(r + os.sep)) and len(r) > bl:
            best, bl = name, len(r)
    return best


def delete_cap(checked: int) -> int:
    """一次最多允许标记多少「已删除」。

    安全阀：硬盘没插 / 盘符变了 / 整个目录被移走时，几十万条索引会一起变成
    「文件不在磁盘上」，无脑照做等于把几小时的索引全扔了。超过这个数就要求
    调用方显式 force（界面上是二次确认）。
    """
    return max(300, int(int(checked or 0) * 0.1))


def plan_update(
    con,
    roots: Sequence[Tuple[str, str]],
    source: str = "",
    follow: bool = False,
) -> Dict[str, Any]:
    """只读：把索引和磁盘对一遍，给出「改名 / 移动 / 已删除（+ 内容变了）」四类清单。

    roots 是**全部**来源的 (来源名, 目录) 列表 —— 目录树整个走一遍，用来给
    「找不到的那些索引」找新位置。`source` 只用来筛「这次处理哪一批索引记录」，
    不影响走哪些目录：不然「文件搬到了别的来源目录下」会被误判成删除。

    返回的清单是**全量**的（不截断），界面要显示前 N 条请再调 sample()。
    """
    t0 = time.perf_counter()
    sql = ("SELECT id, source, path, kind, size, mtime, n_frames, status FROM files"
           " WHERE status <> 'missing'")
    args: Sequence[Any] = ()
    if source:
        sql += " AND source = ?"
        args = (source,)
    rows = con.execute(sql, args).fetchall()

    # 只有「本次范围内」的来源才报读不到：指定了 source 就只报它自己，
    # 免得无关的盘没插也跳出来吓人。
    offline = [str(p) for n, p in roots
               if not Path(p).is_dir() and (not source or str(n) == source)]
    off_names = {str(n) for n, p in roots if not Path(p).is_dir()}
    live = [(n, p) for n, p in roots if Path(p).is_dir()]
    live_norm = [_norm(p) for _n, p in live]

    # 索引按父目录分组（和 quick_check 同一个思路：一个目录只开一次）
    index: Dict[str, Dict[str, Any]] = {}
    offline_rows = 0                # 所属来源这次读不到（硬盘没插 / 盘符变了）
    orphan = 0                      # 不属于任何「在线来源」的记录（来源被停用 / 路径被移出配置）
    in_live: Dict[str, bool] = {}
    for r in rows:
        if str(r["source"]) in off_names:
            offline_rows += 1
            continue
        d = os.path.dirname(str(r["path"]))
        dn = _norm(d)
        ok = in_live.get(dn)
        if ok is None:
            ok = any(dn == lr or dn.startswith(lr + os.sep) for lr in live_norm)
            in_live[dn] = ok
        if not ok:
            orphan += 1
            continue
        rec = index.get(dn)
        if rec is None:
            rec = index[dn] = {"dir": d, "names": {}, "rows": []}
        rec["names"][os.path.basename(str(r["path"])).lower()] = r
        rec["rows"].append(r)

    gone: List[Tuple[Any, str]] = []       # (row, 原因)：磁盘上找不到
    changed: List[Tuple[Any, int, float]] = []   # (row, 新大小, 新时间)：还在但内容变了
    free: Dict[int, List[Dict[str, Any]]] = {}   # 大小 -> 待认领的磁盘文件（改名/移动的候选池）
    dead_dirs: List[str] = []
    visited: set = set()
    n_entries = 0

    def consider(dn: str, rec: Optional[Dict[str, Any]], named: Dict[str, Any]) -> None:
        """一个有内容的目录走完后的判定：哪些记录找不到、哪些变了、哪些文件待认领。"""
        idx_names = rec["names"] if rec else {}
        for nm, e in named.items():
            if nm in idx_names:
                continue                     # 索引已认领，不进候选池
            k = _kind_of(e.name)
            if not k:
                continue
            try:
                st = e.stat()
            except OSError:
                continue
            sz = int(st.st_size)
            if sz <= 0:
                continue
            free.setdefault(sz, []).append(
                {"path": e.path, "name": nm, "dir": dn, "mtime": float(st.st_mtime),
                 "kind": k, "used": False}
            )
        if not rec:
            return
        for r in rec["rows"]:
            e = named.get(os.path.basename(str(r["path"])).lower())
            if e is None:
                gone.append((r, "gone"))
                continue
            try:
                st = e.stat()
            except OSError:
                gone.append((r, "gone"))     # 条目读属性失败 → 当它不可用（与 quick_check 同口径）
                continue
            isz = int(r["size"] or 0)
            imt = float(r["mtime"] or 0)
            if isz and int(st.st_size) != isz:
                changed.append((r, int(st.st_size), float(st.st_mtime)))
            elif imt and abs(float(st.st_mtime) - imt) > SIZE_TOL:
                changed.append((r, int(st.st_size), float(st.st_mtime)))

    for d, entries in _walk_roots(live, follow):
        dn = _norm(d)
        visited.add(dn)
        rec = index.get(dn)
        if entries is None:
            dead_dirs.append(d)
            if rec:
                gone.extend((r, "dir_gone") for r in rec["rows"])
            continue
        named: Dict[str, Any] = {}
        for e in entries:
            named[e.name.lower()] = e
            n_entries += 1
        consider(dn, rec, named)

    # 目录树没走到的索引目录：多数是「整个目录被删了」；也可能是配置里已移除的来源，
    # 但那些记录上面已经按 orphan 排除了。这里单独 scandir 一次，判存在即可。
    for dn, rec in index.items():
        if dn in visited:
            continue
        try:
            with os.scandir(rec["dir"]) as it:
                named = {e.name.lower(): e for e in it}
        except OSError:
            dead_dirs.append(rec["dir"])
            gone.extend((r, "dir_gone") for r in rec["rows"])
            continue
        consider(dn, rec, named)

    # ---- 认领：把「找不到」的记录和候选池配对 ----
    gone.sort(key=lambda t: (str(t[0]["source"]), str(t[0]["path"])))
    renamed: List[Dict[str, Any]] = []
    moved: List[Dict[str, Any]] = []
    deleted: List[Any] = []
    for r, why in gone:
        old_dir = _norm(os.path.dirname(str(r["path"])))
        old_name = os.path.basename(str(r["path"])).lower()
        size = int(r["size"] or 0)
        kind = str(r["kind"])
        mt = float(r["mtime"] or 0)
        hit = None
        cands = free.get(size) if size > 0 else None
        if cands:
            bi, br = -1, 9
            for i, c in enumerate(cands):
                if c["used"] or c["kind"] != kind:
                    continue
                if mt and abs(c["mtime"] - mt) > MTIME_TOL:
                    continue
                if c["dir"] == old_dir:
                    rank = 1                 # 同一目录 → 改名
                elif c["name"] == old_name:
                    rank = 2                 # 同名换个目录 → 移动
                else:
                    rank = 3                 # 改名 + 换目录
                if rank < br:
                    bi, br = i, rank
                    if rank == 1:
                        break                # 同目录已经是最好的，不用再挑
            if bi >= 0:
                cands[bi]["used"] = True     # 一个磁盘文件只能被认领一次
                hit = cands[bi]
        if hit is None:
            deleted.append(_item(r, why))
            continue
        same_dir = hit["dir"] == old_dir
        item = _item(r, "renamed" if same_dir else "moved")
        item["new_path"] = str(hit["path"])          # DirEntry 给的是磁盘上的真实大小写
        item["new_name"] = os.path.basename(str(hit["path"]))
        item["new_dir"] = os.path.dirname(str(hit["path"]))
        item["new_source"] = _source_for(str(hit["path"]), live) or str(r["source"])
        (renamed if same_dir else moved).append(item)

    changed_items = []
    for r, sz, mt in sorted(changed, key=lambda t: (str(t[0]["source"]), str(t[0]["path"]))):
        it = _item(r, "changed")
        it["disk_size"] = sz
        it["disk_mtime"] = mt
        changed_items.append(it)

    by_source: Dict[str, Dict[str, int]] = {}
    for r, _w in gone:
        s = by_source.setdefault(str(r["source"]), {"gone": 0, "changed": 0})
        s["gone"] += 1
    for r, _sz, _mt in changed:
        s = by_source.setdefault(str(r["source"]), {"gone": 0, "changed": 0})
        s["changed"] += 1

    return {
        "checked": len(rows),
        "dirs": len(index),
        "walked_dirs": len(visited),
        "entries": n_entries,
        "offline_sources": offline,
        "offline_rows": offline_rows,
        "orphan_rows": orphan,
        "renamed_total": len(renamed),
        "moved_total": len(moved),
        "deleted_total": len(deleted),
        "changed_total": len(changed_items),
        "delete_cap": delete_cap(len(rows)),
        "renamed": renamed,
        "moved": moved,
        "deleted": deleted,
        "changed": changed_items,
        "dead_dirs": dead_dirs[:20],
        "dead_dirs_total": len(dead_dirs),
        "by_source": by_source,
        "source": source,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


_LIST_KEYS = ("renamed", "moved", "deleted", "changed")


def sample(plan: Dict[str, Any], limit: int = 300) -> Dict[str, Any]:
    """把 plan 裁成界面要的那一份：明细只留前 limit 条，总数仍然完整给出。"""
    limit = max(1, min(5000, int(limit or 300)))
    out = {k: v for k, v in plan.items() if k not in _LIST_KEYS}
    for k in _LIST_KEYS:
        items = plan.get(k) or []
        out[k] = items[:limit]
        out[k + "_shown"] = len(out[k])
    return out


def apply_update(
    con,
    plan: Dict[str, Any],
    force: bool = False,
    record_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """把 plan 落到库里：改名/移动 = 改路径（帧与向量原样保留）、删除 = 标成 missing。

    只动 files 表：不删帧、不改向量、不碰磁盘。整个批处理在一个事务里，中途出错全部回滚。
    「已删除」数量超过 delete_cap 且没有 force 时拒绝执行（返回 blocked，什么都不改）。
    落库成功后把改动前的路径写进一份 JSON 记录，方便事后核对 / 手工回退。
    """
    renames = list(plan.get("renamed") or []) + list(plan.get("moved") or [])
    deleted = list(plan.get("deleted") or [])
    cap = int(plan.get("delete_cap") or delete_cap(plan.get("checked") or 0))

    base: Dict[str, Any] = {
        "renamed": plan.get("renamed_total", len(plan.get("renamed") or [])),
        "moved": plan.get("moved_total", len(plan.get("moved") or [])),
        "deleted": len(deleted),
        "changed": plan.get("changed_total", len(plan.get("changed") or [])),
        "delete_cap": cap,
        "blocked": False,
        "record": None,
    }
    if not renames and not deleted:
        base["applied"] = 0
        return base
    if len(deleted) > cap and not force:
        base["blocked"] = True
        base["applied"] = 0
        base["why"] = (f"要标记为失效的有 {len(deleted)} 个，超过安全阈值 {cap}。"
                       f"先确认硬盘都连着、目录没被整体挪走，再强制应用。")
        return base

    now = time.time()
    rec_rows: List[Dict[str, Any]] = []
    try:
        for it in renames:
            rec_rows.append({"id": int(it["id"]), "path": str(it["path"]),
                             "source": str(it["source"]), "status": str(it["status"])})
            con.execute("UPDATE files SET path=?, source=? WHERE id=?",
                        (str(it["new_path"]), str(it["new_source"]), int(it["id"])))
        for it in deleted:
            rec_rows.append({"id": int(it["id"]), "path": str(it["path"]),
                             "source": str(it["source"]), "status": str(it["status"])})
            con.execute("UPDATE files SET status='missing', err='更新索引：文件已不存在',"
                        " done_at=? WHERE id=?", (now, int(it["id"])))
        con.commit()
    except Exception:
        con.rollback()
        raise

    base["applied"] = len(renames) + len(deleted)
    if record_dir is not None:
        try:
            base["record"] = str(_write_record(Path(record_dir), plan, rec_rows, now))
        except Exception:
            base["record"] = None      # 记录写不出来不该让已经落库的改动算失败
    return base


def _write_record(record_dir: Path, plan: Dict[str, Any], rows: List[Dict[str, Any]],
                  now: float) -> Path:
    """把「改了哪些、改之前是什么」写一份 JSON，只留最近 20 份。"""
    record_dir.mkdir(parents=True, exist_ok=True)
    p = record_dir / ("update-record-" + time.strftime("%Y%m%d-%H%M%S") + ".json")
    p.write_text(json.dumps({
        "at": now,
        "at_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "renamed_total": plan.get("renamed_total", 0),
        "moved_total": plan.get("moved_total", 0),
        "deleted_total": plan.get("deleted_total", 0),
        "changed_total": plan.get("changed_total", 0),
        "changed": [{"id": it["id"], "path": it["path"], "disk_size": it.get("disk_size")}
                    for it in (plan.get("changed") or [])],
        "before": rows,          # 每条的 id / 原路径 / 原来源 / 原状态 —— 回退所需的最小信息
        "renamed": [{"id": it["id"], "path": it["path"], "new_path": it["new_path"]}
                    for it in (plan.get("renamed") or [])],
        "moved": [{"id": it["id"], "path": it["path"], "new_path": it["new_path"]}
                  for it in (plan.get("moved") or [])],
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    olds = sorted(record_dir.glob("update-record-*.json"))
    for old in olds[:-20]:
        try:
            old.unlink()
        except OSError:
            pass
    return p
