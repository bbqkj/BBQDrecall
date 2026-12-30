# -*- coding: utf-8 -*-
"""功能一 · 整理文件夹

业务规则见 docs/SPEC-A-功能一二.md 第二部分。
核心：
  · 普通模式：文件移出到父目录，命名「父目录名_原文件名」（相似排序时加序号）
  · 直接排序：文件留在原地，命名「所在文件夹名_0001_原名」
  · 一键还原：逆序把 steps 改回去，先恢复回收站
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton

from ..core import api as A
from ..core.const import (DEFAULT_API, HISTORY_DIR, HISTORY_INDEX, IMAGE_EXT,
                          LAST_LOG_PATH, NEW_FOLDER_NAME, ROOT, VIDEO_EXT)
from ..core.util import (create_time, delete_to_bin, human_size, nat_key, norm,
                         safe_name, stamp_name, strip_own_prefix)
from ..ui.backend_row import SCRIPT, BackendRow
from ..ui.theme import SP_S
from ..ui.widgets import (Card, DiskPanel, DropArea, ScrollPage, Segmented,
                          checkbox_row)


# ============================================================
# 命名方式（三选一，第二十二轮把「相似排序」勾选框升级而来）
# ============================================================
# (键, 分段器上的文案, 一句话说明)
NAME_MODES = [
    ("parent", "赋值父名", "命名「父目录名_原文件名」，按文件名顺序"),
    ("similar", "相似排序", "先按内容相似度排序，命名带序号「父目录名_0001_原文件名」"),
    ("time", "赋值时间", "按文件创建时间命名「26.9.9-232703」，同秒自动追加 -1/-2"),
]
LABEL_OF_MODE = {k: t for k, t, _d in NAME_MODES}
MODE_OF_LABEL = {t: k for k, t, _d in NAME_MODES}


def _unique_time_name(src: Path, dest_dir: Path, taken=(), ignore=()) -> str:
    """按创建时间生成不冲突的目标文件名（移植自旧版 renameByTime.py）。

    `taken`：本批次已经占用的目标名（normalize 过的完整路径）；
    `ignore`：这批里**本来就在这个目录**的源文件 —— 原地改名时目标名可能就是
    其中某一个的现名，那是可以覆盖的（它本身也要改名）。

    ⚠️ 同秒冲突用 `-1`、`-2` 而不是序号：时间名本身已经保证了排序，
    追加序号只为了不撞名，加序号反而看不出「同一秒拍的一批」。
    """
    try:
        base = stamp_name(create_time(src))
    except OSError:
        base = safe_name(Path(src).stem)
    suffix = Path(src).suffix
    tk = {norm(x) for x in taken}
    ig = {norm(x) for x in ignore}
    name = f"{base}{suffix}"
    k = 1
    while True:
        dst = dest_dir / name
        if norm(dst) not in tk and not (dst.exists() and norm(dst) not in ig):
            return name
        name = f"{base}-{k}{suffix}"
        k += 1


def apply_name_mode(files: list[Path], mode: str) -> list[Path]:
    """按命名方式决定处理顺序。只有「赋值时间」需要重排（按创建时间升序）。"""
    if mode != "time":
        return list(files)
    def _key(p: Path):
        try:
            return (create_time(p), nat_key(p.name))
        except OSError:
            return (0.0, nat_key(p.name))
    return sorted(files, key=_key)


# ============================================================
# 核心算法：list_files
# ============================================================
def list_files(folder: Path) -> tuple[list[Path], list[Path]]:
    """返回 (媒体文件, 其他文件)。三段各自按自然序排。"""
    imgs, vids, others = [], [], []
    try:
        with os.scandir(folder) as it:
            for e in it:
                try:
                    if not e.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                ext = os.path.splitext(e.name)[1].lower()
                if ext in IMAGE_EXT:
                    imgs.append(Path(e.path))
                elif ext in VIDEO_EXT:
                    vids.append(Path(e.path))
                else:
                    others.append(Path(e.path))
    except OSError:
        return [], []
    for lst in (imgs, vids, others):
        lst.sort(key=lambda p: nat_key(p.name))
    return imgs + vids, others


def list_subdirs(folder: Path) -> list[Path]:
    out = []
    try:
        with os.scandir(folder) as it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        out.append(Path(e.path))
                except OSError:
                    continue
    except OSError:
        return []
    out.sort(key=lambda p: nat_key(p.name))
    return out


def resolve_new_folder(path: Path, log_func, create_if_missing: bool = False):
    """返回 (新建文件夹 | None, 是否刚创建)。"""
    if path.name == NEW_FOLDER_NAME:
        return path, False
    inner = path / NEW_FOLDER_NAME
    if inner.is_dir():
        return inner, False
    if create_if_missing:
        try:
            inner.mkdir(exist_ok=True)
            return inner, True
        except OSError as e:
            log_func(f"创建「新建文件夹」失败：{e}")
            return None, False
    return None, False


# ============================================================
# 相似排序
# ============================================================
def _split_kind(seq: list[Path]) -> tuple[list[Path], list[Path]]:
    imgs = [p for p in seq if p.suffix.lower() in IMAGE_EXT]
    vids = [p for p in seq if p.suffix.lower() in VIDEO_EXT]
    return imgs, vids


def apply_backend_order(files: list[Path], res: dict, log) -> tuple[list[Path], dict]:
    """消费 /api/folder_order 的返回。空返回 → 按文件名继续。"""
    items = res.get("items") or []
    if not items:
        return list(files), {}

    if res.get("reused") is not None or res.get("encoded") is not None:
        log(f"相似排序：复用索引 {res.get('reused', 0)}，"
            f"现场编码 {res.get('encoded', 0)}，"
            f"后端耗时 {res.get('elapsed_ms', 0)} ms")
    if res.get("degraded"):
        log("相似排序：后端用了「族质心近似」")
    for s in (res.get("skipped") or [])[:5]:
        log(f"相似排序跳过：{s.get('path', '?')}（{s.get('reason', '?')}）")

    have = {norm(p): p for p in files}
    head, sim_of, seen = [], {}, set()
    for it in items:
        k = norm(it.get("path", ""))
        p = have.get(k)
        if p and k not in seen:
            head.append(p)
            seen.add(k)
            sim_of[k] = it.get("sim_prev")
    missing = [p for p in files if norm(p) not in seen]
    return head + missing, sim_of


def order_by_kind(ordered: list[Path], files: list[Path]) -> list[Path]:
    """后端出的是整批串联，图片视频会交替。这里拆开：图片在前、视频在后。"""
    have = {norm(p) for p in ordered}
    rest = [p for p in files if norm(p) not in have]
    o_img, o_vid = _split_kind(ordered)
    r_img, r_vid = _split_kind(rest)
    return o_img + r_img + o_vid + r_vid


# ============================================================
# 操作快照（一次整理 = 一条，可单独还原）
# ============================================================
# 为什么从「一个文件」改成「一个目录」：
# 旧版把这次整理写成 `sortFile_last.json`，下次整理**直接覆盖**它，
# 还原完还会把它删掉 —— 所以永远只能还原「最近一次」。
# 现在每次整理落一条独立快照，历史清单里可以点任意一条单独还原；
# 清空快照只有历史清单里的「清空历史」一个入口（跟回收站无关）。
SNAP_MAX_HINT = 200      # 超过这个条数就在清单顶部建议清理


def _new_id() -> str:
    """快照 id：时间 + 4 位随机串（同一秒排两次也不会撞）。"""
    return time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def snap_path(sid: str) -> Path:
    return HISTORY_DIR / f"{sid}.json"


def _free_path(p: Path) -> Path:
    if not p.exists():
        return p
    for i in range(2, 1000):
        q = p.with_name(f"{p.stem}-{i}{p.suffix}")
        if not q.exists():
            return q
    return p


def _write_json(p: Path, data) -> None:
    """先写 `.tmp` 再 replace —— 崩在中途也不会留下半截 JSON。"""
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    tmp.replace(p)


def summarize(ops: dict) -> dict:
    """一条快照的摘要（清单表格用，不含 steps）。"""
    steps = ops.get("steps") or []
    trashed = ops.get("trashed") or []
    direct = ops.get("mode") == "direct"
    where = ""
    if direct:
        dirs = ops.get("dirs") or []
        if len(dirs) == 1:
            where = dirs[0]
        elif dirs:
            where = f"{Path(dirs[0]).parent}（{len(dirs)} 个目录）"
    else:
        f = str(ops.get("folder") or "")
        if f:
            where = str(Path(f).parent)
    return {
        "id": str(ops.get("id") or ""),
        "time": str(ops.get("time") or ""),
        "mode": "direct" if direct else "new",
        "where": where,
        "n_steps": len(steps),
        "n_trashed": len(trashed),
        "count": len(steps) + len(trashed),
        "in_progress": bool(ops.get("in_progress")),
        "restored_at": str(ops.get("restored_at") or ""),
    }


def read_index() -> list[dict]:
    try:
        with open(HISTORY_INDEX, "r", encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return []
    items = d.get("items") if isinstance(d, dict) else d
    if not isinstance(items, list):
        return []
    return [x for x in items if isinstance(x, dict) and x.get("id")]


def write_index(items: list[dict]) -> None:
    try:
        _write_json(HISTORY_INDEX, {"items": items})
    except OSError as e:
        print(f"写历史索引失败：{e}")


def _upsert_index(sm: dict) -> None:
    items = [x for x in read_index() if x.get("id") != sm["id"]]
    items.append(sm)
    items.sort(key=lambda x: (x.get("time", ""), x.get("id", "")), reverse=True)
    write_index(items)


def save_ops(ops: dict) -> None:
    """把这一次整理写成一条快照。

    同一个 `ops["id"]` 反复调用 = 边做边更新同一条（旧的每移一个文件存一次
    的调用方式原样保留，只是目标从 last.json 换成了自己的快照文件）。
    """
    try:
        if not ops.get("id"):
            ops["id"] = _new_id()
        _write_json(snap_path(ops["id"]), ops)
    except OSError as e:
        print(f"保存操作记录失败：{e}")
        return
    try:
        _upsert_index(summarize(ops))
    except Exception as e:                                   # noqa: BLE001
        print(f"更新历史索引失败：{e}")


_LEGACY_DONE = False


def migrate_legacy() -> None:
    """老的单文件记录导入成一条历史，原文件**改名备份**（不删）。"""
    global _LEGACY_DONE
    if _LEGACY_DONE:
        return
    _LEGACY_DONE = True
    if not LAST_LOG_PATH.exists():
        return
    try:
        with open(LAST_LOG_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return
    if not (isinstance(d, dict) and (d.get("steps") or d.get("trashed"))):
        return
    if not d.get("id"):
        d["id"] = _new_id()
    if not snap_path(d["id"]).exists():
        save_ops(d)
    try:
        LAST_LOG_PATH.replace(_free_path(ROOT / "sortFile_last.imported.json"))
    except OSError:
        pass


def list_history() -> list[dict]:
    """历史摘要，新 → 旧。

    索引里有、快照文件没了的条目剔掉（比如手动删了文件）；
    索引里没有、快照文件在的补上（比如上次崩在写索引之前）。
    """
    migrate_legacy()
    items = [x for x in read_index() if snap_path(x["id"]).exists()]
    known = {x["id"] for x in items}
    added = False
    if HISTORY_DIR.is_dir():
        for p in sorted(HISTORY_DIR.glob("*.json")):
            sid = p.stem
            if sid == HISTORY_INDEX.stem or sid in known:
                continue
            try:
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(d, dict):
                continue
            if not d.get("id"):
                d["id"] = sid
            items.append(summarize(d))
            known.add(sid)
            added = True
    items.sort(key=lambda x: (x.get("time", ""), x.get("id", "")), reverse=True)
    if added:
        write_index(items)
    return items


def read_snapshot(sid: str) -> dict | None:
    try:
        with open(snap_path(sid), "r", encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def mark_restored(sid: str) -> None:
    """还原完不改删记录，只盖一个时间戳 —— 做过什么还看得见。"""
    d = read_snapshot(sid)
    if not d:
        return
    d["restored_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    d["in_progress"] = False
    save_ops(d)


def latest_restorable() -> dict | None:
    """最新一条**还没还原过**的快照（「一键还原」的目标）。"""
    for sm in list_history():
        if sm.get("restored_at"):
            continue
        d = read_snapshot(sm["id"])
        if has_restorable(d):
            return d
    return None


def drop_snapshot(ops: dict) -> None:
    """这次整理一个文件都没动 → 撤掉刚建的快照，别留一条空记录。"""
    sid = str((ops or {}).get("id") or "")
    if not sid:
        return
    try:
        p = snap_path(sid)
        if p.exists():
            p.unlink()
    except OSError:
        pass
    write_index([x for x in read_index() if x.get("id") != sid])


def clear_all_history() -> int:
    """删掉全部快照。只动记录：不碰磁盘上的文件，也不碰回收站。"""
    n = 0
    if HISTORY_DIR.is_dir():
        for p in HISTORY_DIR.glob("*.json"):
            if p.name == HISTORY_INDEX.name:
                continue
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
    write_index([])
    return n


def load_ops() -> dict | None:
    """供页面初始化用：最新一条可还原的快照。"""
    return latest_restorable()


def has_restorable(ops) -> bool:
    return bool(ops and (ops.get("steps") or ops.get("trashed")))


# ============================================================
# 普通模式
# ============================================================
def process_new_folder(folder: Path, log, similar: bool = False,
                       api_url: str = "", clean_others: bool = False,
                       reverse: bool = False,
                       name_mode: str | None = None) -> dict | None:
    """把「新建文件夹」里的文件移出到父目录并按规则改名。

    `name_mode`：`parent` / `similar` / `time` 三选一（见 `NAME_MODES`）。
    老的 `similar=True` 仍然认，等价于 `name_mode="similar"` —— 旧调用方与
    旧测试不用改。
    """
    mode = name_mode or ("similar" if similar else "parent")
    parent_dir = folder.parent
    prefix = safe_name(parent_dir.name)

    media, others = list_files(folder)
    subdirs = list_subdirs(folder)
    if not media and not others:
        log(f"「{NEW_FOLDER_NAME}」中没有文件，无需处理。")
        if subdirs:
            # 旧版行为：里面还有子文件夹 → 什么都不动（绝不连带子文件夹一起删）
            log(f"  里面有 {len(subdirs)} 个子文件夹，未做任何改动。")
            return None
        ops = {"time": time.strftime("%Y-%m-%d %H:%M:%S"),
               "folder": str(folder), "parent": str(parent_dir),
               "prefix": prefix, "similar": mode == "similar",
               "name_mode": mode, "reverse": reverse,
               "clean_others": False, "steps": [], "trashed": [],
               "in_progress": False}
        # 真空目录：把「新建文件夹」本体移走（记进 ops，可一键还原找回）
        if delete_to_bin(folder, log):
            ops["trashed"].append(str(folder))
        save_ops(ops)
        return ops

    ordered_media = apply_name_mode(media, mode)
    if mode == "similar":
        if not media:
            log("目录里没有图片/视频，相似排序用不上")
        else:
            try:
                log(f"请求相似排序（{len(media)} 个媒体文件）…")
                res = A.api_folder_order(api_url, folder)
                ordered_media, _sim = apply_backend_order(media, res, log)
                ordered_media = order_by_kind(ordered_media, media)
            except A.ApiError as e:
                log(f"相似排序失败：{e}")
                log("→ 已回退成「按文件名」顺序继续处理")
                ordered_media = list(media)

    if reverse:
        ordered_media.reverse()

    ordered = ordered_media + list(others)

    numbered = (mode == "similar")
    digits = max(3, len(str(len(ordered))))

    planned: set[str] = set()
    steps: list[dict] = []
    for i, src in enumerate(ordered, 1):
        if mode == "time":
            # 时间名自带唯一性处理（同秒 -1/-2），不走「目标已存在就跳过」那套
            name = _unique_time_name(src, parent_dir, planned, ignore=ordered)
            dst = parent_dir / name
        else:
            if numbered:
                name = f"{prefix}_{i:0{digits}d}_{src.name}"
            else:
                name = f"{prefix}_{src.name}"
            dst = parent_dir / name
            if norm(dst) in planned or dst.exists():
                log(f"跳过（目标已存在）：{name}")
                continue
        planned.add(norm(dst))
        steps.append({"type": "move", "src": str(src), "dst": str(dst)})

    if not steps:
        # 旧版行为：目标同名文件都已存在 → 什么都不动
        log("没有任何文件需要移动（目标同名文件都已存在）。")
        return None

    ops = {"time": time.strftime("%Y-%m-%d %H:%M:%S"),
           "folder": str(folder), "parent": str(parent_dir),
           "prefix": prefix, "similar": mode == "similar",
           "name_mode": mode, "reverse": reverse,
           "clean_others": False, "steps": [], "trashed": [],
           "in_progress": True}
    save_ops(ops)

    done = []
    for st in steps:
        src, dst = Path(st["src"]), Path(st["dst"])
        if not src.exists():
            log(f"跳过（源不见了）：{src.name}")
            continue
        try:
            shutil.move(str(src), str(dst))
            done.append(st)
            log(f"移出：{src.name} → {dst.name}")
        except OSError as e:
            log(f"移动失败：{src.name}（{e}）")
            continue
        ops["steps"] = done
        save_ops(ops)

    ops["steps"] = done

    if not done:
        # 旧版行为：一个文件都没移成功 → 不动「新建文件夹」，也不留记录
        log("没有文件被移动。")
        drop_snapshot(ops)
        return None

    # 删除「新建文件夹」本体（旧版：扫描时就有子文件夹 → 保留不动）
    if subdirs:
        log(f"注意：「{NEW_FOLDER_NAME}」里还有 {len(subdirs)} 个子文件夹，"
            f"为避免误删，这个文件夹保留不动（文件已移出）。")
    elif folder.exists():
        if delete_to_bin(folder, log):
            ops["trashed"].append(str(folder))

    # 清理父目录里其他文件
    clean_done = False
    if clean_others:
        keep = {norm(s["dst"]) for s in done}
        try:
            with os.scandir(parent_dir) as it:
                for e in it:
                    if norm(e.path) in keep or norm(e.path) == norm(folder):
                        continue
                    if delete_to_bin(Path(e.path), log):
                        ops["trashed"].append(str(e.path))
            clean_done = True
        except OSError as e:
            log(f"清理父目录失败：{e}")

    ops["clean_others"] = clean_done
    ops["in_progress"] = False
    save_ops(ops)
    return ops


# ============================================================
# 直接排序模式
# ============================================================
def _collect_direct_groups(targets: list[Path], log) -> tuple[dict, int, int]:
    """按「所在目录」分组收集媒体文件。返回 (groups, 媒体数, 非媒体数)。"""
    groups: dict[str, dict] = {}
    n_media = n_other = 0

    def add_dir(d: Path):
        nonlocal n_media, n_other
        media, others = list_files(d)
        n_other += len(others)
        if not media:
            return
        g = groups.setdefault(norm(d), {"dir": d, "files": {}})
        for p in media:
            g["files"][norm(p)] = p
        n_media += len(media)

    for t in targets:
        if t.is_dir():
            add_dir(t)
        elif t.is_file():
            ext = t.suffix.lower()
            if ext in IMAGE_EXT or ext in VIDEO_EXT:
                g = groups.setdefault(norm(t.parent), {"dir": t.parent, "files": {}})
                g["files"][norm(t)] = t
                n_media += 1
            else:
                n_other += 1
    return groups, n_media, n_other


def process_direct(targets: list[Path], log, similar: bool = False,
                   api_url: str = "", reverse: bool = False,
                   name_mode: str | None = None) -> dict | None:
    """原地排序：文件位置不动，只改名。

    `name_mode` 三选一：`parent` = 「所在文件夹名_原名」；`similar` =
    「所在文件夹名_0001_原名」；`time` = 按创建时间「26.9.9-232703」。
    """
    mode = name_mode or ("similar" if similar else "parent")
    groups, n_media, n_other = _collect_direct_groups(targets, log)
    if n_other:
        log(f"非媒体文件 {n_other} 个，原样不动")
    if not groups:
        log("没有可排序的媒体文件")
        return None

    ops = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "mode": "direct",
           "dirs": [], "similar": mode == "similar", "name_mode": mode,
           "reverse": reverse,
           "steps": [], "trashed": [], "in_progress": True}
    save_ops(ops)

    all_steps: list[dict] = []
    done_dirs: list[str] = []

    for g in groups.values():
        d: Path = g["dir"]
        prefix = safe_name(d.name)
        files = sorted(g["files"].values(), key=lambda x: nat_key(x.name))

        # 剥掉自家前缀
        orig_of: dict[str, str] = {}
        cut = 0
        for p in files:
            new_name, cut_ok = strip_own_prefix(p.name, prefix)
            orig_of[norm(p)] = new_name
            if cut_ok:
                cut += 1
        if cut:
            log(f"{d.name}：认出上次留下的序号前缀 {cut} 个，已剥掉后重排")

        ordered = list(files)
        if mode == "similar" and ordered:
            try:
                res = A.api_folder_order(api_url, d)
                ordered, _ = apply_backend_order(files, res, log)
                ordered = order_by_kind(ordered, files)
            except A.ApiError as e:
                log(f"相似排序失败：{e} → 已回退成「按文件名」顺序")
                ordered = list(files)
        if reverse:
            ordered.reverse()

        digits = max(3, len(str(len(ordered))))
        srcs = {norm(p) for p in ordered}
        planned: set[str] = set()
        jobs: list[tuple[Path, Path]] = []
        for i, src in enumerate(ordered, 1):
            if mode == "time":
                # 原地改名：`srcs` 里都是这批要改的文件，它们现在的名字可以被占用
                dst = d / _unique_time_name(src, d, planned, ignore=srcs)
                if norm(dst) == norm(src):
                    continue                      # 已经是这个名字，别再折腾两阶段改名
            else:
                # 「直接排序」自带序号：三种命名方式里前两种只差**顺序**
                # （相似排序 = 后端按内容排，赋值父名 = 按文件名排），
                # 序号都保留 —— 这是它和「普通模式」最大的区别（旧行为）。
                dst = d / f"{prefix}_{i:0{digits}d}_{orig_of[norm(src)]}"
                if norm(dst) == norm(src):
                    continue
                if norm(dst) in planned:
                    continue
                if dst.exists() and norm(dst) not in srcs:
                    log(f"跳过（目标已存在）：{dst.name}")
                    continue
            planned.add(norm(dst))
            jobs.append((src, dst))

        if not jobs:
            continue

        # 两阶段改名：先全部挪到临时名，再逐个落到目标名
        tmp_of: dict[str, Path] = {}
        broken = False
        for src, _dst in jobs:
            tmp = src.parent / f"~sf{os.getpid()}_{len(tmp_of)}{src.suffix}"
            while tmp.exists():
                tmp = tmp.with_name(tmp.stem + "x" + tmp.suffix)
            try:
                shutil.move(str(src), str(tmp))
                tmp_of[norm(src)] = tmp
            except OSError as e:
                log(f"改名失败：{src.name}（{e}）")
                broken = True
                break

        if broken:
            log(f"{d.name}：本目录整体回滚")
            for k, tmp in tmp_of.items():
                orig = Path(k)
                try:
                    if tmp.exists() and not orig.exists():
                        shutil.move(str(tmp), str(orig))
                except OSError:
                    pass
            continue

        def _put_back(src: Path, src_key: str):
            tmp = tmp_of.get(src_key)
            try:
                if tmp and tmp.exists() and not src.exists():
                    shutil.move(str(tmp), str(src))
            except OSError:
                pass

        for src, dst in jobs:
            k = norm(src)
            tmp = tmp_of.get(k)
            if tmp is None:
                continue
            if dst.exists():
                log(f"跳过（目标被占）：{dst.name}")
                _put_back(src, k)
                continue
            try:
                shutil.move(str(tmp), str(dst))
                all_steps.append({"src": str(src), "dst": str(dst)})
                ops["steps"] = all_steps
                if str(d) not in done_dirs:
                    done_dirs.append(str(d))
                    ops["dirs"] = done_dirs
                save_ops(ops)
            except OSError as e:
                log(f"改名失败：{src.name}（{e}）")
                _put_back(src, k)

    ops["steps"] = all_steps
    ops["dirs"] = done_dirs
    ops["in_progress"] = False

    if not all_steps:
        # 一个都没改成 → 撤掉这次的空快照（历史里别的记录不受影响）
        drop_snapshot(ops)
        return None
    save_ops(ops)
    log(f"直接排序完成：{len(all_steps)} 个文件，涉及 {len(done_dirs)} 个目录")
    return ops


# ============================================================
# 还原
# ============================================================
def restore_ops(ops: dict, log) -> tuple[int, int, int]:
    """逆序回滚一条快照。返回 (成功, 跳过, 失败)。

    顺序必须是**逆序**：同一次整理里 A→B→C，先回 C→B 再回 B→A，
    否则第二步的源已经被上一步挪走了。
    """
    steps = ops.get("steps") or []
    trashed = ops.get("trashed") or []
    if not steps and not trashed:
        log("没有可还原的动作")
        return 0, 0, 0

    ok = skip = fail = 0

    if trashed:
        try:
            from winshell import recycle_bin
            rb = recycle_bin()
            for t in reversed(trashed):
                try:
                    rb.undelete(t)
                    log(f"已从回收站取回：{t}")
                    ok += 1
                except Exception as e:
                    log(f"回收站还原失败：{t}（{e}）")
                    fail += 1
        except ImportError:
            log("未安装 winshell，无法自动还原回收站内容。请手动还原：")
            for t in trashed:
                log(f"  · {t}")
            fail += len(trashed)

    for st in reversed(steps):
        src, dst = Path(st["src"]), Path(st["dst"])
        if src.exists():
            log(f"跳过（原名已被占用）：{src}")
            skip += 1
            continue
        if not dst.exists():
            log(f"跳过（找不到改名后的文件）：{dst}")
            skip += 1
            continue
        try:
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst), str(src))
            ok += 1
        except OSError as e:
            log(f"还原失败：{dst} → {src}（{e}）")
            fail += 1

    log(f"还原结束：成功 {ok}，跳过 {skip}，失败 {fail}")
    return ok, skip, fail


# ============================================================
# 页面
# ============================================================
class FolderPage(ScrollPage):
    """功能一页面。"""

    def __init__(self, ctx, parent=None):
        super().__init__("整理文件夹", "把「新建文件夹」里的资源按内容归类到父目录")
        self.ctx = ctx
        self.current_folder: Path | None = None
        self.direct_targets: list[Path] = []
        self.ops: dict | None = load_ops()
        self._processing = False

        self._build()

    # ---- 构建 ----
    def _build(self):
        ctx = self.ctx

        # 卡片1：来源
        c1 = Card("来源")
        # 旧版拖入区（Listbox）文件和文件夹都收：普通模式收下后自己判断，
        # 直接排序模式则收什么排什么。这里同样两者都收。
        self.drop = DropArea("把文件夹拖到这里",
                             "拖入「新建文件夹」（或含有它的目录）即开始整理。",
                             accept_dirs=True, accept_files=True)
        self.drop.dropped.connect(self._on_drop)
        c1.body().addWidget(self.drop)

        row = QHBoxLayout()
        row.setSpacing(SP_S)
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("或点右侧选择文件夹…")
        self.path_edit.setReadOnly(True)
        row.addWidget(self.path_edit, 1)
        self.btn_pick = QPushButton("选择文件夹")
        self.btn_pick.setCursor(Qt.PointingHandCursor)
        self.btn_pick.clicked.connect(self._pick_folder)
        row.addWidget(self.btn_pick)
        c1.body().addLayout(row)
        self.add(c1)

        # 卡片2：整理方式
        c2 = Card("整理方式")
        # ---- 命名方式：三选一（原「相似排序」勾选框升级而来）----
        name_row = QHBoxLayout()
        name_row.setSpacing(SP_S)
        lb_name = QLabel("命名方式")
        lb_name.setObjectName("FieldLabel")
        name_row.addWidget(lb_name)
        self.seg_name = Segmented([t for _k, t, _d in NAME_MODES],
                                  LABEL_OF_MODE["parent"])
        for _k, _t, _d in NAME_MODES:
            self.seg_name.tip_item(_t, _d)
        name_row.addWidget(self.seg_name, 1)
        c2.body().addLayout(name_row)
        self.seg_name.changed.connect(lambda _v: ctx.prefs.touch())

        opt_w, self.boxes = checkbox_row([
            ("direct", "直接排序（原地改名，不动位置）"),
            ("reverse", "倒序"),
            ("clean", "清空文件夹内其他文件"),
        ])
        self.boxes["direct"].toggled.connect(self._on_direct_toggled)
        self.boxes["reverse"].toggled.connect(lambda _o: ctx.prefs.touch())
        self.boxes["clean"].toggled.connect(lambda _o: ctx.prefs.touch())
        c2.body().addWidget(opt_w)

        hint = QLabel(
            "· 把「新建文件夹」（或含有它的目录）拖进来，或点「选择文件夹」→ 收下即开始整理\n"
            "· 命名方式三选一：赋值父名 →「父目录名_原文件名」，按文件名顺序；"
            "相似排序 → 调后端按内容相似度排，命名加序号「父目录名_0001_原文件名」"
            "（连不上后端自动回退成按文件名）；赋值时间 → 按创建时间命名"
            "「26.9.9-232703」，同秒自动追加 -1/-2\n"
            "· 勾「直接排序」→ 拖入文件/文件夹即开始，文件留在原地，只改名")
        hint.setObjectName("FieldHint")
        hint.setWordWrap(True)
        c2.body().addWidget(hint)

        api_row = QHBoxLayout()
        api_row.setSpacing(SP_S)
        lb = QLabel("Drecall 地址")
        lb.setObjectName("FieldLabel")
        api_row.addWidget(lb)
        self.api_edit = QLineEdit("http://127.0.0.1:8787")
        api_row.addWidget(self.api_edit, 1)
        self.btn_test = QPushButton("测试连接")
        self.btn_test.clicked.connect(self._test_api)
        api_row.addWidget(self.btn_test)
        c2.body().addLayout(api_row)

        # 地址下面一行：启动脚本 + 「启动后端」（第三十三轮）
        # 后端没起来时不用跑去文件管理器双击 run.bat，在这里点一下就拉起来
        self.backend_row = BackendRow(ctx, self._api_of_page)
        self.backend_row.align_to(lb)          # 标签对齐上面那个输入框的起点
        c2.body().addWidget(self.backend_row)

        # 按钮行（对齐旧版：选择文件夹 | 开始处理 | 一键还原 | 清空回收站）
        act_row = QHBoxLayout()
        act_row.setSpacing(SP_S)
        act_row.addStretch(1)

        self.btn_run = QPushButton("开始整理")
        self.btn_run.setObjectName("Primary")
        self.btn_run.setCursor(Qt.PointingHandCursor)
        self.btn_run.clicked.connect(self.start_process)
        act_row.addWidget(self.btn_run)

        self.btn_restore = QPushButton("一键还原")
        self.btn_restore.setCursor(Qt.PointingHandCursor)
        self.btn_restore.clicked.connect(self.restore_last)
        act_row.addWidget(self.btn_restore)

        # 历史清单：每次整理一条快照，可单独还原；「清空历史」也在里面
        self.btn_hist = QPushButton("整理历史")
        self.btn_hist.setCursor(Qt.PointingHandCursor)
        self.btn_hist.clicked.connect(self.open_history)
        act_row.addWidget(self.btn_hist)

        self.btn_bin = QPushButton("清空回收站")
        self.btn_bin.setCursor(Qt.PointingHandCursor)
        self.btn_bin.clicked.connect(self.empty_recycle_bin)
        act_row.addWidget(self.btn_bin)

        c2.body().addLayout(act_row)
        self.add(c2)
        ctx.prefs.bind("api", lambda: self.api_edit.text(), self.api_edit.setText)
        ctx.prefs.bind("folder_name_mode",
                       lambda: self.name_mode(),
                       self.set_name_mode)
        # 老版本只有一个「相似排序」勾选框（folder_similar），升级后接过来
        ctx.prefs.add_migration(self._migrate_name_mode)
        for key, box in (("folder_reverse", "reverse"),
                         ("folder_clean", "clean"), ("folder_direct", "direct")):
            ctx.prefs.bind(key,
                           (lambda b=box: self.boxes[b].isChecked()),
                           (lambda v, b=box: self.boxes[b].setChecked(bool(v))))
        ctx.prefs.watch(self.api_edit.textChanged)
        # 启动脚本跨页面共用（整理文件夹 / 同步索引 是同一个值）
        ctx.prefs.bind("backend_script", SCRIPT.path, SCRIPT.set_path)

        # 卡片3：磁盘空间（旧版钉在功能一底部；滚动页里放前面才一屏可见）
        self.c_disk = Card("磁盘空间", "每个盘实时占用 · 开启「自动」时每秒刷新")
        self.disk_panel = DiskPanel()
        # ⚠️ 必须在这里接上配置（构造函数返回后立刻 bind），
        # 因为 `prefs.load()` 在所有页面装配完之后才跑 ——
        # 晚一步注册，「自动」的勾选状态就灌不回来（第二十一轮）。
        self.disk_panel.bind_prefs(getattr(ctx, "prefs", None))
        self.c_disk.body().addWidget(self.disk_panel)
        self.add(self.c_disk)

        ctx.busy.add(self.btn_run, self.btn_pick, self.btn_restore, self.btn_bin,
                     self.btn_hist)
        self._sync_restore_btn()

    # ---- 还原按钮状态 ----
    def _sync_restore_btn(self):
        """「一键还原」只看有没有**没还原过**的快照；历史按钮看总条数。"""
        try:
            hist = list_history()
        except Exception:                                    # noqa: BLE001
            hist = []
        left = sum(1 for h in hist if not h.get("restored_at"))
        ok = left > 0
        self.btn_restore.setEnabled(ok)
        self.btn_restore.setObjectName("Primary" if ok else "")
        self.btn_restore.style().unpolish(self.btn_restore)
        self.btn_restore.style().polish(self.btn_restore)
        self.btn_hist.setText(f"整理历史 ({len(hist)})" if hist else "整理历史")
        self.btn_hist.setEnabled(bool(hist))
        self.btn_hist.setToolTip(
            f"共 {len(hist)} 条整理记录，其中 {left} 条未还原；"
            f"可以在清单里挑任意一条单独还原" if hist else "还没有整理记录")

    # ---- 选择文件夹 / 选择文件 ----
    def _pick_folder(self):
        from PySide6.QtWidgets import QFileDialog
        # 直接排序模式：选一批文件（旧版行为：要整个文件夹直接拖进来更省事）
        if self.boxes["direct"].isChecked():
            picked, _f = QFileDialog.getOpenFileNames(
                self, "选择要原地排序的图片/视频（可多选；文件夹直接拖进来即可）")
            if not picked:
                return
            self._set_targets([Path(p) for p in picked])
            return
        p = QFileDialog.getExistingDirectory(
            self, f"请选择「{NEW_FOLDER_NAME}」（或含有它的上级文件夹）")
        if not p:
            return
        nf, _created = resolve_new_folder(Path(p), self.ctx.log, False)
        if nf is None:
            self.current_folder = None
            self.ctx.status("没有找到「新建文件夹」")
            self.ctx.log(f"{p} 里没有「{NEW_FOLDER_NAME}」，"
                         f"请先创建一个并把要整理的文件放进去。")
            return
        self._set_folder(nf)

    def _set_folder(self, p: Path):
        self.current_folder = p
        self.direct_targets = []
        self.path_edit.setText(str(p))
        self.ctx.status(f"已选择：{p.name}")

    def _set_targets(self, ps: list[Path]):
        """直接排序模式：记住拖入/选中的一批文件或文件夹（不开始，等「开始整理」）。"""
        self.direct_targets = list(ps)
        self.current_folder = None
        self.path_edit.setText(f"已选 {len(ps)} 项")
        self.ctx.status(f"直接排序就绪 · {len(ps)} 个目标")
        self.ctx.log(f"直接排序：已接收 {len(ps)} 个目标")

    def _on_drop(self, paths: list[str]):
        if self._processing:
            self.ctx.log("系统正在处理中，请稍后再拖拽")
            return
        ps = [Path(p) for p in paths if Path(p).exists()]
        if not ps:
            self.ctx.log("拖入的路径无效")
            return

        # 直接排序模式：拖入文件/文件夹即开始原地排序（旧版行为：收下就干）
        if self.boxes["direct"].isChecked():
            self._set_targets(ps)
            self.ctx.log(f"拖入 {len(ps)} 项，开始原地排序…")
            self.start_process()
            return

        # 下面是普通模式：只认单个目录（旧版行为）
        if len(ps) > 1 or not ps[0].is_dir():
            self.ctx.log(f"普通模式只认「{NEW_FOLDER_NAME}」文件夹；"
                         f"想直接排这些文件，先勾上「直接排序」")
            return

        path = ps[0]
        # 1) 拖入的就是「新建文件夹」→ 收下即开始整理
        if path.name == NEW_FOLDER_NAME:
            self._set_folder(path)
            self.start_process()
            return
        # 2) 拖入别的目录，里面已经有「新建文件夹」→ 整理它
        inner = path / NEW_FOLDER_NAME
        if inner.is_dir():
            self._set_folder(inner)
            self.start_process()
            return
        # 3) 里面没有「新建文件夹」→ 创建一个空的，不做任何整理
        try:
            inner.mkdir(exist_ok=True)
            self._set_folder(inner)
            self.ctx.log(f"已在 {path.name} 里创建空的「新建文件夹」")
            self.ctx.log("把要整理的文件放进去后，再拖一次这个文件夹即可")
        except OSError as e:
            self.ctx.log(f"创建失败：{e}")

    # ---- 命名方式（三选一）----
    def name_mode(self) -> str:
        """当前命名方式：`parent` / `similar` / `time`。"""
        return MODE_OF_LABEL.get(self.seg_name.value(), "parent")

    def set_name_mode(self, key) -> None:
        """按 prefs 里的键恢复；认不出的值一律退回「赋值父名」。"""
        mode = str(key or "").strip()
        if mode not in LABEL_OF_MODE:
            mode = "parent"
        self.seg_name.select(LABEL_OF_MODE[mode], emit=False)

    def _migrate_name_mode(self, raw: dict) -> None:
        """老配置迁移：只有 `folder_similar`（勾选框）时要接过来。

        `prefs.load()` 灌完控件后调；新键已存在就不动 —— 不能让迁移覆盖用户
        在新版里做过的选择。
        """
        if "folder_name_mode" in raw:
            return
        if raw.get("folder_similar") is True:
            self.seg_name.select(LABEL_OF_MODE["similar"], emit=False)

    # ---- 直接排序勾选框联动 ----
    def _on_direct_toggled(self, on: bool) -> None:
        """切「直接排序」：清掉上一模式收下的目标（两种模式的目标语义完全不同）。"""
        self.direct_targets = []
        self.current_folder = None
        self.path_edit.clear()
        # 直接排序下没有「新建文件夹」概念，也不该再问「清空其他文件」
        self.boxes["clean"].setEnabled(not on)
        if on and self.boxes["clean"].isChecked():
            self.boxes["clean"].setChecked(False)
        self.btn_pick.setText("选择文件（可多选）" if on else "选择文件夹")
        if on:
            self.drop.set_text("把文件或文件夹拖到这里（原地改名）")
            self.drop.set_hint("拖入即开始原地排序：只按顺序改名字"
                               "「所在文件夹名_0001_原名」，不移动文件、不删文件夹。")
        else:
            self.drop.set_text("把文件夹拖到这里")
            self.drop.set_hint("拖入「新建文件夹」（或含有它的目录）即开始整理。")
        self.ctx.log("直接排序：" + ("已开启（原地改名）" if on else "已关闭"))
        self.ctx.prefs.touch()

    # ---- 测试连接 ----
    def _api_of_page(self) -> str:
        """本页地址框里的地址（空则回默认）。

        后端启停都按这个来 —— 用户在这里改了地址，「启动后端」等着的也是新地址。
        """
        return self.api_edit.text().strip() or DEFAULT_API

    def _test_api(self):
        url = self.api_edit.text().strip()
        self.ctx.status("正在测试连接…")
        def task():
            ok = A.api_ping(url, timeout=5)
            self.ctx.ui.post(lambda: self.ctx.log(
                f"Drecall 连接{'正常' if ok else '失败'}：{url}"))
            self.ctx.ui.post(lambda: self.ctx.status(
                f"连接{'正常' if ok else '失败'}"))
            # 用户第六轮：「测试连接后，该刷新的状态都刷新」——
            # 连接一测完，把本页与后端/盘相关的状态一并刷一遍。
            if ok:
                self.ctx.ui.post(self._refresh_after_test)
        threading.Thread(target=task, daemon=True).start()

    def _refresh_after_test(self):
        """连接成功后刷新本页状态（磁盘占用 / 还原按钮），异常只记日志。"""
        try:
            self.disk_panel.refresh()
        except Exception:
            pass
        try:
            self._sync_restore_btn()
        except Exception:
            pass

    # ---- 开始整理 ----
    def start_process(self):
        if self._processing:
            self.ctx.log("已有任务在进行中，请稍后")
            return
        ctx = self.ctx
        mode = self.name_mode()
        reverse = self.boxes["reverse"].isChecked()
        direct = self.boxes["direct"].isChecked()
        clean = self.boxes["clean"].isChecked()
        api_url = ctx.api_url()

        # 空间预检（旧版 6610）：整理是「移动」居多，但相似排序会在父目录
        # 生成同名副本，盘真满了会中途失败。这里只提醒，不拦。
        try:
            worst = self.disk_panel.worst()
            if worst is not None and worst.pct >= 95.0:
                ctx.log(f"⚠ {worst.root_path} 已用 {worst.pct:.0f}%，"
                        f"只剩 {human_size(worst.free)}，整理可能中途失败")
        except Exception:
            pass

        if direct:
            if not self.direct_targets:
                self.ctx.log("请先拖入文件或文件夹（已勾「直接排序」）")
                return
            miss = [p for p in self.direct_targets if not p.exists()]
            if miss:
                self.ctx.log(f"这些路径不存在：{[str(m) for m in miss[:5]]}")
                return

            self._set_processing(True)
            def task():
                try:
                    ops = process_direct(self.direct_targets, ctx.log,
                                         api_url=api_url, reverse=reverse,
                                         name_mode=mode)
                    if ops and has_restorable(ops):
                        ctx.ui.post(lambda: self._after_process(ops))
                except Exception as e:
                    ctx.log(f"直接排序出错：{e}")
                finally:
                    ctx.ui.post(lambda: self._set_processing(False))
            threading.Thread(target=task, daemon=True).start()
            return

        if self.current_folder is None:
            self.ctx.log("请先拖入或选择一个文件夹")
            return
        if not self.current_folder.exists():
            self.ctx.log("文件夹不在了")
            self.current_folder = None
            return
        nf, _created = resolve_new_folder(self.current_folder, ctx.log, False)
        if nf is None:
            self.ctx.log("只整理名为「新建文件夹」的文件夹")
            return
        self.current_folder = nf

        # 「清空文件夹内其他文件」不再二次确认（第三十六轮）：勾了就直接做。
        # 删除走的是回收站（delete_to_bin），随时可还原，所以不拦。
        # 其余确认框（还原 / 清空历史 / 清空回收站）保持原样。

        self._set_processing(True)
        def task2():
            try:
                ops = process_new_folder(nf, ctx.log,
                                         api_url=api_url, clean_others=clean,
                                         reverse=reverse, name_mode=mode)
                if ops and has_restorable(ops):
                    ctx.ui.post(lambda: self._after_process(ops))
            except Exception as e:
                ctx.log(f"整理出错：{e}")
            finally:
                ctx.ui.post(lambda: self._set_processing(False))
        threading.Thread(target=task2, daemon=True).start()

    def _set_processing(self, busy: bool):
        self._processing = busy
        self.ctx.busy.set(busy)
        self.btn_run.setText("整理中…" if busy else "开始整理")
        if not busy:
            self._sync_restore_btn()
        self.ctx.status("整理中…" if busy else "就绪")

    def _after_process(self, ops: dict):
        self.ops = ops
        self._sync_restore_btn()
        self._reload_history_dlg()
        self.ctx.log("已记录到「整理历史」，可点击「一键还原」或到历史里挑一条还原")

    # ---- 还原 ----
    def restore_last(self):
        """「一键还原」= 还原**最新一条还没还原过**的快照。"""
        if self._processing:
            self.ctx.log("任务进行中，请稍后")
            return
        ops = latest_restorable()
        if not has_restorable(ops):
            self.ctx.log("没有可还原的操作记录")
            return
        self.restore_snapshot(str(ops.get("id") or ""), ops)

    def restore_snapshot(self, sid: str, ops: dict | None = None):
        """还原指定的那一条快照（历史清单点「还原选中」走这里）。"""
        if self._processing:
            self.ctx.log("任务进行中，请稍后")
            return
        if ops is None:
            ops = read_snapshot(sid)
        if not has_restorable(ops):
            self.ctx.log("这条记录没有可还原的动作")
            return

        from ..ui.menu import ask_yes_no
        direct = ops.get("mode") == "direct"
        where = (ops.get("dirs") or [ops.get("folder") or ""])[0]
        cnt = len(ops.get("steps") or []) + len(ops.get("trashed") or [])
        kind = "原地改名" if direct else "移出+改名"
        if not ask_yes_no(
                self, "确认还原",
                f"将还原 {cnt} 个动作（{kind}）。\n"
                f"位置：{where}\n时间：{ops.get('time') or '-'}\n\n"
                f"只回滚这一次整理，不影响其它记录。\n"
                f"若之后又整理过同一批文件，冲突的步骤会跳过并报数。\n\n继续？"):
            return

        ctx = self.ctx
        self._processing = True
        self.ctx.busy.set(True)
        self.btn_restore.setText("还原中…")

        def task():
            ok = skip = fail = 0
            try:
                ok, skip, fail = restore_ops(ops, ctx.log)
            except Exception as e:                           # noqa: BLE001
                ctx.log(f"还原出错：{e}")
                fail += 1
            ctx.ui.post(lambda: self._finish_restore(sid, ok, skip, fail))
        threading.Thread(target=task, daemon=True).start()

    def _finish_restore(self, sid: str = "", ok: int = 0,
                        skip: int = 0, fail: int = 0):
        self._processing = False
        # 真动过文件才盖「已还原」章：全跳过时留着，下次还能重来
        if sid and ok > 0:
            try:
                mark_restored(sid)
            except Exception as e:                           # noqa: BLE001
                self.ctx.log(f"标记已还原失败：{e}")
        self.ops = latest_restorable()
        self.btn_restore.setText("一键还原")
        self.ctx.busy.set(False)
        self._sync_restore_btn()
        if ok > 0:
            self.ctx.log(f"还原完成：成功 {ok}，跳过 {skip}，失败 {fail}"
                         f"（这条记录保留在历史里，标为「已还原」）")
        else:
            self.ctx.log(f"这次还原没有动到任何文件：成功 0，跳过 {skip}，"
                         f"失败 {fail}（记录仍可重试）")
        self._reload_history_dlg()
        self.ctx.status("就绪")

    def _reload_history_dlg(self):
        dlg = getattr(self, "_hist_dlg", None)
        if dlg is None:
            return
        try:
            if dlg.isVisible():
                dlg.set_items(list_history())
        except Exception:                                    # noqa: BLE001
            pass

    # ---- 历史清单 ----
    def open_history(self):
        from ..ui.dlg_history import HistoryDialog
        hist = list_history()
        if not hist:
            self.ctx.log("还没有整理记录")
            self._sync_restore_btn()
            return
        dlg = getattr(self, "_hist_dlg", None)
        if dlg is not None:
            try:
                dlg.set_items(hist)
                dlg.show()
                dlg.raise_()
                return
            except Exception:                                # noqa: BLE001
                self._hist_dlg = None
        dlg = HistoryDialog(self, hist,
                            on_restore=self._hist_restore,
                            on_clear=self.clear_history,
                            log=self.ctx.log, hint_n=SNAP_MAX_HINT)
        self._hist_dlg = dlg
        dlg.show()

    def _hist_restore(self, sid: str):
        self.restore_snapshot(sid)

    def clear_history(self):
        """清空全部快照 —— 只删记录，不动文件、不动回收站。"""
        from ..ui.menu import ask_yes_no
        hist = list_history()
        if not hist:
            self.ctx.log("没有可清空的整理记录")
            return 0
        left = sum(1 for h in hist if not h.get("restored_at"))
        if not ask_yes_no(
                self, "确认清空历史",
                f"将删除 {len(hist)} 条整理记录（其中 {left} 条还没还原）。\n\n"
                f"· 只删记录，**不动**磁盘上的任何文件\n"
                f"· **不动**回收站（要清回收站请点「清空回收站」）\n"
                f"· 删掉之后就没法再从这些记录还原了，不可撤销\n\n确定继续？",
                danger=True):
            return 0
        n = clear_all_history()
        self.ops = latest_restorable()
        self._sync_restore_btn()
        self.ctx.log(f"已清空 {n} 条整理记录（文件与回收站均未改动）")
        self._reload_history_dlg()
        return n

    def empty_recycle_bin(self):
        from ..ui.menu import ask_yes_no
        if not ask_yes_no(self, "确认清空回收站",
                          "清空回收站？此操作不可撤销。", danger=True):
            return
        ok = False
        try:
            import winshell
            winshell.recycle_bin().empty(confirm=False, show_progress=False,
                                         sound=False)
            self.ctx.log("回收站已清空")
            ok = True
        except ImportError:
            self.ctx.log("未安装 winshell，无法清空回收站")
        except Exception as e:
            self.ctx.log(f"清空失败：{e}")
        if ok:
            self.refresh_disk_panel()

    def refresh_disk_panel(self, delay: bool = True) -> None:
        """刷新磁盘空间面板（第二十九轮：清空回收站后联动）。

        为什么要补刷，明明「自动」每秒刷一次：
          · 用户可能把「自动」取消勾了（那是他的正当选择），此时面板会一直停在
            清空之前的数字，看起来像「清了没用」；
          · 即便开着自动，`winshell.empty()` 返回的那一刻 Windows 还在逐个文件
            释放，第一次读到的可用空间可能只少了一部分 —— 停在半路更难解释。

        所以：**立刻刷一次**（给即时反馈），再排两次延迟补刷兜住释放延迟。
        三次都是纯读数，`DiskPanel.refresh()` 不碰后台线程，开销可忽略。
        """
        def once():
            try:
                self.disk_panel.refresh()
            except Exception:                                # noqa: BLE001
                pass

        once()
        if delay:
            QTimer.singleShot(500, once)
            QTimer.singleShot(1500, once)

    # ---- 崩溃复位（CrashLog.add_resetter）----
    def reset_busy(self):
        """后台线程炸了之后把忙状态解开，别让按钮永久灰着。"""
        try:
            self._set_processing(False)
            self.btn_run.setText("开始整理")
            self.ctx.busy.set(False)
        except Exception:
            pass

    # ---- 关窗前：停掉磁盘面板的 3 秒定时器（旧版 on_close 同做）----
    def shutdown(self):
        try:
            self.disk_panel.stop()
        except Exception:
            pass
        dlg = getattr(self, "_hist_dlg", None)
        if dlg is not None:
            try:
                dlg.close()
            except Exception:                                # noqa: BLE001
                pass
            self._hist_dlg = None
