"""扫描 + 编码流水线。

scan()          只登记文件（很快），把变化过的文件重置为 pending
encode()        处理 pending 的图片，批量编码 → 写向量 → 标记 done
encode_videos() 处理 pending 的视频：抽帧（均匀采样）→ 编码 → 写帧/向量 → 标记 done
run()           三者串联，供网页上的「建立索引」按钮调用

每一步都可中断：中断后重跑会从 pending 继续，不会重复编码已完成的文件。

显存纪律：单个视频仍是「解码完 → 再编码」；并行只发生在抽帧段（多个 ffmpeg 解码
进程同时跑），CLIP 编码紧跟主线程串行，4GB 显存靠 ingest.video_workers 控制并发度。
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from . import config as cfgmod
from . import db
from . import video

log = logging.getLogger("drecall.ingest")

Progress = Optional[Callable[..., None]]

_SKIP_DIRS = cfgmod.SKIP_DIRS   # 与 missing 的目录树遍历共用一份（见 config.SKIP_DIRS）

# 判断「目录没变」时的 mtime 容差。
# ⚠️ 必须很小：往目录里新建一个文件，目录 mtime 只前进几毫秒（实测同一秒内是 62ms），
# 用文件那边的 0.5s 容差会把这种变化整个吃掉（2026-10-14 实测踩到）。
# NTFS 时间戳分辨率 100ns、float64 在 1.79e9 量级的精度约 0.24µs，1µs 足够稳。
_DIR_MTIME_EPS = 1e-6


def _emit(on_progress, stage: str, done: int, total: int, msg: str,
          eta: Optional[float] = None, finished: bool = False, note: str = "") -> None:
    """上报进度：stage 是阶段名（index/scan/image/video），eta 是预估剩余秒数，
    note 是给数字加的限定说明（例如总进度的「不含视频」）。"""
    if on_progress:
        on_progress(stage, done, total, msg, eta, finished, note)


def _like_under(root: Path) -> str:
    """SQL LIKE 模式：该目录及其子目录下的所有路径（! 作转义符，防路径里的 _ % 误配）。"""
    return db.like_under(str(root))


def _only_where(cfg: Dict[str, Any], only: str):
    """「单目录增量复查」的过滤条件：属于该来源，或物理上就在这个目录下。

    两个条件取并集是为了兼容目录有交集的情况——同一个文件只可能有一条记录
    （path 全局唯一），但它的 source 可能写的是先扫到的那个来源。
    """
    src = next(
        (s for s in cfgmod.sources(cfg, only_existing=False) if s["name"] == only), None
    )
    if src is None:
        raise RuntimeError(f"目录不存在或未启用：{only}")
    return "AND (source=? OR path LIKE ? ESCAPE '!')", [only, _like_under(src["path"])]


def _folder_where(folder) -> Tuple[str, List[str]]:
    """「只在这个文件夹之下」的过滤条件（大小写、'/' 与 '\\' 都不敏感）。

    库里 files.path 是从来源根 walk 出来的写法；拖入的文件夹路径大小写/斜杠可能
    不一样，所以两边都 lower()、把 '/' 统一成 os.sep，再做 LIKE 前缀匹配。
    """
    pat = _like_under(Path(folder)).lower()
    return "AND replace(lower(path), '/', ?) LIKE ? ESCAPE '!'", [os.sep, pat]


def _scope_where(cfg: Dict[str, Any], only: Optional[str] = None, folder: Optional[str] = None):
    """把「处理范围」翻译成 SQL 条件：folder 优先，其次来源名 only，都没有＝全库。"""
    if folder:
        return _folder_where(folder)
    if only:
        return _only_where(cfg, only)
    return "", []


def _source_for_path(cfg: Dict[str, Any], folder) -> Dict[str, Any]:
    """该文件夹属于哪个启用来源（前缀最长者优先）；不在任何来源里就抛中文错误。"""
    want = os.path.normcase(os.path.normpath(str(folder)))
    best: Optional[Dict[str, Any]] = None
    best_len = -1
    for s in cfgmod.sources(cfg, only_existing=False):
        root = os.path.normcase(os.path.normpath(str(s["path"])))
        if (want == root or want.startswith(root + os.sep)) and len(root) > best_len:
            best, best_len = s, len(root)
    if best is None:
        raise RuntimeError(
            f"这个文件夹不在任何来源目录里：{folder}（请在网页端把它加为来源）"
        )
    return best


def classify(path: Path, forced: str = "auto") -> str:
    ext = path.suffix.lower()
    if forced == "image":
        return "image" if ext in cfgmod.IMAGE_EXT else ""
    if forced == "video":
        return "video" if ext in cfgmod.VIDEO_EXT else ""
    if ext in cfgmod.IMAGE_EXT:
        return "image"
    if ext in cfgmod.VIDEO_EXT:
        return "video"
    return ""


def iter_media(root: Path, forced: str = "auto", follow: bool = False):
    for dirpath, dirnames, filenames in os.walk(root, followlinks=follow):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            if fn.startswith("."):
                continue
            p = Path(dirpath) / fn
            kind = classify(p, forced)
            if kind:
                yield p, kind


def _forget_dir_tree(con, path: str) -> None:
    """把一个目录及其所有子目录的缓存行删掉（目录从磁盘消失 / 改名时用）。"""
    stack = [path]
    while stack:
        p = stack.pop()
        row = db.dir_get(con, p)
        if row is not None:
            try:
                stack.extend(str(c) for c in json.loads(row["children"] or "[]"))
            except ValueError:
                pass
        con.execute("DELETE FROM dirs WHERE path=?", (p,))


def iter_media_cached(root: Path, forced: str, con, follow: bool = False,
                      full: bool = False, stats: Optional[Dict[str, int]] = None):
    """带「目录 mtime 缓存」的遍历：产出 (path, kind, cached, st)。

    cached=True  → **整个目录的 mtime 没变过**，此时 path 不是单个 Path，而是
                   「该目录下媒体文件的路径字符串清单」（list[str]），kind/st 均为 None。
                   调用方把它们批量塞进 seen 即可，**既不必 stat、也不必逐个构造 Path**。
                   ⚠️ 2026-10-14 改：原来是一个文件 yield 一次 Path(...)，profile 显示
                   全库 25.8 万次 Path() 累计 2.46s，是热缓存扫描里最大的一块白跑开销。
    cached=False → 目录变了 / 第一次见，是真枚举出来的单文件。path 是 Path，
                   st 是 os.scandir 顺手带回的 stat（Windows 上零系统调用，别再多打一次盘）。
                   调用方必须 stat（用 st 即可）并登记。

    为什么值：机械硬盘上把 25.8 万个文件逐个 stat 要 100s 量级；而「stat 约 1.2 万个
    目录 + 只枚举变动过的那几个」只要几秒。依据是 NTFS 目录 mtime 语义 —— 目录里
    「新建/删除/改名」任何直接子项都会更新该目录 mtime，深层变化只动那一层（实测）。
    盲区是「文件内容原地改写」（目录条目没变，目录 mtime 也不变），用 full=True 兜底。

    full=True：忽略缓存，每个目录都真枚举（会顺带把缓存刷成最新）。
    """
    root_str = str(root)
    stack: List[str] = [root_str]
    while stack:
        dpath = stack.pop()
        try:
            stt = os.stat(dpath)
        except OSError:
            _forget_dir_tree(con, dpath)      # 目录没了：清缓存，它的文件交给失效逻辑
            continue
        if stats is not None:
            # dirs_seen：这一轮真正 stat 到、并且缓存里有对应信息的目录数。
            # 用它区分「所有目录都命中缓存」和「一个目录都没走到」（来源根不可达）——
            # 后者不能用「dirs_scanned 没涨」推断出「没有任何变化」。
            stats["dirs_seen"] = stats.get("dirs_seen", 0) + 1

        row = None if full else db.dir_get(con, dpath)
        if row is not None and abs(float(row["mtime"]) - stt.st_mtime) <= _DIR_MTIME_EPS:
            if stats is not None:
                stats["dirs_skipped"] = stats.get("dirs_skipped", 0) + 1
            # 目录没变 ⇒ 直接子项集合没变 ⇒ 子目录清单和媒体清单都没变，照单收下
            try:
                kids = json.loads(row["children"] or "[]")
            except ValueError:
                kids = []
            try:
                items = json.loads(row["files"] or "[]")
            except ValueError:
                items = []
            stack.extend(str(k) for k in kids)
            # 整个目录一次交出（不是逐个 yield Path）：调用方只要路径字符串去塞 seen，
            # 逐个构造 Path 纯浪费 —— profile 实测 25.8 万次累计 2.46s。
            if items:
                yield [str(it[0]) for it in items], None, True, None
            continue

        if stats is not None:
            stats["dirs_scanned"] = stats.get("dirs_scanned", 0) + 1
        subdirs: List[str] = []
        found: List[Tuple[Path, str, Any]] = []     # (路径, 类型, scandir 带回的 stat)
        names: List[List[str]] = []                 # 进缓存的清单：[[path, kind], ...]
        try:
            with os.scandir(dpath) as it:
                for e in it:
                    name = e.name
                    if name.startswith("."):
                        continue
                    try:
                        is_dir = e.is_dir()
                    except OSError:
                        continue
                    if is_dir:
                        if name in _SKIP_DIRS:
                            continue
                        if not follow and e.is_symlink():
                            continue      # 与 os.walk(followlinks=False) 同口径：不进去
                        subdirs.append(e.path)
                    else:
                        k = classify(Path(e.path), forced)
                        if not k:
                            continue
                        try:
                            est = e.stat()          # Windows：直接来自目录枚举，不再打盘
                        except OSError:
                            continue
                        found.append((Path(e.path), k, est))
                        names.append([e.path, k])
        except OSError:
            continue

        if row is not None:
            try:
                stale = set(str(c) for c in json.loads(row["children"] or "[]"))
            except ValueError:
                stale = set()
            for gone in stale - set(subdirs):
                _forget_dir_tree(con, gone)       # 子目录被删/改名：连它的缓存一起清

        db.dir_put(con, dpath, stt.st_mtime, json.dumps(names, ensure_ascii=False),
                   json.dumps(subdirs, ensure_ascii=False))
        stack.extend(subdirs)
        for p, k, est in found:
            yield p, k, False, est


# ---------------- 扫描 ----------------

def scan(con, cfg: Dict[str, Any], on_progress: Progress = None, only: Optional[str] = None,
         folder: Optional[str] = None, full: bool = False) -> Dict[str, int]:
    """登记文件。only 指定来源名时只扫这一个目录（增量复查用）；
    folder 指定文件夹时只扫它下面（功能四：拖入文件夹更新索引）。

    full=False（默认）走「目录 mtime 缓存」：没变动过的目录直接跳过、不逐个 stat。
    实测全库 25.8 万文件 / 1.16 万目录：旧的全量遍历约 105s（冷）→ 目录缓存后**热缓存
    约 0.9s**（2026-10-14 又削掉两处白跑：命中目录不再逐个构造 Path、无目录变化时跳过
    失效检测，2.76s → 0.93s）。代价是发现不了「文件内容原地改写」。
    full=True 忽略缓存逐文件真比对（慢一次，也顺带把缓存刷新）。"""
    t_start = time.time()
    video_enabled = bool(cfg["ingest"].get("video_enabled"))
    follow = bool(cfg["ingest"].get("follow_symlinks"))
    srcs = cfgmod.sources(cfg)
    if only and not folder:
        srcs = [s for s in srcs if s["name"] == only]
        if not srcs:
            raise RuntimeError(f"目录不存在、已停用或路径不可访问：{only}")

    walk_root: Optional[Path] = None
    if folder:
        # 拖入的文件夹必须落在某个启用来源里；walk 根用「来源根 ＋ 相对路径」拼出来，
        # 让盘符大小写/斜杠跟配置一致（os.path.relpath 在 Windows 上逐段比较是不区分
        # 大小写的）——否则同一个文件会被登记成第二条记录。
        src0 = _source_for_path(cfg, folder)
        root = Path(str(src0["path"]))
        try:
            rel = os.path.relpath(str(folder), str(root))
        except ValueError:
            rel = "."
        walk_root = root if rel in (".", "") else root / rel
        if not walk_root.is_dir():
            raise RuntimeError(f"文件夹读不到（硬盘没插 / 盘符变了？）：{walk_root}")
        srcs = [{"name": src0["name"], "path": walk_root, "kind": src0["kind"]}]

    # folder 模式下先建「规范化路径 → 库里已有写法」对照表：拖入路径的大小写与磁盘
    # 不一致时，登记仍沿用库里原来那条写法，不插重复行（失效判定也按规范化键比较）。
    stored_by_key: Dict[str, str] = {}
    if folder:
        w0, a0 = _folder_where(walk_root)
        for rr in con.execute("SELECT path FROM files WHERE 1=1 " + w0, a0):
            stored_by_key[os.path.normcase(os.path.normpath(str(rr["path"])))] = str(rr["path"])

    st = {
        "scanned": 0, "new": 0, "changed": 0, "missing": 0, "moved": 0,
        "back": 0, "skipped_video": 0, "sources": len(srcs),
        "dirs_scanned": 0, "dirs_skipped": 0, "dirs_seen": 0, "cached": 0,
    }
    seen: set = set()
    for si, src in enumerate(srcs, 1):
        count = 0
        src_label = f"{src['name']} / {Path(folder).name}" if folder else src["name"]
        # 拖入文件夹（folder）走普通遍历：它本来是「定点重扫」，本来就该全看一遍，
        # 而且它登记完会把这个子树的缓存清掉（见下），交给下次建立索引重建。
        if folder:
            walker = ((p, k, False, None) for p, k in iter_media(src["path"], src["kind"], follow))
        else:
            walker = iter_media_cached(src["path"], src["kind"], con, follow, full, st)
        dirs_before = st["dirs_scanned"]
        seen_before = st["dirs_seen"]
        for path, kind, cached, est in walker:
            if cached:
                # 整个目录命中缓存：path 是「该目录媒体文件的路径清单」。
                # 一次批量塞进 seen，绝不逐个构造 Path / 逐个 set.add。
                batch = path
                seen.update(batch)
                n_batch = len(batch)
                count += n_batch
                st["scanned"] += n_batch
                st["cached"] += n_batch
                continue
            db_path = str(path)
            if folder:
                key = os.path.normcase(os.path.normpath(db_path))
                seen.add(key)
                db_path = stored_by_key.get(key, db_path)
            else:
                seen.add(db_path)
            count += 1
            st["scanned"] += 1
            fst = est
            if fst is None:                      # 普通遍历（folder 模式）：没有现成的 stat
                try:
                    fst = path.stat()
                except OSError:
                    continue
            if kind == "video" and not video_enabled:
                status, err = "skipped", "阶段2：视频索引未启用"
            else:
                status, err = "pending", None
            try:
                fid, action = db.upsert_file(
                    con, src["name"], db_path, kind, path.suffix.lower(),
                    fst.st_size, fst.st_mtime, status, err,
                )
            except Exception as e:
                log.warning("登记失败 %s: %s", path, e)
                continue
            if action == "new":
                # 移动/改名识别：同大小同修改时间、旧路径已消失 → 只改路径，不重编码
                # （文件名可以变了、也可以换到别的目录，见 db.find_moved）
                cand = db.find_moved(con, fst.st_size, fst.st_mtime, path.name, kind)
                if cand:
                    old = cand[0]
                    if int(old["n_frames"]) > 0:
                        mv_status, mv_err = "done", None
                    elif status == "skipped":
                        mv_status, mv_err = "skipped", err
                    else:
                        mv_status, mv_err = "pending", None
                    db.delete_file(con, fid)
                    db.move_file(
                        con, int(old["id"]), db_path, src["name"],
                        fst.st_size, fst.st_mtime, mv_status, mv_err,
                    )
                    st["moved"] += 1
                    # 文件名也不一样时用 WARNING：这是「改名 + 换目录」的新识别路径，
                    # 万一尺寸/时间戳撞车认错了，日志里一眼能看见
                    if Path(str(old["path"])).name.lower() != path.name.lower():
                        log.warning(
                            "识别为改名+移动（文件名不同，请留意）：%s → %s（沿用已索引 %d 帧）",
                            old["path"], path, int(old["n_frames"]),
                        )
                    else:
                        log.info(
                            "识别为移动：%s → %s（沿用已索引 %d 帧，不重新抽帧）",
                            old["path"], path, int(old["n_frames"]),
                        )
                    if old["status"] == "missing":
                        # 本轮刚被标成 missing（先扫到新位置、后扫旧目录），认领后要回退计数
                        st["missing"] = max(0, st["missing"] - 1)
                else:
                    st["new"] += 1
            elif action == "changed":
                st["changed"] += 1
            elif action == "missing":
                st["back"] += 1
            if status == "skipped":
                st["skipped_video"] += 1
            if on_progress and count % 500 == 0:
                _emit(on_progress, "scan", count, 0, f"扫描 {src_label}：已登记 {count} 个文件")
        con.commit()
        _emit(on_progress, "scan", count, count, f"扫描 {src_label} 完成：{count} 个媒体文件")

        # 本次扫描范围内、DB 里存在但目录里已消失的文件。
        # folder 模式下范围按「物理上在这个文件夹下」算（不限来源名），比较键也规范化，
        # 免得拖入路径的大小写/斜杠跟库里写法不同时被误判成「文件已不存在」。
        #
        # 「目录 mtime 一个都没变」⇒ 不可能有文件被新建/删除/改名（这三者都必然改所在
        # 目录的 mtime，而每一层目录都 stat 过了）⇒ 不可能有文件失效 ⇒ 这一遍整个跳过。
        # 全库 25.7 万行、0.4s 量级，且随文件数线性增长。
        # 用 dirs_seen 兜底：一个目录都没 stat 到（来源根不可达 / 已被移除）时**不能跳**，
        # 否则那个来源的行会永远留在 done、永远不会被标失效。
        fully_cached = (
            not folder
            and st["dirs_scanned"] == dirs_before
            and st["dirs_seen"] > seen_before
        )
        if fully_cached:
            log.debug("来源 %s：没有任何目录变化，跳过失效检测", src["name"])
        else:
            if folder:
                wm, am = _folder_where(walk_root)
                gone = con.execute("SELECT id, path, status FROM files WHERE 1=1 " + wm, am)
            else:
                gone = con.execute(
                    "SELECT id, path, status FROM files WHERE source=?", (src["name"],)
                )
            for r in gone:
                key = (
                    os.path.normcase(os.path.normpath(str(r["path"])))
                    if folder else str(r["path"])
                )
                if key in seen or r["status"] == "missing":
                    continue
                con.execute(
                    "UPDATE files SET status='missing', err='文件已不存在', done_at=? WHERE id=?",
                    (time.time(), r["id"]),
                )
                st["missing"] += 1
            con.commit()

    # 拖入文件夹（folder）这条路径是绕过缓存直接登记/改库的，它不会更新目录缓存 ——
    # 所以把这个子树的缓存清掉，交给下次「建立索引」重建。否则缓存里还是旧的清单，
    # 下次会把它当成「目录没变」而漏掉刚登记的新文件（那反而是错的）。
    if folder and walk_root is not None:
        db.dir_forget(con, str(walk_root))
        con.commit()

    w_pend, a_pend = _scope_where(cfg, only, folder)
    st["pending"] = int(
        con.execute("SELECT COUNT(*) FROM files WHERE status='pending'").fetchone()[0]
    )
    st["pending_image"] = int(
        con.execute(
            "SELECT COUNT(*) FROM files WHERE status='pending' AND kind='image' " + w_pend,
            a_pend,
        ).fetchone()[0]
    )
    st["pending_video"] = int(
        con.execute(
            "SELECT COUNT(*) FROM files WHERE status='pending' AND kind='video' " + w_pend,
            a_pend,
        ).fetchone()[0]
    )
    scope_txt = f"文件夹 {folder}" if folder else f"{st['sources']} 个目录"
    # 把「这次到底重新比对了多少文件」说明白。
    # 起因：用户连点几次按钮，看到「全量重扫」也慢，以为是缓存过期了 —— 其实全量重扫
    # 本来就是设计上「忽略缓存、逐文件比对」，慢是预期内的，且不会因为多跑几次变快
    # （实测 7.5s → 7.5s → 7.5s，见 tools/probe_full_rescan.py）。
    cache_txt = ""
    if st.get("dirs_seen"):
        if full:
            cache_txt = f"，全量重扫（忽略目录缓存）：{st['scanned']:,} 个文件逐个比对"
        elif st["dirs_scanned"]:
            re_cmp = st["scanned"] - st.get("cached", 0)
            cache_txt = (
                f"，目录缓存命中 {st['dirs_skipped']:,} 个"
                f"／重扫 {st['dirs_scanned']:,} 个目录、重新比对 {re_cmp:,} 个文件"
            )
        else:
            cache_txt = (
                f"，目录缓存全命中（{st['dirs_skipped']:,} 个目录），未逐文件比对"
            )
    _emit(
        on_progress, "scan", st["scanned"], st["scanned"],
        f"扫描完成：{scope_txt} / {st['scanned']} 个媒体文件"
        f"（新增 {st['new']}，变化 {st['changed']}，移动/改名 {st['moved']}，失效 {st['missing']}"
        f"{cache_txt}），耗时 {time.time() - t_start:.1f}s",
        finished=True,
    )
    return st


# ---------------- 编码 ----------------

def encode(
    con,
    cfg: Dict[str, Any],
    store,
    encoder,
    on_progress: Progress = None,
    retry_errors: bool = False,
    only: Optional[str] = None,
    folder: Optional[str] = None,
) -> Dict[str, int]:
    where, args = _scope_where(cfg, only, folder)
    if retry_errors:
        con.execute(
            "UPDATE files SET status='pending', err=NULL WHERE status='error' " + where, args
        )
        con.commit()

    rows = con.execute(
        "SELECT id, path FROM files WHERE status='pending' AND kind='image' "
        + where + " ORDER BY id",
        args,
    ).fetchall()
    total = len(rows)
    st = {"encoded": 0, "failed": 0, "total": total}
    if total == 0:
        _emit(on_progress, "image", 0, 0, "没有待编码的图片", finished=True)
        return st

    ids: List[int] = [int(r["id"]) for r in rows]
    paths: List[Path] = [Path(r["path"]) for r in rows]
    commit_every = max(1, int(cfg["ingest"].get("commit_every", 200)))
    since_commit = 0
    t0 = time.time()

    def on_batch(done: int, tot: int, vecs, hashes) -> None:
        nonlocal since_commit
        start = done - len(vecs)
        batch_ids = ids[start:done]
        slots: List[int] = []
        arrs: List[np.ndarray] = []
        good: List[int] = []
        for k, fid in enumerate(batch_ids):
            v = vecs[k]
            if v is None:
                db.mark_error(con, fid, "图片解码失败")
                st["failed"] += 1
                continue
            slot = db.add_frame(con, fid, None, hashes[k])
            slots.append(slot)
            arrs.append(v)
            good.append(fid)
        if slots:
            # 先落向量再标记 done：反过来的话崩溃会留下「done 但向量是 0」的坏数据
            store.put(np.asarray(slots, dtype=np.int64), np.stack(arrs))
            for fid in good:
                db.mark_done(con, fid, 1)
            st["encoded"] += len(slots)

        since_commit += len(batch_ids)
        if since_commit >= commit_every:
            con.commit()
            since_commit = 0
        if on_progress:
            el = max(0.001, time.time() - t0)
            rate = done / el
            left = (tot - done) / rate if rate > 0 else None
            _emit(on_progress, "image", done, tot, f"图片编码 {done}/{tot}（{rate:.1f} 张/秒）", eta=left)

    encoder.encode_paths(paths, on_batch=on_batch)
    con.commit()
    st["seconds"] = round(time.time() - t0, 1)
    _emit(
        on_progress, "image", total, total,
        f"图片编码完成：{st['encoded']} 张，用时 {st['seconds']} 秒"
        + (f"（失败 {st['failed']}）" if st["failed"] else ""),
        finished=True,
    )
    return st


# ---------------- 视频编码 ----------------

def _extract_task(path: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """工作线程：只做抽帧（ffmpeg 子进程 + PIL），不碰 DB、不碰 GPU 编码。"""
    try:
        got = video.extract(path, cfg)
        if not got["frames"]:
            raise RuntimeError("没有取到可用的帧")
        return {"ok": True, "got": got}
    except Exception as e:
        return {"ok": False, "err": e}


def encode_videos(
    con,
    cfg: Dict[str, Any],
    store,
    encoder,
    on_progress: Progress = None,
    only: Optional[str] = None,
    folder: Optional[str] = None,
) -> Dict[str, Any]:
    """视频：并行抽帧 → 主线程依次编码 → 写帧/向量 → 标记 done。

    抽帧耗时大头是每个视频固定要付的进程启动 / 解码等待，多个视频同时抽可以把
    这些固定开销重叠掉（ingest.video_workers，默认 2）；CLIP 编码与写库仍在主线程
    串行（GPU 只有一块，SQLite 连接也不跨线程共享），失败只影响该视频，语义与
    串行版完全一致，只是回收顺序按提交顺序。only 指定来源名时只处理该目录的视频；
    folder 指定文件夹时只处理它下面的视频。
    """
    where, args = _scope_where(cfg, only, folder)
    rows = con.execute(
        "SELECT id, path FROM files WHERE status='pending' AND kind='video' "
        + where + " ORDER BY id",
        args,
    ).fetchall()
    total = len(rows)
    st: Dict[str, Any] = {
        "videos": 0, "failed": 0, "frames": 0, "total": total,
        "decode_seconds": 0.0, "encode_seconds": 0.0,
    }
    if total == 0:
        _emit(on_progress, "video", 0, 0, "没有待编码的视频", finished=True)
        return st

    bs = max(1, int(getattr(encoder, "batch_size", 16) or 16))
    workers = max(1, min(8, int((cfg.get("ingest") or {}).get("video_workers", 2) or 1)))
    t_v0 = time.time()
    _emit(on_progress, "video", 0, total, f"视频 0/{total}：并行抽帧（{workers} 个同时）…")

    work = iter(rows)
    inflight: deque = deque()
    processed = 0

    def feed(pool: ThreadPoolExecutor) -> None:
        """补一个任务进流水线，没有剩余就什么都不做。"""
        for r in work:
            inflight.append((pool.submit(_extract_task, Path(r["path"]), cfg), r))
            return

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vdecode") as pool:
        for _ in range(workers):
            feed(pool)
        while inflight:
            fut, r = inflight.popleft()
            fid = int(r["id"])
            p = Path(r["path"])
            processed += 1
            feed(pool)  # 先补下一个任务，别让解码工人闲着
            # 预估剩余时间：前几个视频波动大（时长差很多），跑过 3 个再开始报
            el = max(0.001, time.time() - t_v0)
            rate = processed / el
            eta_left = ((total - processed) / rate) if (processed >= 3 and rate > 0) else None
            try:
                res = fut.result()
                if not res["ok"]:
                    raise res["err"]
                got = res["got"]
                frames = got["frames"]
                t_decode = float((got.get("seconds") or {}).get("total") or 0.0)

                slots: List[int] = []
                arrs: List[np.ndarray] = []
                t1 = time.time()  # 解码已结束，这时才碰 GPU 编码
                # 时长是抽帧时 probe 出来的（每个视频都要 probe 一次才能定时长布点），
                # 顺手存进 files.dur —— 以后「找出时长相同的视频」就不用再跑 ffprobe 了
                db.set_duration(con, fid, (got.get("info") or {}).get("duration"))
                for s in range(0, len(frames), bs):
                    chunk = frames[s : s + bs]
                    vecs = encoder.encode_images([im for _ts, im, _h in chunk])
                    for (ts, _im, h), v in zip(chunk, vecs):
                        slots.append(db.add_frame(con, fid, float(ts), h))
                        arrs.append(v)
                t_encode = time.time() - t1

                # 同图片：先落向量再标记 done
                store.put(np.asarray(slots, dtype=np.int64), np.stack(arrs))
                db.mark_done(con, fid, len(slots))
                con.commit()
            except Exception as e:
                log.warning("视频处理失败 %s: %s", p, e)
                con.rollback()  # 丢掉这个视频插了一半的帧行，重跑时干净
                db.mark_error(con, fid, f"{type(e).__name__}: {e}")
                con.commit()
                st["failed"] += 1
                _emit(
                    on_progress, "video", processed, total,
                    f"视频 {processed}/{total}：{p.name} 失败（{e}）",
                    eta=eta_left,
                )
                continue

            st["videos"] += 1
            st["frames"] += len(slots)
            st["decode_seconds"] += t_decode
            st["encode_seconds"] += t_encode
            _emit(
                on_progress, "video", processed, total,
                f"视频 {processed}/{total}：{p.name} → {len(slots)} 帧"
                f"（抽帧 {t_decode:.1f}s，编码 {t_encode:.1f}s，并行 {workers}）",
                eta=eta_left,
            )

    st["decode_seconds"] = round(st["decode_seconds"], 1)
    st["encode_seconds"] = round(st["encode_seconds"], 1)
    _emit(
        on_progress, "video", total, total,
        f"视频索引完成：{st['videos']} 个 / {st['frames']} 帧"
        f"（失败 {st['failed']}，抽帧 {st['decode_seconds']}s，编码 {st['encode_seconds']}s）",
        finished=True,
    )
    return st


def run(
    con,
    cfg,
    store,
    encoder,
    on_progress: Progress = None,
    retry_errors: bool = False,
    only: Optional[str] = None,
    folder: Optional[str] = None,
    full: bool = False,
) -> Dict[str, Any]:
    """串联扫描 → 图片编码 → 视频索引。only 指定来源名时只处理这一个目录；
    folder 指定文件夹时只处理它下面的文件（功能四）。
    full=True 让扫描忽略目录缓存、逐文件真比对（慢一次，用于发现「内容原地改写」）。"""
    out: Dict[str, Any] = {}
    if folder:
        head = f"开始扫描文件夹 {folder}…"
    else:
        head = f"开始扫描目录 {only}…" if only else "开始扫描目录…"
    _emit(on_progress, "scan", 0, 0, head)
    t_all = time.time()
    out["scan"] = scan(con, cfg, on_progress, only=only, folder=folder, full=full)
    t_scan = time.time() - t_all

    # 总进度（跨阶段的「建立索引」进度）：分母＝本次要处理的文件数，分子＝已处理数。
    # 只有扫描完才知道有多少要处理，所以从图片编码开始才报。
    pi = int(out["scan"].get("pending_image", 0))
    pv = int(out["scan"].get("pending_video", 0))
    total_all = pi + pv
    rs = {"img": 0, "img_eta": None, "vid": 0, "vid_eta": None, "vid_on": False}

    def agg(stage, done, total, msg, eta=None, finished=False, note=""):
        if stage == "image":
            rs["img"] = done
            rs["img_eta"] = 0 if finished else eta
        elif stage == "video":
            rs["vid"] = done
            rs["vid_eta"] = 0 if finished else eta
            rs["vid_on"] = True
        _emit(on_progress, stage, done, total, msg, eta, finished, note)
        if on_progress is None or stage not in ("image", "video"):
            return
        # 视频阶段一开始就能实测速率；没开始时总预估只能算图片那部分
        done_all = rs["img"] + rs["vid"]
        left = rs["img_eta"] if not rs["vid_on"] else rs["vid_eta"]
        _emit(
            on_progress, "index", done_all, total_all,
            f"总进度：已处理 {done_all}/{total_all} 个文件（图片 {pi}，视频 {pv}）",
            eta=left,
            note=("不含视频" if not rs["vid_on"] and left else ""),
        )

    t_phase = time.time()
    out["encode"] = encode(
        con, cfg, store, encoder, agg, retry_errors=retry_errors, only=only, folder=folder
    )
    t_img = time.time() - t_phase
    if bool(cfg["ingest"].get("video_enabled")):
        t_phase = time.time()
        out["video"] = encode_videos(con, cfg, store, encoder, agg, only=only, folder=folder)
        t_vid = time.time() - t_phase
    else:
        out["video"] = {"videos": 0, "failed": 0, "frames": 0, "total": 0, "note": "未启用视频索引"}
        t_vid = 0.0
        _emit(on_progress, "video", 0, 0, "视频索引未启用（跳过）", finished=True)
    done_all = rs["img"] + rs["vid"]
    title = f"文件夹索引更新完成（{folder}）" if folder else "建立索引完成"
    # 把各阶段耗时一起报出来：用户问「这次为什么慢」时，一眼能看出是扫描、图片还是视频。
    _emit(
        on_progress, "index", done_all, max(total_all, done_all),
        f"{title}：本次处理 {done_all} 个文件"
        f"（图片 {out['encode'].get('encoded', 0)}，视频 {out['video'].get('videos', 0)}）"
        f"，耗时 {time.time() - t_all:.1f}s"
        f"（扫描 {t_scan:.1f}s｜图片 {t_img:.1f}s｜视频 {t_vid:.1f}s）",
        finished=True,
    )
    return out