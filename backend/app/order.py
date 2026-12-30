"""按文件夹返回「相似排序」清单（供桌面端 sortFile 调用）。

只读：不建索引、不改索引、不动磁盘上的任何文件。
  · 已在 Drecall 索引里的文件 → 直接复用库里的 CLIP 向量（几乎免费）
  · 没索引的文件 → 现场用同一个模型编码一次（不写库、不给 frames 表加行）

排序口径（默认 mode="sim" —— 相似度优先，越像的排得越近）：
  每个文件都是独立节点，在相似度矩阵上做贪心最近邻串联：每步接上「离当前这个
  最像」的还没排过的文件。族数不多时枚举所有起点、取「全程相邻相似度之和最大」
  的那条链，保证整条链上相邻的两个都足够像。
  （实测：同一目录下相邻相似度 0.80→0.88；最像的那 5% 点对的平均序号距离
    0.21→0.16，即越相似确实排得越近。）

mode="name+sim"（旧行为，仍可用）：先按文件名同族分组（xxx_1 / xxx_2 / xxx(3) 算一族），
  族内保持文件名自然序，族间做同样的贪心串联。好处是同名系列必定连在一起，
  代价是文件名的权重压过了相似度（用户已明确要求不要这个）。
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from . import config as cfgmod

log = logging.getLogger("drecall.order")

MAX_FILES = 3000        # 单次排序的候选上限（再多对「改名字」这个用途已无意义）
EXACT_LIMIT = 1500      # 文件数 ≤ 它才建精确两两相似度矩阵，超过改用块质心近似
BLOCK_EXACT_MAX = 240   # 块数 ≤ 它才两两精确聚合，超过同样走质心（单文件块时质心即精确）
EXACT_STARTS = 60       # 块数 ≤ 它时枚举所有起点挑最优链
LAZY_STARTS = 20        # 块数过多时只试这几个「最居中」的起点（实测 60→0.29s，20 个够用）
GROUP_MAX = 16          # 「同族块」的规模上限，见 sort_paths 里的说明
VIDEO_ENCODE_MAX = 40   # 现场抽帧编码的视频个数上限（抽帧是秒级的）


# ---------------- 基础 ----------------

def norm(p: Any) -> str:
    """路径归一化：统一分隔符与大小写，用于和库里 files.path 对齐。"""
    return os.path.normcase(os.path.normpath(str(p)))


def _nat_key(s: str):
    """自然序键：'a2' < 'a10'（避免 Explorer 那种 a10 排到 a2 前面的尴尬）。"""
    out = []
    for t in re.split(r"(\d+)", str(s)):
        if t.isdigit():
            out.append((0, int(t), ""))
        elif t:
            out.append((1, 0, t.casefold()))
    return out


# 文件名尾部的「序号」：可选分隔符 + 1~4 位数字 + 可选收尾符。
# 两条约束都是为了别把长数字当序号切掉：(?<!\d)(?!\d) 要求数字串完整，
# {1,4} 限制长度，于是时间戳（20230901、120000）时间点这类不会被误剥。
_TAIL_SEQ = re.compile(r"[\s._\-()\[\]{}#]*(?<!\d)\d{1,4}(?!\d)[\s._\-()\[\]{}#]*$")


def fam_key(stem: str) -> str:
    """文件名「族」键：a_1 / a_2 / a (3) → 都归到 a。

    'a' 与 'A' 同族（Windows 上文件名本来就不区分大小写）。
    """
    s = str(stem).strip()
    cut = _TAIL_SEQ.sub("", s).strip(" ._-")
    return (cut or s).casefold()


def collect_files(
    root: Path, recursive: bool = False, video: bool = True
) -> Tuple[List[Path], List[Path], int]:
    """扫描目录，返回 (图片列表, 视频列表, 非媒体文件数)。不跟符号链接。"""
    imgs: List[Path] = []
    vids: List[Path] = []
    other = 0
    stack: List[Path] = [Path(root)]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError as e:
            log.warning("跳过无法读取的目录 %s：%s", d, e)
            continue
        with it:
            for ent in it:
                try:
                    if ent.is_dir(follow_symlinks=False):
                        if recursive:
                            stack.append(Path(ent.path))
                        continue
                    if not ent.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                ext = os.path.splitext(ent.name)[1].lower()
                if ext in cfgmod.IMAGE_EXT:
                    imgs.append(Path(ent.path))
                elif ext in cfgmod.VIDEO_EXT:
                    if video:
                        vids.append(Path(ent.path))
                else:
                    other += 1
    imgs.sort(key=lambda p: _nat_key(p.name))
    vids.sort(key=lambda p: _nat_key(p.name))
    return imgs, vids, other


# ---------------- 取向量 ----------------

def repr_frame_sql(file_id_expr: str = "fi.id") -> str:
    """代表帧的 SQL 表达式：**跳过片头**，取该文件的第 2 帧（只有 1 帧才退回第 1 帧）。

    为什么不用第 1 帧：索引第一个采样点是 3.326s，走「直读关键帧」会认领最近的
    0.0s 关键帧，于是「首帧」其实是片头（黑场/台标/字幕）。两个同源视频的片头一旦
    不同，单帧余弦就掉到随机水平以下。实测同一对仅差水印的视频（798s）：
        第 1 帧 0.6264（51 对里排 47）→ 第 2 帧 0.9470（排第 1）。
    frames 的 id 是 INTEGER PRIMARY KEY（rowid 别名），索引 idx_frames_file 里天然
    按 (file_id, rowid) 有序，所以 ORDER BY id + LIMIT 1 OFFSET 1 是 O(1)。
    """
    return (
        "COALESCE("
        f"(SELECT f.id FROM frames f WHERE f.file_id = {file_id_expr} "
        "ORDER BY f.id LIMIT 1 OFFSET 1), "
        f"(SELECT f.id FROM frames f WHERE f.file_id = {file_id_expr} "
        "ORDER BY f.id LIMIT 1))"
    )


def indexed_frames(con, files: Sequence[Path]) -> Dict[str, int]:
    """查这些文件在索引里的代表帧（跳过片头的第 2 帧，口径见 ``repr_frame_sql``）。"""
    out: Dict[str, int] = {}
    paths = [str(p) for p in files]
    for i in range(0, len(paths), 400):
        chunk = paths[i : i + 400]
        if not chunk:
            continue
        ph = ",".join("?" * len(chunk))
        # 必须用 lower() 比：库里存的是磁盘上的原始大小写，而调用方给的路径可能
        # 大小写不同（SQLite 的 = / IN 是大小写敏感的）。踩过：同一个文件夹，
        # 原样路径 262 个文件全命中(238ms)，大小写一变 0 命中、262 个全部重编码(43s)。
        # db.durations_of 也是这么写的，两边保持一致。
        rows = con.execute(
            f"SELECT fi.path AS path, {repr_frame_sql('fi.id')} AS fid FROM files fi "
            f"WHERE fi.status='done' AND lower(fi.path) IN ({ph})",
            [c.lower() for c in chunk],
        ).fetchall()
        for r in rows:
            if r["fid"] is None:  # 有 files 行但没有帧（未编码/编码失败）
                continue
            out.setdefault(norm(r["path"]), int(r["fid"]))
    return out


def _video_first_frame(path: Path, cfg: Dict[str, Any]):
    """没索引的视频：probe 一下取一个有代表性的时间点抽一帧（不写库）。

    时间点必须和 ``indexed_frames`` 的「第 2 帧」对齐，否则一侧已索引、一侧没有时，
    等于拿视频里两个不同时刻在对（踩过：取 dur*0.25 与首帧比，0.7567 vs 同刻 0.8996）。
    这里直接复用索引的采样网格 ``target_times``，跳过第 1 个点（片头）。
    """
    from . import video as vidmod

    v = dict(cfg.get("video") or {})
    timeout = float(v.get("timeout", 1800))
    info = vidmod.probe(path, min(timeout, 120))
    dur = float(info.get("duration") or 0.0)
    times = vidmod.target_times(dur, v, float(info.get("fps") or 25.0))
    if not times:
        return None
    # 跳过第 1 个采样点：它对应索引里的「首帧」，也就是片头
    ts = float(times[1]) if len(times) > 1 else float(times[0])
    frames = vidmod.extract_frames(
        path,
        [ts],
        float(info.get("fps") or 25.0),
        str(v.get("hwaccel", "cuda")),
        int(v.get("dedup_hamming", 4)),
        timeout,
        dur,
    )
    return frames[0][1] if frames else None


def encode_missing(
    files: Sequence[Path], encoder, lock, cfg: Dict[str, Any]
) -> Tuple[Dict[str, np.ndarray], List[Tuple[Path, str]]]:
    """现场编码（结果只留在内存里，绝不写向量库/DB）。

    返回 ({归一化路径: 向量}, [(文件, 跳过原因)])。
    """
    from . import embed as emb

    vecs: Dict[str, np.ndarray] = {}
    skipped: List[Tuple[Path, str]] = []
    pend_imgs: List[Any] = []
    pend_keys: List[str] = []
    vcount = 0
    batch = max(1, int(getattr(encoder, "batch_size", 8)))

    def flush() -> None:
        if not pend_imgs:
            return
        with lock:
            V = encoder.encode_images(pend_imgs)
        for k, v in zip(pend_keys, V):
            vecs[k] = np.asarray(v, dtype=np.float32)
        pend_imgs.clear()
        pend_keys.clear()

    for p in files:
        try:
            if p.suffix.lower() in cfgmod.VIDEO_EXT:
                if vcount >= VIDEO_ENCODE_MAX:
                    skipped.append((p, f"视频现场抽帧超过 {VIDEO_ENCODE_MAX} 个上限"))
                    continue
                vcount += 1
                im = _video_first_frame(p, cfg)
                if im is None:
                    skipped.append((p, "抽帧失败"))
                    continue
            else:
                im = emb.load_image(p)
        except Exception as e:  # 单个文件读不了不该拖垮整批
            skipped.append((p, f"读取失败：{str(e)[:80]}"))
            continue
        pend_imgs.append(im)
        pend_keys.append(norm(p))
        if len(pend_imgs) >= batch:
            flush()
    flush()
    return vecs, skipped


# ---------------- 排序 ----------------

def _item(p: Path, group: int, fam: str, sim_prev: Optional[float], indexed: bool) -> Dict[str, Any]:
    ext = p.suffix.lower()
    return {
        "path": p,
        "name": p.name,
        "kind": "video" if ext in cfgmod.VIDEO_EXT else "image",
        "group": int(group),
        "fam": fam,
        "sim_prev": sim_prev,
        "indexed": bool(indexed),
    }


def _greedy_chain(S: np.ndarray) -> List[int]:
    """在相似度矩阵上做贪心最近邻串联，返回族/文件的访问次序。

    起点不能随便挑（不同起点链长差很多），所以族数不多时把每个族都当一次起点，
    取「全程相邻相似度之和最大」的那条链。
    """
    G = int(S.shape[0])
    if G <= 1:
        return list(range(G))
    if G <= EXACT_STARTS:
        starts = list(range(G))
    else:  # 族太多：只试几个「最居中」的起点，别把时间花在枚举上
        starts = [int(x) for x in np.argsort(-S.mean(axis=1))[:LAZY_STARTS]]

    best_total = -1e9
    best: List[int] = list(range(G))
    for s in starts:
        seen = np.zeros(G, dtype=bool)
        seen[s] = True
        order = [int(s)]
        cur = int(s)
        total = 0.0
        for _ in range(G - 1):
            cand = np.flatnonzero(~seen)
            nxt = int(cand[int(np.argmax(S[cur, cand]))])
            total += float(S[cur, nxt])
            seen[nxt] = True
            order.append(nxt)
            cur = nxt
        if total > best_total:
            best_total, best = total, order
    return best


def sort_paths(
    files: Sequence[Path],
    vecs: Dict[str, np.ndarray],
    mode: str = "sim",
    group_max: int = GROUP_MAX,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """返回 (有序 items, 分组摘要, 是否降级到质心近似)。

    默认 mode="sim"：相似度优先，每个文件独立参与贪心最近邻串联，越像的越靠近。
    mode="name+sim"：先按文件名同族分组，族内保持文件名自然序，族间再串联
    （同族整体迁移；一族的规模既超过 group_max、又占了本次文件一半以上时，
    判定为「文件名没有区分度」，拆散它、让相似度来定顺序 —— 像 `1 (1).JPG`~`1 (60).JPG`
    这种目录，不拆的话结果跟按文件名排一模一样，实测相似度提升 0.0%）。

    没有向量的文件（编码失败/超上限）排在最后，按文件名自然序。
    """
    files = list(files)
    withvec: List[Path] = []
    novec: List[Path] = []
    for p in files:
        (withvec if norm(p) in vecs else novec).append(p)
    withvec.sort(key=lambda p: _nat_key(p.name))
    novec.sort(key=lambda p: _nat_key(p.name))

    N = len(withvec)
    if N == 0:
        return [_item(p, 0, "", None, False) for p in novec], [], False
    if N == 1:
        return (
            [_item(withvec[0], 1, fam_key(withvec[0].stem), None, True)]
            + [_item(p, 0, "", None, False) for p in novec],
            [{"index": 1, "fam": fam_key(withvec[0].stem), "count": 1,
              "first": withvec[0].name}],
            False,
        )

    V = np.stack([np.asarray(vecs[norm(p)], dtype=np.float32).reshape(-1) for p in withvec])
    V = V / np.clip(np.linalg.norm(V, axis=1, keepdims=True), 1e-12, None)

    # 1) 造块：默认每个文件一块（相似度优先）；name+sim 才按文件名同族合并
    if mode == "name+sim":
        buckets: Dict[str, List[int]] = {}
        for i, p in enumerate(withvec):
            buckets.setdefault(fam_key(p.stem), []).append(i)
        keys, members = [], []
        for k in sorted(buckets.keys(), key=_nat_key):
            ms = sorted(buckets[k], key=lambda i: _nat_key(withvec[i].name))
            if len(ms) <= group_max or len(ms) * 2 < N:
                keys.append(k)
                members.append(ms)
            else:  # 这族太大且占了半壁江山 —— 文件名没区分度，拆散交给相似度
                log.info("同族 %s 有 %d 个（占本次一半以上），拆成单张参与相似排序", k, len(ms))
                for i in ms:
                    keys.append(withvec[i].stem)
                    members.append([i])
    else:
        keys = [p.stem for p in withvec]
        members = [[i] for i in range(N)]
    G = len(members)

    # 2) 块间相似度
    exact = N <= EXACT_LIMIT and G <= BLOCK_EXACT_MAX
    if exact:
        Sim = V @ V.T
        if G == N:  # 全是单文件块，矩阵就是它本身，不用再聚合
            S = np.ascontiguousarray(Sim, dtype=np.float32)
        else:
            S = np.ones((G, G), dtype=np.float32)
            for a in range(G):
                ia = np.asarray(members[a], dtype=np.int64)
                for b in range(a + 1, G):
                    ib = np.asarray(members[b], dtype=np.int64)
                    val = float(Sim[np.ix_(ia, ib)].max())
                    S[a, b] = S[b, a] = val
    else:  # 文件/块太多：用块质心近似（块内只有一个文件时质心即精确值）
        C = np.stack([V[np.asarray(m, dtype=np.int64)].mean(axis=0) for m in members])
        C = C / np.clip(np.linalg.norm(C, axis=1, keepdims=True), 1e-12, None)
        S = (C @ C.T).astype(np.float32)
        np.fill_diagonal(S, 1.0)

    # 3) 贪心串联
    chain = _greedy_chain(S)
    grank: Dict[int, int] = {}
    fam_of: Dict[int, str] = {}
    for rank, g in enumerate(chain, start=1):
        for i in members[g]:
            grank[i] = rank
            fam_of[i] = keys[g]

    out: List[Dict[str, Any]] = []
    prev: Optional[int] = None
    for g in chain:
        for i in members[g]:
            sim_prev = None if prev is None else round(float(V[prev] @ V[i]), 4)
            out.append(_item(withvec[i], grank[i], fam_of[i], sim_prev, True))
            prev = i
    out += [_item(p, 0, "", None, False) for p in novec]

    groups = [
        {
            "index": rank,
            "fam": keys[g],
            "count": len(members[g]),
            "first": withvec[members[g][0]].name,
        }
        for rank, g in enumerate(chain, start=1)
    ]
    # 全是单文件块时（默认 sim 模式，或 name+sim 里把大族拆散后）质心就是向量本身，
    # 矩阵仍是精确的 —— 别报「降级」吓用户。
    return out, groups, (not exact and G != N)
