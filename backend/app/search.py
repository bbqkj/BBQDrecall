"""检索：分块精确余弦 → 按文件聚合去重 → 组装结果。

top_k 是「帧」级别的候选数，聚合后每个文件最多留 max_per_file 帧，
所以同一个视频里连续相似的帧不会刷屏。
"""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .ingest import _like_under  # 目录及子目录的 LIKE 模式（! % _ 转义），排除集复用同一套规则

# ---- 整库扫描的两个调参（2026-10-01 实测，1.7M×512 fp16 的库）----
# 分片线程数：整库扫描的开销几乎全在 memmap 的 fp16→fp32 取数上，numpy 做这件事
# 会释放 GIL，所以分片多线程是真的并行。实测（12 逻辑核，结果 top60 完全一致）：
# 1 线程 4071ms / 2 线程 2244ms(1.81x) / 4 线程 1587ms(2.56x) / 6 线程 1238ms(3.29x)。
# 取 6：再往上收益变缓，且要和「建立索引」的视频抽帧抢 CPU。
SCAN_WORKERS = max(1, min(6, os.cpu_count() or 1))
# （原来的 CHUNK=100_000 已被 SCAN_BLOCK + 分片取代：块太大，中间结果装不进 CPU 缓存）
# 每块的**行数**。分小块不是为了并行，是为了让 fp16→fp32 的中间结果留在 CPU 缓存里：
# 一次性把 1.7M×512 转成 fp32 要物化 3.5GB，实测比 8192 行分块慢 20% 以上。
SCAN_BLOCK = 8192


def _dot_span(store, slots: np.ndarray, Q: np.ndarray, lo: int, hi: int) -> np.ndarray:
    """算 slots[lo:hi] 与 Q 的点积，返回 (hi-lo, nq) float32。

    连续段直接切 memmap（省一次 gather），断开的段才逐个槽位取。只读、可并发。
    """
    out = np.empty((hi - lo, Q.shape[0]), dtype=np.float32)
    s = lo
    while s < hi:
        e = min(s + SCAN_BLOCK, hi)
        ch = slots[s:e]
        a, b = int(ch[0]), int(ch[-1])
        if b - a + 1 == ch.size:          # 这一块是连续槽位：切片比 fancy index 快
            v = store.read_block(a, b + 1)
        else:
            v = store.read_gather(ch)
        out[s - lo:e - lo] = v @ Q.T
        s = e
    return out


