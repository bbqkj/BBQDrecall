"""给一个文件夹，找出「可能同源」的其它文件夹（多处相似）。

只读：不动索引、不动磁盘上的任何文件。

思路：
  1) 取该文件夹里每个媒体文件的代表向量（索引里有就复用，没有就现场编码）
  2) 一次性把这些向量全部拿去扫全库，拿到每个查询文件的前 K 个相似帧
     （Searcher.search_many：单次扫描，开销几乎与查询条数无关）
  3) 按「命中内容所在的文件夹」聚合：
        · matched_query_files —— 这个文件夹被多少个**不同的查询文件**命中过
        · total_hits          —— 命中总条数
        · best                —— 最高相似度
     「多处相似」正是匹配面：被越多不同查询文件命中，越可能是同一套资源。
  4) 排序：**相似度优先** —— best desc → avg_top desc → matched_query_files desc
     （界面是按相似度看的：最像的文件夹排最前，展开的明细也按相似度降序）

明细给两份（同一次扫描算出来，不多花时间），桌面端可以「对调比较方向」：
  · evidence     —— 源 → 目标：每个**查询文件**在该目录里最像的那个文件
  · evidence_rev —— 目标 → 源：该目录里每个**文件**最像的那个查询文件
    两者的字段名一样（query_* 开头的那侧是前一项、name/path/kind/frame_id 那侧是后一项），
    所以界面换一份数据、换一下标题文案就能双向看，不用重新请求后端。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import numpy as np

from . import config as cfgmod
from .order import norm


def kind_of(p: Path) -> str:
    """按扩展名判图片/视频（和 ingest._kind 一个口径）。"""
    return "video" if str(p.suffix).lower() in cfgmod.VIDEO_EXT else "image"


def pick_queries(
    files: Sequence[Path], vecs: Dict[str, np.ndarray], max_q: int
) -> List[Tuple[Path, np.ndarray]]:
    """挑出用来比对的查询向量：按文件名序均匀抽样，保证覆盖整个文件夹的内容面。"""
    have = [p for p in files if norm(p) in vecs]
    if not have:
        return []
    if max_q > 0 and len(have) > max_q:
        # 均匀取样（含首尾），而不是只取前 N 个 —— 否则只能查到文件夹开头那批内容
        idx = sorted({int(i) for i in np.linspace(0, len(have) - 1, int(max_q)).round()})
        picked = [have[i] for i in idx]
    else:
        picked = have
    return [(p, vecs[norm(p)]) for p in picked]


# ---------------- 多帧（可选备用方案）----------------
#
# 单帧口径（每个文件只比 1 个代表向量）快，但代表帧一旦落在片头/黑场，
# 整条视频就被判成异源。多帧口径是**可选开关**：每个文件取库里的多帧向量，
# 用「时间对齐后的逐帧余弦均值」给分 —— 同一份资源的两个拷贝，帧序列是对得上的，
# 所以对齐后的均值明显高于「随机两段视频碰巧有几帧像」。
#
# 为什么用「对齐均值」而不是「最大值 / 覆盖率」：
#   本库的视频内容高度同质，取 max 会饱和 —— 实测 150 组随机不相干视频对做
#   全帧对全帧，最大分的中位数就有 0.8941，真同源 0.9477 只超过 96% 的随机对。
#   对齐均值把「整段都要像」变成硬约束，随机对的中位数降到 0.7527。
#   注意它**仍然不是像素级判据**（那是 phash 的活），只是比单帧稳得多。
#
# 偏移只放开 ±3 帧（约 ±20s，取决于采样间隔）：放开到 ±30 帧时，不相干的
# V(3)/V(6) 会在边界凑出 0.8501、几乎追平真同源（0.8755）；收紧到 ±3 后
# 真同源稳定 0.8755、第二名 0.8419。


def align_score(M: np.ndarray, shift: int = 3) -> Tuple[float, int, int, int]:
    """时间对齐一致性：在 ±shift 帧内找最佳偏移，返回 (均值, 偏移, 行号, 列号)。

    行号/列号是该偏移那一条对角线上**最像的一对帧**（用来给界面出预览图 ——
    多帧模式下显示「真正相似的那两帧」，比显示代表帧更有意义）。
    """
    n, m = int(M.shape[0]), int(M.shape[1])
    if n <= 0 or m <= 0:
        return -1.0, 0, 0, 0
    s = min(int(shift), n - 1, m - 1)
    best_v, best_d, best_i, best_j = -1.0, 0, 0, 0
    for d in range(-s, s + 1):
        lo = max(0, -d)
        hi = min(n, m - d)
        if hi - lo < 1:
            continue
        seg = np.diagonal(M, offset=d)          # 长度 = hi - lo
        if seg.size == 0:
            continue
        v = float(seg.mean())
        if v > best_v:
            k = int(np.argmax(seg))
            best_v, best_d, best_i, best_j = v, d, lo + k, lo + k + d
    return best_v, best_d, best_i, best_j


def multi_pair_scores(
    qpaths: Sequence[Path],
    tpaths: Sequence[Path],
    multi_q: Dict[str, np.ndarray],
    multi_t: Dict[str, np.ndarray],
    shift: int = 3,
) -> Tuple[np.ndarray, Dict[Tuple[int, int], Tuple[int, int]]]:
    """每对文件一个「对齐均值」分数，返回 (S[nq,nt], best{(i,j): (帧i, 帧j)})。

    目标侧拼成一大块做一次矩阵乘（BLAS 效率最高），按文件列区间切开；
    查询侧逐个文件循环 —— 这样内存只跟「一个文件的帧数 × 目标总帧数」有关，
    不会出现 nq*nt 全展开的内存爆炸（200 夹 × 64 帧 = 12800 列，一块约 3MB）。
    """
    nq, nt = len(qpaths), len(tpaths)
    S = np.full((nq, nt), -1.0, dtype=np.float32)
    best: Dict[Tuple[int, int], Tuple[int, int]] = {}
    blocks: List[Tuple[int, np.ndarray]] = []
    for j, p in enumerate(tpaths):
        B = multi_t.get(norm(p))
        if B is not None and len(B):
            blocks.append((j, np.asarray(B, dtype=np.float32)))
    if not blocks:
        return S, best
    T = np.concatenate([B for _j, B in blocks], axis=0)
    bounds = np.cumsum([0] + [len(B) for _j, B in blocks])
    for i, p in enumerate(qpaths):
        A = multi_q.get(norm(p))
        if A is None or not len(A):
            continue
        A = np.asarray(A, dtype=np.float32)
        M = A @ T.T                              # (该文件的帧数, 目标总帧数)
        for c, (j, _B) in enumerate(blocks):
            blk = M[:, int(bounds[c]):int(bounds[c + 1])]
            v, _d, ki, kj = align_score(blk, shift)
            if v > S[i, j]:
                S[i, j] = v
                best[(i, j)] = (ki, kj)
    return S, best


def collect_hits(
    fid_arr: np.ndarray, slot_arr: np.ndarray, score_arr: np.ndarray, min_score: float
) -> List[Tuple[int, int, int, float]]:
    """把 (nq, k) 的矩阵摊平成 [(query_index, file_id, frame_id, score)]。

    数组已按分数降序，所以某一行一旦低于阈值就可以停。
    """
    out: List[Tuple[int, int, int, float]] = []
    nq, k = fid_arr.shape
    for qi in range(nq):
        for j in range(k):
            hf = int(fid_arr[qi, j])
            if hf < 0:
                break
            sc = float(score_arr[qi, j])
            if sc < min_score:
                break
            out.append((qi, hf, int(slot_arr[qi, j]), sc))
    return out


def _file_rows(con, ids: Sequence[int]) -> Dict[int, Any]:
    rows: Dict[int, Any] = {}
    ids = sorted({int(i) for i in ids})
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        ph = ",".join("?" * len(chunk))
        for r in con.execute(
            f"SELECT id, path, kind, source, size, dur FROM files WHERE id IN ({ph})", chunk
        ):
            rows[int(r["id"])] = r
    return rows


def aggregate(
    con,
    hits: Sequence[Tuple[int, int, int, float]],
    qpaths: Sequence[Path],
    min_files: int = 2,
    limit: int = 50,
    exclude_dirs: Sequence[str] = (),
    exclude_prefixes: Sequence[str] = (),
    evidence_per_dir: int = 64,
    qslots: Dict[str, int] | None = None,
    qslots_list: Sequence[int] | None = None,
) -> List[Dict[str, Any]]:
    """按文件夹聚合命中，返回「可能同源」的文件夹清单。

    qslots：查询文件 → 它在索引里的代表帧 id（`order.indexed_frames` 的结果）。
    带上它是为了让界面能把「查询文件」那一侧的缩略图也画出来 —— 走同一个
    /api/thumb/{frame_id}，图片和视频一视同仁；没索引的文件这里就是 None，
    界面自己退回读本地文件。

    qslots_list：按**查询下标**逐条给帧 id（多帧模式用）。多帧时同一文件会出现
    多个查询下标，dict 版本只能给代表帧，而这里能给「真正命中的那一帧」。

    ⚠️ 计数口径：`matched_query_files` / `avg_top` 都按**查询文件路径**去重，
    不是按查询下标 —— 多帧模式下一个文件有 N 个查询帧，按下标计会把同一个文件
    数成 N 个「不同查询文件」，票数虚高。单帧时两者等价，行为不变。

    返回的每个候选里有两份明细（见模块头注释）：
      evidence     源→目标（按查询文件归口）
      evidence_rev 目标→源（按目录里的文件归口），另有 target_files = 归口到的文件数
    """
    rows = _file_rows(con, [h[1] for h in hits])
    skip = {norm(d) for d in exclude_dirs}
    pres = [norm(p).rstrip("\\/") + "\\" for p in exclude_prefixes if str(p).strip()]
    groups: Dict[str, Dict[str, Any]] = {}

    for qi, fid, slot, sc in hits:
        r = rows.get(fid)
        if r is None:
            continue
        d = str(Path(r["path"]).parent)
        nd = norm(d)
        if nd in skip or any(nd.startswith(p) for p in pres):
            continue
        g = groups.get(d)
        if g is None:
            g = groups[d] = {
                "dir": d, "name": Path(d).name, "queries": {}, "total_hits": 0,
                "best": 0.0, "evidence": {}, "rev": {},
            }
        g["total_hits"] += 1
        if sc > g["best"]:
            g["best"] = float(sc)
        qname = qpaths[qi].name if qi < len(qpaths) else ""
        qpath = str(qpaths[qi]) if qi < len(qpaths) else ""
        qkey = norm(qpaths[qi]) if qi < len(qpaths) else str(qi)
        # 多帧：按查询下标给帧 id（= 真正命中的那一帧）；单帧退回代表帧
        if qslots_list is not None and qi < len(qslots_list):
            qslot = qslots_list[qi]
        else:
            qslot = (qslots or {}).get(qkey)
        prev = g["evidence"].get(qkey)
        if prev is None or sc > prev["score"]:
            # 每个查询文件在该目录里只留最高分的那条作为证据
            g["evidence"][qkey] = {
                "query": qname, "query_path": qpath, "name": Path(r["path"]).name,
                "path": r["path"], "kind": r["kind"], "file_id": fid,
                "frame_id": slot, "score": round(float(sc), 4),
                "query_frame_id": qslot,
            }
        # 反向：这个目录里的这个文件，最像哪个查询文件（每个文件只留最高分那条）
        prev_rev = g["rev"].get(fid)
        if prev_rev is None or sc > prev_rev["score"]:
            g["rev"][fid] = {
                "query": Path(r["path"]).name, "query_path": r["path"],
                "query_kind": r["kind"], "query_frame_id": slot,
                "name": qname, "path": qpath,
                "kind": kind_of(qpaths[qi]) if qi < len(qpaths) else "image",
                "frame_id": qslot, "score": round(float(sc), 4),
            }
        prev_q = g["queries"].get(qkey)
        if prev_q is None or sc > prev_q:
            g["queries"][qkey] = float(sc)

    cap = max(1, int(evidence_per_dir))
    out: List[Dict[str, Any]] = []
    for d, g in groups.items():
        k = len(g["queries"])
        if k < max(1, int(min_files)):
            continue
        ev = sorted(g["evidence"].values(), key=lambda e: -e["score"])
        rev = sorted(g["rev"].values(), key=lambda e: -e["score"])
        out.append({
            "dir": g["dir"], "name": g["name"],
            "matched_query_files": k, "total_hits": g["total_hits"],
            "target_files": len(g["rev"]),
            "best": round(g["best"], 4),
            "avg_top": round(sum(g["queries"].values()) / k, 4),
            "evidence": ev[:cap],
            "evidence_rev": rev[:cap],
        })
    # 相似度优先：最像的文件夹排最前（同分看平均相似度，再看命中面）
    out.sort(key=lambda c: (-c["best"], -c["avg_top"],
                            -c["matched_query_files"], -c["total_hits"]))
    return out[: max(1, int(limit))]


def file_aggregate(
    con,
    hits: Sequence[Tuple[int, int, int, float]],
    *,
    nq: int,
    qpath: str,
    qkind: str = "video",
    qdur: float = 0.0,
    qslots: Sequence[Optional[int]] | None = None,
    qtimes: Sequence[Optional[float]] | None = None,
    limit: int = 30,
    evidence_per_file: int = 24,
    exclude_file_ids: Sequence[int] = (),
) -> List[Dict[str, Any]]:
    """按**文件**聚合命中 —— 单视频查库用（「这一个是哪个」）。

    和 `aggregate()` 的唯一区别是分组维度：那个按父目录归口（「哪个文件夹像」），
    这个按 `file_id` 归口（「哪个文件像」）。其余口径完全一致，故意的：
    两边明细行是同一套字段，界面才能共用 `MatchTree`。

    hits：(查询帧序号 qi, 命中文件 id, 命中帧槽位, 分数)，已经按阈值筛过。
    nq：查询总帧数 —— **覆盖率的分母**，必须由调用方给，不能从 hits 里数
       （hits 只含过线的，数出来会是 100%）。

    覆盖率 = 有多少个**查询帧**在这个文件里找到了对应 / 查询帧总数。
    为什么只按查询侧算：查询视频常常只是源片里的一段，反过来要求「对方每一帧
    都能在查询里找到」永远不成立。短视频（nq 很小）覆盖率会失真，调用方要
    按 nq 判断是否退回看 best（见 api_file_match 的 min_frames 注释）。

    `exclude_file_ids`：把查询文件自己挡掉（它在库里必然 100% 像自己）。
    """
    rows = _file_rows(con, [int(h[1]) for h in hits])
    skip = {int(i) for i in exclude_file_ids}
    groups: Dict[int, Dict[str, Any]] = {}

    for qi, fid, slot, sc in hits:
        fid = int(fid)
        if fid in skip:
            continue
        r = rows.get(fid)
        if r is None:
            continue
        g = groups.get(fid)
        if g is None:
            g = groups[fid] = {
                "row": r, "hits": {}, "total_hits": 0, "best": 0.0,
            }
        g["total_hits"] += 1
        if sc > g["best"]:
            g["best"] = float(sc)
        # 每个**查询帧**在这个文件里只留最高分那条（一个文件里对应上一帧就够了）
        prev = g["hits"].get(qi)
        if prev is None or sc > prev[0]:
            g["hits"][qi] = (float(sc), int(slot))

    ts_of = list(qtimes or [])
    st_of = list(qslots or [])
    qname = Path(qpath).name

    def q_label(qi: int) -> str:
        """查询侧的显示名：`片段.mp4 #12 @6.0s` —— 哪一帧、哪一秒，一眼能对上。"""
        n = f"{qname} #{qi + 1}"
        ts = ts_of[qi] if 0 <= qi < len(ts_of) else None
        return f"{n} @{float(ts):.1f}s" if ts not in (None, "") else n

    def q_slot(qi: int) -> Optional[int]:
        if not (0 <= qi < len(st_of)):
            return None
        v = st_of[qi]
        return int(v) if v is not None else None

    cap = max(1, int(evidence_per_file))
    out: List[Dict[str, Any]] = []
    for fid, g in groups.items():
        r = g["row"]
        covered = len(g["hits"])
        scores = [v[0] for v in g["hits"].values()]
        ev = []
        for qi, (sc, slot) in sorted(g["hits"].items(), key=lambda kv: -kv[1][0]):
            ev.append({
                "query": q_label(qi), "query_path": qpath, "query_kind": qkind,
                "query_frame_id": q_slot(qi), "query_dur": qdur or None,
                "name": Path(str(r["path"])).name, "path": str(r["path"]),
                "kind": r["kind"], "file_id": fid,
                "frame_id": slot, "score": round(float(sc), 4),
                "dur": float(r["dur"]) if r["dur"] else None,
            })
        out.append({
            "path": str(r["path"]), "name": Path(str(r["path"])).name,
            "kind": r["kind"],
            "dur": float(r["dur"]) if r["dur"] else None,
            "source": r["source"],
            "file_id": fid,
            "coverage": round(covered / max(1, int(nq)), 4),
            "covered": covered,
            "frames": int(nq),
            "best": round(g["best"], 4),
            "avg_top": round(sum(scores) / len(scores), 4) if scores else 0.0,
            "total_hits": g["total_hits"],
            "cover_frame_id": ev[0]["frame_id"] if ev else None,
            "evidence": ev[:cap],
        })

    # 覆盖率优先（用户定的口径）：覆盖得越全越像「同一个」，再看单帧最高分。
    # 同分时用 avg_top 兜一下 —— 同样是 40%，整体更贴近的那个排前面。
    out.sort(key=lambda c: (-c["coverage"], -c["best"], -c["avg_top"]))
    return out[: max(1, int(limit))]


def dir_match(
    searcher,
    con,
    folder: Path,
    files: Sequence[Path],
    vecs: Dict[str, np.ndarray],
    *,
    min_score: float = 0.82,
    topk: int = 60,
    max_q: int = 12,
    min_files: int = 2,
    limit: int = 50,
    recursive: bool = False,
    evidence_per_dir: int = 64,
    sources: Sequence[str] | None = None,
    exclude_paths: Sequence[str] | None = None,
    qslots: Dict[str, int] | None = None,
) -> Dict[str, Any]:
    """跑一次「查找相似文件夹」。files/vecs 由调用方准备好（含现场编码结果）。

    sources / exclude_paths：查询范围（查询集 / 目录 / 去除集），和 /api/search 一致；
    比对时按这个范围扫描，聚合候选时也把这些路径下的命中剔掉。
    qslots：查询文件 → 索引里的代表帧 id，透传给 aggregate（给界面出查询侧缩略图用）。
    """
    t0 = time.perf_counter()
    picked = pick_queries(files, vecs, max_q)
    base: Dict[str, Any] = {
        "dir": str(folder), "files": len(files), "queried": len(picked),
        "min_score": float(min_score), "min_files": int(min_files),
        "evidence_per_dir": int(evidence_per_dir),
        "candidates": [], "total_candidates": 0,
    }
    if not picked:
        base["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return base

    Q = np.stack([v for _p, v in picked]).astype(np.float32)
    fid_arr, slot_arr, score_arr = searcher.search_many(
        Q,
        top_k=topk,
        sources=list(sources) if sources is not None else None,
        exclude_paths=list(exclude_paths) if exclude_paths else None,
    )
    hits = collect_hits(fid_arr, slot_arr, score_arr, float(min_score))
    me = norm(folder)
    cands = aggregate(
        con, hits, [p for p, _v in picked],
        min_files=min_files, limit=limit, exclude_dirs=[me],
        exclude_prefixes=([str(folder) + "\\"] if recursive else [])
        + [str(p) for p in (exclude_paths or [])],
        evidence_per_dir=evidence_per_dir,
        qslots=qslots,
    )
    base.update({
        "candidates": cands,
        "total_candidates": len(cands),
        "hits_considered": len(hits),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    })
    return base


# ---------------- 单个目标文件夹的「全部相似对」（界面上的「加载更多」） ----------------

def dir_pairs(
    con,
    target_dir: Path,
    queries: Sequence[Tuple[Path, np.ndarray]],
    target_vecs: Dict[str, np.ndarray],
    *,
    file_rows: Dict[str, Dict[str, Any]] | None = None,
    q_frames: Dict[str, int] | None = None,
    t_frames: Dict[str, int] | None = None,
    q_durs: Dict[str, float] | None = None,
    t_durs: Dict[str, float] | None = None,
    min_score: float = 0.82,
    max_pairs: int = 4000,
    per_file_best: bool = False,
    side: str = "both",
    prefer: str = "auto",
    dur_only: bool = False,
    dur_tol: float = 1.0,
    exclude_self: bool = False,
    multi_q: Dict[str, np.ndarray] | None = None,
    multi_t: Dict[str, np.ndarray] | None = None,
    multi_q_slots: Dict[str, List[int]] | None = None,
    multi_t_slots: Dict[str, List[int]] | None = None,
    multi_shift: int = 3,
) -> Dict[str, Any]:
    """列出**两个文件夹之间所有相似的文件对**（局部两两精确，不经 topk 截断）。

    这是「加载更多」的真正语义：**不是补齐同一个阈值的截断，而是把阈值往下放**。
    查询阈值 0.99 只出 1 对 → 点一次「加载更多」把阈值降一档（界面是 -0.05），多出来的对接着列，
    越往后相似度越低。界面只要每次把 `min_score` 调低再调一次本接口即可。

    为什么不用 dir_match / aggregate：那两条是「全库扫一次、每查询只留 top-k」，命中池
    本身就被 topk 卡住，且**每个查询文件只留一条**；这里要的是「两两精确」：
    只把「查询向量 × 目标目录向量」算一遍余弦矩阵（CLIP 向量已归一化 → 一次 `Q @ T.T`），
    然后把**每一个** ≥ 阈值的 (查询文件, 目标文件) 组合都列出来（`per_file_best=True`
    时则每个文件只留最像的那一条）。

    min_score：**相似度下限**。这是「加载更多」的核心旋钮 —— 界面每点一次就把它降一档。
    max_pairs：安全阀。两个文件夹若互相很杂（比如都是上千文件），笛卡尔积可能爆炸，
      超过就把**最低分那批**截掉并置 `truncated=True`（界面会提示）。
    per_file_best：True = 每个文件只留**最像**的那一条（界面「加载更多」默认走这个口径：
      源→目标 是每个查询文件在该目录里最像的一个，目标→源 是该目录里每个文件在查询集里
      最像的一个），于是行数 ≈ 文件数、每行都是「比对最像」；False = 列所有对。

    prefer：撞上 max_pairs 时**留哪一批**。这决定了「加载更多」点下去有没有反应：
      "high" 留最高分的（旧的默认）—— 但这样每次点击都返回差不多同一批，界面上看着不动；
      "low"  留**最低分**的（贴着当前下限那一档）—— 正是用户还没看到的「下一批」；
      "auto" 没撞上限就照常按分数降序；**撞了上限就改留最低分那档**。
      为什么要 auto：实测一对 443×443 的文件夹，阈值 0.90 时 384 对、0.85 时 5964 对，
      而 100×443 的组合里 top-4000 几乎全是 ≥0.79 的高分对 —— 阈值从 0.79 降到 0.70，
      新增的都是低分对，全排在 4000 名开外被切掉，于是「点加载更多没反应」。
      改成留最低分那档后，每次点击露出的正好是「比当前下限略高的那些」，界面才真的在往下走。
      注意：这批数据**只影响截断时的那一页**，`total` 始终是真实的满足下限的对数。

    side：
      "fwd"  源→目标：行 = 每个**查询文件** × 它在该目录里的相似文件（per_file_best 时只留最像那个）
      "rev"  目标→源：行 = 该目录里每个**文件** × 查询集里与它相似的文件（同上，只留最像那个）
      "both" 两份都给（界面按当前「对调比较方向」取一份）

    dur_only / dur_tol：**优先按时长筛**（界面「加载更多」第一次点走这条）。
      True 时只保留 q_dur / t_dur **都有值**且 `abs(q_dur - t_dur) <= dur_tol` 的对；
      时长相等 = 大概率同一个视频（转码/改名不改时长），这是远比 CLIP 相似度更硬的判据，
      且成本为零（纯数组比较）。**不做相似度二次筛选** —— 两两对的绝对数量本来就不大，
      再乘一遍 CLIP 过滤纯属浪费（用户明确要求：成本高就别做）。
      缺时长的对**不混进结果**，单独列在返回的 `dur_unknown` 里（界面提示用户补探）。
      注意：这一趟**天然不会给出几千行** —— 时长相等的对本来就只有几十对，
      这正是它相对「列所有相似对」的价值（后者在 443×443 上会出 4 万行）。
      dur_tol 默认 1.0 秒：容器/编码会把时长舍入到毫秒级，完全相等太苛刻。

    exclude_self：屏蔽「同一个文件 vs 它自己」的格子。只在一个文件夹**内部**
      两两比对（dir == target_dir，界面上的「文件夹·自查」）时要传，
      否则余弦矩阵对角线全是 1.00，`per_file_best` 会给每个文件挑它自己，
      结果里一条真配对都没有。两个不同夹之间比对不需要（也不该）传。

      传了它还会顺带做**无向去重**：同一批文件两两比，(a,b) 与 (b,a) 是同一对，
      不去重的话界面上每条结果都跟着一个左右对调的镜像（用户报的重复）。
      去重在挑页之前做，所以 `total` / `truncated` 也是去重后的数。

    入参都由调用方（main.py）备好，本函数不碰索引/编码（补全接口不该偷偷触发重编码）：
      queries     [(查询文件, 向量), ...]
      target_vecs {目标目录里的文件路径 → 向量}（复用索引；没索引的不参与）
      file_rows   {归一化路径 → files 表那一行}，用来填 kind/file_id（缺省则不带）
      q_frames    {归一化查询路径 → 代表帧 id}；t_frames 同理给目标侧。
        ⚠️ 这两个**必须**给：界面靠 `frame_id` / `query_frame_id` 去 `/api/thumb/{id}` 取
        预览图。给 None 的话每一行的预览都会是空白（旧版就是这个毛病：`_pair_dict` 里
        `frame_id` 硬编码成 None，点「加载更多」后满屏白图）。
        注意 `target_vecs` / `t_frames` 的键来自 `indexed_frames`，是 norm 过的
        （实测是小写），所以查表前统一 `norm()`。
    """
    t0 = time.perf_counter()
    target_dir = Path(target_dir)
    qpaths = [p for p, _v in queries]
    empty = {
        "dir": str(target_dir), "target_files": 0, "queried": len(qpaths),
        "evidence": [], "evidence_rev": [],
        "total": 0, "total_rev": 0, "has_more": False, "has_more_rev": False,
        "exact": True, "per_file_best": bool(per_file_best),
        "multi_frame": bool(multi_q and multi_t),
        "truncated": False, "truncated_rev": False,
        "band": {"fwd": [None, None], "rev": [None, None]},
        "min_score": float(min_score), "max_pairs": int(max_pairs),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
    if not qpaths or not target_vecs:
        return empty

    rows = file_rows or {}
    qf = q_frames or {}
    tf = t_frames or {}
    qd = q_durs or {}
    td = t_durs or {}
    have = sorted((Path(p) for p in target_vecs.keys()), key=norm)

    # 余弦矩阵：查询已归一化、目标向量也已归一化 → 点积即余弦
    # 多帧模式（multi_q/multi_t 都有值）走另一条路：每对文件用「时间对齐后的
    # 逐帧余弦均值」，两边不再是一个代表向量。见 align_score 的说明。
    best_pairs: Dict[Tuple[int, int], Tuple[int, int]] = {}
    if multi_q and multi_t:
        S, best_pairs = multi_pair_scores(
            qpaths, have, multi_q, multi_t, int(multi_shift)
        )
        multi_on = True
    else:
        Q = np.stack([np.asarray(v, dtype=np.float32) for _p, v in queries])
        T = np.stack([np.asarray(target_vecs[norm(p)]) for p in have]).astype(np.float32)
        S = Q @ T.T                     # (nq, nt)
        multi_on = False
    thr = float(min_score)
    cap = max(1, int(max_pairs))

    # 缺时长的组合（queries 侧 & have 侧各哪些文件没时长）—— 给界面提示「还有 N 个待确认」
    dur_missing: List[str] = []
    if dur_only:
        for _p in qpaths:
            if not (qd.get(norm(_p)) or 0):
                dur_missing.append(str(_p))
        for _p in have:
            if not (td.get(norm(_p)) or 0):
                dur_missing.append(str(_p))

    def meta(p: Path, fallback_kind=None):
        r = rows.get(norm(p))
        if r is None:
            return (fallback_kind or kind_of(p), None, str(p))
        # ⚠️ 这里必须回**真路径**：`have` 是从 target_vecs 的键来的，那是 `indexed_frames`
        # 的结果 —— 实测是**小写**的（`d:\media\...`），而 files 表里存的是原始大小写
        # （`D:\Media\...`）。直接 str(p) 会让界面显示小写文件名、并且把这条路径传给
        # 删除/预览/定位（虽然 Windows 不区分大小写，但不该靠这个兜底）。
        return (r.get("kind") or fallback_kind or kind_of(p), int(r["id"]),
                str(r.get("path") or p))

    def mkpair(i: int, j: int, sc: float) -> Dict[str, Any]:
        qp = qpaths[i]
        tp = have[j]
        tk, tid, tpath = meta(tp)
        # 多帧模式：预览图给「真正最像的那两帧」，而不是代表帧
        # （多帧分数就是由这两帧所在的对角线算出来的，显示它们才对得上）。
        q_frame = qf.get(norm(qp))
        t_frame = tf.get(norm(tp))
        bp = best_pairs.get((i, j)) if multi_on else None
        if bp is not None:
            _qs = (multi_q_slots or {}).get(norm(qp)) or []
            _ts = (multi_t_slots or {}).get(norm(tp)) or []
            if 0 <= bp[0] < len(_qs):
                q_frame = _qs[bp[0]]
            if 0 <= bp[1] < len(_ts):
                t_frame = _ts[bp[1]]
        return _pair_dict(score=sc, q_path=qp, q_kind=kind_of(qp),
                          q_frame=q_frame,
                          t_path=tpath, t_kind=tk, t_file_id=tid,
                          t_frame=t_frame,
                          q_dur=qd.get(norm(qp)), t_dur=td.get(norm(tp)))

    # ---- 「同夹自查」：屏蔽「文件跟自己对上」那一格 ----
    # 什么时候需要：dir == target_dir（一个文件夹内部两两比对，sortFile 的
    # 「文件夹自查」）。不加这一步的话余弦矩阵的对角线全是 1.00，
    # `per_file_best` 会给每个文件挑它自己 —— 界面上就是「每行都是自己跟自己」，
    # 一条真结果都没有。所以先把对角线沉底（-1），阈值 ≥0 自然滤掉。
    # 只在显式传 exclude_self 时生效：双夹比对（两个不同夹）用不着，而且
    # 万一真有同名同路径的文件也不该被悄悄吞掉。
    if exclude_self:
        qn = [norm(p) for p in qpaths]
        tn = [norm(p) for p in have]
        same = np.array(qn, dtype=object)[:, None] == np.array(tn, dtype=object)[None, :]
        S = np.where(same, np.float32(-1.0), S)

    # ---- 「按时长筛」：把矩阵里时长相符的格子留下，其余沉底 ----
    # 纯数组比较：零 I/O、零 ffprobe —— 这正是用户要的「成本低才用得上」。
    # 放在 mkpair 之后只是为了可读性；这里只动 S，不碰别的。
    if dur_only:
        tol = float(dur_tol) if dur_tol else 0.0
        qdur_arr = np.array([float(qd.get(norm(p)) or 0.0) for p in qpaths], dtype=np.float32)
        tdur_arr = np.array([float(td.get(norm(p)) or 0.0) for p in have], dtype=np.float32)
        both_known = (qdur_arr[:, None] > 0) & (tdur_arr[None, :] > 0)
        diff = np.abs(qdur_arr[:, None] - tdur_arr[None, :])
        same = both_known & (diff <= tol)
        S = np.where(same, S, np.float32(-1.0))    # 不满足时长条件的直接沉底（thr>=0 会滤掉）

    def pick_pairs(rows_of: np.ndarray, cols_of: np.ndarray, scores: np.ndarray):
        """把 (行下标, 列下标, 分数) 三个数组挑成**要展示的那一页**。

        返回 (page, total, truncated, band_lo, band_hi)：
          · 没超 cap：全给，按分数降序（越往后越不像）
          · 超了 cap：按 prefer 决定留高分那批还是低分那批（见函数文档的 prefer 说明）
        band_lo / band_hi 是这一页的分数区间，让界面能说清「这一批是哪个区间」。
        """
        n = len(scores)
        if n == 0:
            return [], 0, False, None, None
        truncated = n > cap
        if not truncated:
            keep = np.argsort(-scores)
            page_scores = scores[keep]
            band_lo, band_hi = float(page_scores[-1]), float(page_scores[0])
            chosen = keep
        else:
            eff = prefer
            if eff == "auto":
                # 撞了上限就留**最低分**那档：那是用户「还没看到」的下一批
                eff = "low"
            if eff == "low":
                chosen = np.argsort(scores)[:cap]      # 最低分的前 cap 个
                # 展示时仍按降序排，读起来还是「越往下越不像」
                chosen = chosen[np.argsort(-scores[chosen])]
            else:
                chosen = np.argsort(-scores)[:cap]     # 最高分的前 cap 个
            page_scores = scores[chosen]
            band_lo, band_hi = float(page_scores[-1]), float(page_scores[0])
        out = []
        for k in chosen:
            k = int(k)
            out.append(mkpair(int(rows_of[k]), int(cols_of[k]), float(scores[k])))
        return out, n, truncated, band_lo, band_hi

    def undirected(ii: np.ndarray, jj: np.ndarray, scores: np.ndarray):
        """同一文件夹内部两两比对：把 (a,b) 与 (b,a) 合成**一条**。

        为什么必须做：自查时 queries 与 have 是同一批文件，
        `per_file_best` 会给 i 挑出 j、也会给 j 挑出 i —— 反向那一行是同一对
        换了个左右顺序，界面上就是「每条结果都有一个左右对调的镜像」。
        按「无向对」去重：键 = 两个 norm 路径按字典序排好后拼起来，
        保留**首次出现**的那一条（数组是按 i 升序来的，所以留的是 i 较小的方向；
        展示方向本来就不影响结论）。

        注：这里只动行集合，不影响分数 —— 而是先删再 `pick_pairs`，
        所以 `total` / `truncated` 也是去重之后的数，界面不会出现
        「总共 40 对、翻到底只有 20 行」这种对不上的情况。
        """
        if len(ii) == 0:
            return ii, jj, scores
        ki = [norm(p) for p in qpaths]
        kj = [norm(p) for p in have]
        seen = set()
        keep = []
        for t in range(len(ii)):
            a = ki[int(ii[t])]
            b = kj[int(jj[t])]
            k = (a, b) if a <= b else (b, a)
            if k in seen:
                continue
            seen.add(k)
            keep.append(t)
        if len(keep) == len(ii):
            return ii, jj, scores
        idx = np.asarray(keep, dtype=np.int64)
        return ii[idx], jj[idx], scores[idx]

    # 反向：目标目录里每个**文件** × 查询集里与它相似的每个文件 → (j, i, score)
    # ⚠️ np.where(S>=thr) 返回 (行号, 列号) = (查询下标 i, 目标下标 j)，别接错。
    rev_total = 0
    rev_trunc = False
    rev_page: List[Dict[str, Any]] = []
    rev_band = (None, None)
    if per_file_best:
        best_t = S.max(axis=0)
        arg_t = S.argmax(axis=0)
        js = [j for j in range(len(have)) if float(best_t[j]) >= thr]
        if js:
            ii = np.array([int(arg_t[j]) for j in js])
            jj = np.array(js)
            sc = best_t[jj]
            if exclude_self:
                ii, jj, sc = undirected(ii, jj, sc)
            rev_page, rev_total, rev_trunc, lo, hi = pick_pairs(ii, jj, sc)
            rev_band = (lo, hi)
    else:
        qi_of, ti_of = np.where(S >= thr)     # (i, j)
        sc = S[qi_of, ti_of]
        if exclude_self:
            qi_of, ti_of, sc = undirected(qi_of, ti_of, sc)
        rev_page, rev_total, rev_trunc, lo, hi = pick_pairs(qi_of, ti_of, sc)
        rev_band = (lo, hi)

    # 正向：每个**查询文件** × 它在该目录里相似的每个文件 → (i, j, score)
    fwd_total = 0
    fwd_trunc = False
    fwd_page: List[Dict[str, Any]] = []
    fwd_band = (None, None)
    if side in ("fwd", "both"):
        if per_file_best:
            best_q = S.max(axis=1)
            arg_q = S.argmax(axis=1)
            ii = [i for i in range(len(qpaths)) if float(best_q[i]) >= thr]
            if ii:
                ii = np.array(ii)
                jj = np.array([int(arg_q[i]) for i in ii])
                sc = best_q[ii]
                if exclude_self:
                    ii, jj, sc = undirected(ii, jj, sc)
                fwd_page, fwd_total, fwd_trunc, lo, hi = pick_pairs(ii, jj, sc)
                fwd_band = (lo, hi)
        else:
            qi2, ti2 = np.where(S >= thr)
            sc2 = S[qi2, ti2]
            if exclude_self:
                qi2, ti2, sc2 = undirected(qi2, ti2, sc2)
            fwd_page, fwd_total, fwd_trunc, lo, hi = pick_pairs(qi2, ti2, sc2)
            fwd_band = (lo, hi)

    # 两侧的时长表（路径 → 秒）：界面「时长相同」判断直接用它，不用再现场 ffprobe。
    # ⚠️ 大小写必须都放进去：`have`（= target_vecs 的键）是索引里的小写路径，
    #    而明细行里回的是 files 表的**原始大小写**路径 —— 只放小写键的话，
    #    界面拿行里的路径去查表全部落空（实测就是这么漏掉「时长相同」那些对的）。
    durs: Dict[str, float] = {}
    for _p, _v in queries:
        _d = qd.get(norm(_p))
        if _d:
            durs[str(_p)] = float(_d)
            durs[norm(_p)] = float(_d)
    for _p in have:
        _d = td.get(norm(_p))
        if not _d:
            continue
        durs[str(_p)] = float(_d)
        durs[norm(_p)] = float(_d)
        _r = rows.get(norm(_p))
        if _r is not None and _r.get("path"):
            durs[str(_r["path"])] = float(_d)      # 原始大小写（界面行里用的就是这个）

    return {
        "dir": str(target_dir), "target_files": len(have), "queried": len(qpaths),
        # 界面在「源→目标」时用 evidence、切到「目标→源」时用 evidence_rev
        # （和 folder_match 同一套字段名，界面不用为补全数据开新分支）
        "evidence": fwd_page, "evidence_rev": rev_page,
        "total": fwd_total, "total_rev": rev_total,
        "has_more": fwd_trunc, "has_more_rev": rev_trunc,
        "exact": True, "per_file_best": bool(per_file_best),
        "multi_frame": bool(multi_q and multi_t),
        "truncated": fwd_trunc, "truncated_rev": rev_trunc,
        # 这一页的分数区间（撞上限时很关键：告诉界面"给你的是哪一档"）
        "band": {"fwd": list(fwd_band), "rev": list(rev_band)},
        # 已存的时长（秒）：界面拿去判断「时长相同」，避免逐个文件跑 ffprobe
        "durs": durs,
        "dur_only": bool(dur_only), "dur_tol": float(dur_tol) if dur_only else None,
        # dur_only 时：哪些文件**还没时长**（界面据此提示"还有 N 个待确认"，并只探这些）
        "dur_missing": dur_missing if dur_only else [],
        "min_score": thr, "max_pairs": cap,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def _pair_dict(*, score, q_path, q_kind, q_frame, t_path, t_kind, t_file_id, t_frame=None,
               q_dur=None, t_dur=None):
    """统一成界面认的字段名：query_* 那侧是"前一项"，name/path/kind/file_id 那侧是"后一项"。

    和 aggregate 产出的 evidence / evidence_rev 完全同构。

    两侧路径都由调用方保证是**真路径**（大小写按磁盘/索引表里的原始样子），本函数只做搬运。

    q_frame / t_frame：两侧各自的**代表帧 id**，界面据此走 /api/thumb/{id} 出预览图；
    拿不到（文件没索引）时给 None，界面会退回读本地文件。

    q_dur / t_dur：两侧的**时长**（秒，来自 files.dur，视频才有）。界面拿它判断
    「时长相同 = 大概率同一个视频」——后端存过就直接给，省掉前端 ffprobe 现场探。
    """
    return {
        "query": Path(str(q_path)).name, "query_path": str(q_path),
        "query_kind": q_kind, "query_frame_id": q_frame, "query_dur": q_dur,
        "name": Path(str(t_path)).name, "path": str(t_path),
        "kind": t_kind, "file_id": t_file_id, "frame_id": t_frame, "dur": t_dur,
        "score": round(float(score), 4),
    }