def _dot_span_topk(
    store, slots: np.ndarray, Q: np.ndarray, lo: int, hi: int, k: int
) -> Tuple[np.ndarray, np.ndarray]:
    """扫 slots[lo:hi] 并就地归并 top-k：返回 (scores, idx)，形状 (nq, ≤k)、分数降序，
    idx 是**相对整个 slots 的下标**。

    和原来「按 CHUNK 流式归并」是同一个算法、同样的精确性（全局 top-k 里的元素
    必然在它所在那一块的 top-k 里），只是块的粒度换成了分片：分片之间可以并行，
    而且每片只留 (nq, k) 这么小的结果，不会把 (nq, 全库) 的分数矩阵物化出来。
    """
    nq = Q.shape[0]
    # 两级粒度：SCAN_BLOCK 的小块负责「取数+点积」（小是为了塞进 CPU 缓存），
    # 归并 top-k 只在更大的 group 上做一次。为什么不能每块都归并：numpy 的
    # argpartition/argsort 不释放 GIL，归并太频繁会把多线程打回串行
    # （实测 nq=12 时提速从 3.6x 掉到 1.2x）。group 用内存反推上限。
    group = max(SCAN_BLOCK, min(100_000, 4_000_000 // max(1, nq)))
    best_s = np.full((nq, 0), -2.0, dtype=np.float32)
    best_i = np.zeros((nq, 0), dtype=np.int64)
    g = lo
    while g < hi:
        ge = min(g + group, hi)
        sc = np.empty((nq, ge - g), dtype=np.float32)
        s = g
        while s < ge:
            e = min(s + SCAN_BLOCK, ge)
            ch = slots[s:e]
            a, b = int(ch[0]), int(ch[-1])
            v = store.read_block(a, b + 1) if b - a + 1 == ch.size else store.read_gather(ch)
            # 必须是 v @ Q.T 再转置，不能写 Q @ v.T：v.T 是个 (512, c) 的非连续视图，
            # numpy 走这条会慢一倍以上、而且几乎不肯并行。实测 nq=12 扫全库：
            #   Q @ v.T       1 线程 9806ms / 6 线程 3459ms (2.8x)
            #   (v @ Q.T).T   1 线程 4109ms / 6 线程 1385ms (3.0x)   <-- 快 2.5 倍
            sc[:, s - g:e - g] = (v @ Q.T).T             # (nq, c)
            s = e
        c = int(sc.shape[1])
        kk = min(k, c)
        part = np.argpartition(-sc, kk - 1, axis=1)[:, :kk]
        all_s = np.concatenate((best_s, np.take_along_axis(sc, part, axis=1)), axis=1)
        all_i = np.concatenate((best_i, part.astype(np.int64) + g), axis=1)
        order = np.argsort(-all_s, axis=1, kind="stable")[:, :k]
        best_s = np.take_along_axis(all_s, order, axis=1)
        best_i = np.take_along_axis(all_i, order, axis=1)
        g = ge
    return best_s, best_i


def _spans(n: int) -> List[Tuple[int, int]]:
    """把 [0, n) 切成 SCAN_WORKERS 段；数据太少就不切（省下建线程的开销）。"""
    w = SCAN_WORKERS if n >= SCAN_WORKERS * SCAN_BLOCK else 1
    if w <= 1:
        return [(0, n)]
    bounds = np.linspace(0, n, w + 1).astype(np.int64)
    return [(int(bounds[i]), int(bounds[i + 1])) for i in range(w)]


class Searcher:
    def __init__(self, con, store):
        self.con = con
        self.store = store
        self._lock = threading.Lock()
        self._key: Optional[tuple] = None
        self._slots = np.zeros(0, dtype=np.int64)
        self._files = np.zeros(0, dtype=np.int64)

    # ---------- 活跃帧表（含缓存） ----------

    def _live(self):
        """返回 (槽位号数组, 所属文件数组)。**失效（missing）的文件不参与**。

        「删进回收站」只把 files.status 改成 missing，帧与向量都还留着（还原后能原地
        恢复、不重新编码），所以这里必须按状态把它挡在候选池外 —— 否则删掉的文件
        会继续被检索出来（用户看到的就是「删了还在结果里」）。

        frames.id 是 AUTOINCREMENT 严格递增的，所以 (行数, 最大id) 一旦变化
        必定意味着帧集合变了，用它做缓存失效判断既便宜又准确。⚠️ 但标记失效/恢复
        **不会**改变这两个数，所以改状态的接口（/api/files/missing、扫描任务）必须
        显式调用 invalidate()，缓存才会重算。
        """
        row = self.con.execute(
            "SELECT COUNT(*) c, COALESCE(MAX(id),0) m FROM frames"
        ).fetchone()
        key = (int(row["c"]), int(row["m"]))
        if key != self._key:
            rows = self.con.execute(
                "SELECT f.id AS id, f.file_id AS file_id FROM frames f"
                " WHERE f.file_id NOT IN (SELECT id FROM files WHERE status='missing')"
                " ORDER BY f.id"
            ).fetchall()
            self._slots = np.fromiter((r["id"] for r in rows), dtype=np.int64, count=len(rows))
            self._files = np.fromiter(
                (r["file_id"] for r in rows), dtype=np.int64, count=len(rows)
            )
            self._key = key
        return self._slots, self._files

    def invalidate(self) -> None:
        self._key = None

    def count(self) -> int:
        return int(self._live()[0].size)

    # ---------- 查询 ----------

    def search_many(
        self,
        Q: np.ndarray,
        top_k: int = 60,
        sources: Optional[List[str]] = None,
        exclude_paths: Optional[List[str]] = None,
    ):
        """多查询向量一次扫全库（供「查找相似文件夹」用）。

        Q: (nq, dim) L2 归一化的 float32。返回 (file_ids, slots, scores)，
        三个数组形状都是 (nq, k)，k = min(top_k, 帧数)，按分数降序；
        不足 k 的位置用 -1（score 为 -2）填充。

        sources / exclude_paths：和 Searcher.search 同一套范围语义（查询集 / 目录 /
        去除集）。范围筛选放在扫描之前 —— 既能把不该出现的内容剔掉，也顺带少读一段
        memmap（限定范围时明显更快）。

        为什么值得单独写：单次扫描的开销几乎全在 memmap 的 fp16→fp32 取数上，
        和查询条数无关 —— 所以 nq 个查询合成一次扫描，比跑 nq 次便宜得多。
        """
        Q = np.asarray(Q, dtype=np.float32)
        if Q.ndim == 1:
            Q = Q.reshape(1, -1)
        if Q.shape[1] != self.store.dim:
            raise ValueError(f"查询向量维度 {Q.shape[1]} != 库维度 {self.store.dim}")
        nq = int(Q.shape[0])
        empty = (
            np.zeros((nq, 0), dtype=np.int64),
            np.zeros((nq, 0), dtype=np.int64),
            np.zeros((nq, 0), dtype=np.float32),
        )
        if nq == 0:
            return empty

        with self._lock:
            slots, fids = self._live()
            if sources is not None:
                if not sources:
                    return empty
                keep_ids = [
                    int(r["id"])
                    for r in self.con.execute(
                        "SELECT id FROM files WHERE source IN (%s)"
                        % ",".join("?" * len(sources)),
                        list(sources),
                    )
                ]
                if not keep_ids:
                    return empty
                m = np.isin(fids, np.asarray(keep_ids, dtype=np.int64))
                slots = slots[m]   # 布尔索引产生新数组，不污染 _live() 的缓存
                fids = fids[m]
            if exclude_paths:
                pats = [_like_under(Path(p)) for p in exclude_paths if str(p).strip()]
                if pats:
                    drop_ids = [
                        int(r["id"])
                        for r in self.con.execute(
                            "SELECT id FROM files WHERE "
                            + " OR ".join("path LIKE ? ESCAPE '!'" for _ in pats),
                            pats,
                        )
                    ]
                    if drop_ids:
                        m = ~np.isin(fids, np.asarray(drop_ids, dtype=np.int64))
                        slots = slots[m]
                        fids = fids[m]
            n = int(slots.size)
            if n == 0:
                return empty
            k = min(int(top_k), n)
            spans = _spans(n)
            if len(spans) == 1:
                best_s, best_i = _dot_span_topk(self.store, slots, Q, 0, n, k)
            else:
                parts: List[Any] = [None] * len(spans)

                def job(i: int) -> None:
                    lo, hi = spans[i]
                    parts[i] = _dot_span_topk(self.store, slots, Q, lo, hi, k)

                with ThreadPoolExecutor(max_workers=len(spans)) as ex:
                    list(ex.map(job, range(len(spans))))
                all_s = np.concatenate([p[0] for p in parts], axis=1)
                all_i = np.concatenate([p[1] for p in parts], axis=1)
                order = np.argsort(-all_s, axis=1, kind="stable")[:, :k]
                best_s = np.take_along_axis(all_s, order, axis=1)
                best_i = np.take_along_axis(all_i, order, axis=1)
            # 补齐到 k 列：原来的实现总是 (nq, k)，不足的位置分数 -2、下标 -1（下面被剔除）
            if int(best_s.shape[1]) < k:
                miss = k - int(best_s.shape[1])
                best_s = np.concatenate(
                    (best_s, np.full((nq, miss), -2.0, dtype=np.float32)), axis=1
                )
                best_i = np.concatenate(
                    (best_i, np.full((nq, miss), -1, dtype=np.int64)), axis=1
                )
            valid = best_i >= 0
            safe = np.clip(best_i, 0, None)
            slot_arr = np.where(valid, slots[safe], -1).astype(np.int64)
            fid_arr = np.where(valid, fids[safe], -1).astype(np.int64)
            return fid_arr, slot_arr, best_s

    def search(
        self,
        qvec: np.ndarray,
        top_k: int = 300,
        max_per_file: int = 3,
        min_score: float = 0.20,
        limit: int = 60,
        kind: Optional[str] = None,
        sources: Optional[List[str]] = None,
        exclude_paths: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """sources 不给（None）= 搜全库；给了就只在该来源集合内比对。
        exclude_paths：这些文件夹及其子目录下的内容不参与比对（路径前缀匹配；用于
        「去除集」——要排除的往往是某个大目录里的子文件夹，而不是整个来源）。

        来源过滤放在打分之前做：先把不属于该集合的帧从候选里剔掉，既省一次读取，
        也保证 limit / kind 过滤之后不会因为候选被浪费而结果变少。
        """
        t0 = time.perf_counter()
        q = np.asarray(qvec, dtype=np.float32).reshape(-1)
        if q.shape[0] != self.store.dim:
            raise ValueError(f"查询向量维度 {q.shape[0]} != 库维度 {self.store.dim}")

        with self._lock:
            slots, fids = self._live()
            if sources is not None:
                if not sources:
                    return {
                        "hits": [], "scanned": 0,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "candidates": 0,
                    }
                keep_ids = [
                    int(r["id"])
                    for r in self.con.execute(
                        "SELECT id FROM files WHERE source IN (%s)"
                        % ",".join("?" * len(sources)),
                        list(sources),
                    )
                ]
                if not keep_ids:
                    return {
                        "hits": [], "scanned": 0,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "candidates": 0,
                    }
                m = np.isin(fids, np.asarray(keep_ids, dtype=np.int64))
                slots = slots[m]  # 布尔索引产生新数组，不会污染 _live() 的缓存
                fids = fids[m]

            if exclude_paths:
                pats = [_like_under(Path(p)) for p in exclude_paths if str(p).strip()]
                if pats:
                    drop_ids = [
                        int(r["id"])
                        for r in self.con.execute(
                            "SELECT id FROM files WHERE "
                            + " OR ".join("path LIKE ? ESCAPE '!'" for _ in pats),
                            pats,
                        )
                    ]
                    if drop_ids:
                        m = ~np.isin(fids, np.asarray(drop_ids, dtype=np.int64))
                        slots = slots[m]  # 同上：布尔索引产生新数组，不污染 _live() 缓存
                        fids = fids[m]

            n = int(slots.size)
            if n == 0:
                return {"hits": [], "scanned": 0, "elapsed_ms": 0, "candidates": 0}

            spans = _spans(n)
            if len(spans) == 1:
                scores = _dot_span(self.store, slots, q.reshape(1, -1), 0, n)[:, 0]
            else:
                parts: List[Any] = [None] * len(spans)

                def job(i: int) -> None:
                    lo, hi = spans[i]
                    parts[i] = _dot_span(self.store, slots, q.reshape(1, -1), lo, hi)

                with ThreadPoolExecutor(max_workers=len(spans)) as ex:
                    list(ex.map(job, range(len(spans))))
                scores = np.concatenate(parts, axis=0)[:, 0]

            k = min(int(top_k), n)
            part = np.argpartition(-scores, k - 1)[:k]
            part = part[np.argsort(-scores[part], kind="stable")]

            cand_slots = slots[part]
            cand_fids = fids[part]
            cand_scores = scores[part]

            # 帧时间戳（图片为 None）
            ts_map: Dict[int, Optional[float]] = {}
            ph = ",".join("?" * len(cand_slots))
            if cand_slots.size:
                for r in self.con.execute(
                    f"SELECT id, ts FROM frames WHERE id IN ({ph})",
                    [int(x) for x in cand_slots],
                ):
                    ts_map[int(r["id"])] = r["ts"]

            per_file: Dict[int, List[Dict[str, Any]]] = {}
            order: List[int] = []
            for slot, fid, sc in zip(
                cand_slots.tolist(), cand_fids.tolist(), cand_scores.tolist()
            ):
                if sc < min_score:
                    break
                lst = per_file.get(fid)
                if lst is None:
                    lst = []
                    per_file[fid] = lst
                    order.append(fid)
                if len(lst) < max_per_file:
                    lst.append(
                        {"frame_id": int(slot), "ts": ts_map.get(int(slot)), "score": round(float(sc), 4)}
                    )

            picked = order[: int(limit)]
            if not picked:
                return {
                    "hits": [],
                    "scanned": n,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "candidates": int(cand_slots.size),
                }

            fph = ",".join("?" * len(picked))
            frows = {
                int(r["id"]): r
                for r in self.con.execute(
                    f"SELECT id, path, kind, source, size, n_frames FROM files WHERE id IN ({fph})",
                    picked,
                )
            }

        hits: List[Dict[str, Any]] = []
        for fid in picked:
            row = frows.get(fid)
            if row is None:
                continue
            if kind and row["kind"] != kind:
                continue
            frames = per_file.get(fid) or []
            if not frames:
                continue
            p = Path(row["path"])
            best = frames[0]
            hits.append(
                {
                    "file_id": fid,
                    "name": p.name,
                    "path": row["path"],
                    "dir": str(p.parent),
                    "kind": row["kind"],
                    "source": row["source"],
                    "size": row["size"],
                    "score": best["score"],
                    "frames": frames,
                    "thumb": f"/api/thumb/{best['frame_id']}",
                }
            )

        return {
            "hits": hits,
            "scanned": n,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "candidates": int(cand_slots.size),
        }