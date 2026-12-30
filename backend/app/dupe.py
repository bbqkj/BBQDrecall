"""全库「相似资源发现」（桌面端功能五）。

找出「不同文件夹之间」的高置信相似文件对，按**文件夹对**聚合投票、按票数排序 ——
票数高 = 这两个文件夹大概率是同一套资源。

用户定的口径（不可改）：
  1. 在查询范围内找出**非同文件夹**的相似资源，相似度 >= ``min_score``（默认 0.99）
  2. 按文件夹对聚合投票：
         ``vote = min(左夹里被命中的文件数, 右夹里被命中的文件数)``
     —— 「一个文件对另一个文件夹最多投一票」，防「大众脸」文件刷票。
     用 ``max`` 会出「只有 4 个文件的文件夹拿 1066 票」这种不可能的数。
  3. 按票数排序（高票 = 大概率同源），低票标注为「疑似 / 参考」。

四条结构剔除（纯结构，零文件名语义、零时长）：
  · **同文件夹**：本来就不是「跨文件夹」
  · **直接父子目录**：``dirname(a)==b`` 或 ``dirname(b)==a`` —— 同一批文件的两个视图，不是两份资源
    ⚠️ 隔层的祖先关系**保留**（用户明确要求：那种往往是真同源的两份拷贝）
  · **大型根目录**：**直接子目录数** >= ``root_child_max``（容器夹）
    **或** 夹内**文件数** >= ``root_files_max``（堆场夹，如 ``D:\\media\\pool`` 9267 文件）
    的目录不参与比对。两者都能置 0 关闭。
  · **广播型文件剪枝**（``broadcast_max``，默认 8）：若某个文件在 >= K 个**不同文件夹**里都能找到
    0.99+ 对应，它就是「通用素材 / 大众脸」，它产生的票**全部作废**。
    ⚠️ 为什么必须有这条 —— 实测全库 26.7 万文件里，**424 个文件（0.16%）**被判为通用素材，
    却制造了绝大部分噪声：一批视频被复制进 161 个夹 → 这 161 个夹两两各得 1 票
    = C(161,2) ≈ 12,880 对。``vote=min(...)`` 只防住了「一个文件对**同一个**夹投多票」，
    防不住「一个文件族散落 N 个夹、让这些夹两两互投」—— 这条就是补这个洞。
    效果（全库实测，同一 ``min_vote`` 下对比）：
      ``min_vote=1``：文件夹对 13,020 → **1,581**（-87.9%），其中 1 票噪声 10,805 → **752**（-93%）
      ``min_vote=2``：文件夹对  2,215 →   **829**（-62.6%）
      ≥10 票的「真同源」区：207 → **192**（保留 93%；掉的 15 对多是共享大众脸造成的假阳性，
      如「48套合集」↔「91大神唐伯虎」只因同批大众脸各得 15 票）

**纯只读**：不建索引、不改索引、不动磁盘文件。

性能（全库 26.7 万文件实测）：
  · CPU：降维 128 粗筛 + 瓦片分块矩阵乘 + 行最大预筛 → 粗筛约 95s，整流程约 97s
  · **GPU（``use_gpu=True``，可选）**：粗筛 95s → **10s（9.3x）**，整流程 97s → **13s（7.4x）**，
    且**候选对与 CPU 逐对完全一致**（见 ``candidate_pairs_gpu`` 的说明）。
  结果缓存 npz（约 5MB）→ 二次查询 0.1s。
  ⚠️ 别用 float16 做矩阵乘（numpy half 走慢路径，实测卡死 >400s；
     GPU 上 fp16 也比 fp32 慢，1650 实测 1.93s vs 1.11s）。
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from . import config as cfgmod
from . import order

log = logging.getLogger("drecall.dupe")

# ---------------- 默认参数（都能被请求覆盖） ----------------

DEF_MIN_SCORE = 0.99        # 「高置信相似」的余弦下限
DEF_LOW_DIM = 128           # 随机投影降维维度（粗筛用）
DEF_TH_LOW = 0.96           # 低维粗筛阈值（必须明显低于 min_score，留安全余量）
DEF_ROOT_CHILD = 20         # 「大型根目录」判据一：直接子目录数 >= 它 → 不参与比对（0 = 关闭）
DEF_ROOT_FILES = 3000       # 「大型根目录」判据二：夹内文件数 >= 它 → 不参与比对（0 = 关闭）
DEF_BCAST = 8               # 广播型文件判据：跨 >= K 个不同文件夹命中 → 它的票全部作废（0 = 关闭）
DEF_MAX_DIRPAIRS = 2000     # 返回的文件夹对上限（排序后截断）
DEF_MIN_VOTE = 1            # 返回的最低票数（1 = 全给）

BR, BC = 1024, 4096         # 矩阵乘瓦片分块（实测 128 维下最优）
PROJ_SEED = 20261002        # 投影矩阵种子（固定 → 缓存可复用）
SCORE_CHUNK = 50_000        # 复核时每批的候选数（控内存峰值）
READ_STEP = 40_000          # 读向量分块

# 票数分档（只用于展示与置信度标注，不是筛选条件 —— 分布是连续的，
# 没有「魔法阈值」；用法是「排序 + 置信度标注」）
BUCKETS: List[Tuple[str, int, int]] = [
    ("101+", 101, 1 << 30),
    ("30~100", 30, 100),
    ("10~29", 10, 29),
    ("4~9", 4, 9),
    ("2~3", 2, 3),
    ("1", 1, 1),
]
CONF_HIGH = 10   # 票数 >= 它 → 大概率同源
CONF_MID = 2     # 票数 >= 它 → 疑似


# ---------------- 工具 ----------------

def _norm_prefix(p: Any) -> str:
    return order.norm(str(p).strip().strip('"'))


def _under(path: str, roots: Sequence[str]) -> bool:
    """path（已 norm）是否落在任一 root（已 norm）之下（含 root 自身）。"""
    for r in roots:
        if not r:
            continue
        if path == r or path.startswith(r + os.sep):
            return True
    return False


def _like_esc(p: str) -> str:
    """SQLite ``LIKE ... ESCAPE '!'`` 的转义（路径里 ``_`` 很常见，必须转义）。"""
    return str(p).replace("!", "!!").replace("%", "!%").replace("_", "!_")


# 代表帧口径版本。改了「取哪一帧当代表」就把它 +1，让 data/dupe_cache 里的旧结果失效。
#   r1: 取 id 最小的一帧（= 视频首帧，实测是片头，0.0s 关键帧）
#   r2: 跳过片头的第 2 帧（见 order.repr_frame_sql）
REP_VERSION = "r2"


def cache_dir() -> Path:
    d = cfgmod.ROOT / "data" / "dupe_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cache_key(
    sources: Optional[Sequence[str]],
    exclude_paths: Optional[Sequence[str]],
    path_prefix: Optional[str],
    kind: str,
    low_dim: int,
    th_low: float,
    n_files: int,
    gen: int = 0,
) -> str:
    """缓存键 = 所有**影响候选对集合**的参数（与 min_score 无关）。

    这样用户只调 min_score 时能直接复用候选（复核 + 计票都是秒级）。

    ``gen``（= `MAX(frames.id)`）保证**重新索引后缓存自动失效** ——
    否则同一批文件重编码、n_files 不变，缓存会给出过期结果。

    ``REP_VERSION`` 是**代表帧口径**的版本号，和 gen 无关：改了取帧规则（比如
    从「首帧」改成「跳过片头的第 2 帧」）时，gen 不会变，必须靠它把旧缓存顶掉。
    """
    raw = "|".join(
        [
            ",".join(sorted(str(s) for s in (sources or []))),
            ",".join(sorted(_norm_prefix(p) for p in (exclude_paths or []))),
            _norm_prefix(path_prefix) if path_prefix else "",
            str(kind or ""),
            str(int(low_dim)),
            "%.4f" % float(th_low),
            str(int(n_files)),
            "g%d" % int(gen),
            REP_VERSION,
        ]
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def index_gen(con) -> int:
    """索引代数 = 当前最大帧 id（新索引必然让它变大）。缓存据此失效。"""
    try:
        r = con.execute("SELECT MAX(id) AS m FROM frames").fetchone()
        return int(r["m"] or 0)
    except Exception:
        return 0


# ---------------- 1. 收集代表帧 ----------------

def collect_repr(
    con,
    sources: Optional[Sequence[str]] = None,
    exclude_paths: Optional[Sequence[str]] = None,
    path_prefix: Optional[str] = None,
    kind: Optional[str] = None,
) -> Dict[str, Any]:
    """取范围内每个文件的**代表帧**（与 ``order.indexed_frames`` 同口径：id 最小那帧）。

    返回 dict：``paths`` / ``slots`` / ``dlab`` / ``dmap`` / ``dfiles``。
    · paths —— 归一化后的小写路径（**已排序** → 缓存键稳定、标签可复现）
    · slots —— 对应的 frames.id
    · dlab  —— 每个文件所属文件夹的整数标签
    · dmap  —— 文件夹路径 → 标签
    · dfiles—— 文件夹路径 → 该夹的文件数
    """
    where = ["fi.status = 'done'"]
    params: List[Any] = []
    if sources:
        what = [str(s) for s in sources if s]
        if not what:
            return _empty_repr()
        where.append("fi.source IN (%s)" % ",".join("?" * len(what)))
        params.extend(what)
    if kind in ("image", "video"):
        where.append("fi.kind = ?")
        params.append(kind)

    # 路径前缀 / 去除集**下推到 SQL**：全库 26.7 万行若在 Python 里筛要 1.4s，
    # 下推后只扫一遍 LIKE，实测降到 0.05s 量级。
    # 注意 LIKE 里的 `_` 是通配符（路径里 `_new`、`____jing` 很常见），必须 ESCAPE。
    pref = _norm_prefix(path_prefix) if path_prefix else ""
    excl = [_norm_prefix(p) for p in (exclude_paths or [])]
    if pref:
        where.append("lower(fi.path) LIKE ? ESCAPE '!'")
        params.append(_like_esc(pref + os.sep) + "%")
    for e in excl:
        if e:
            where.append("lower(fi.path) NOT LIKE ? ESCAPE '!'")
            params.append(_like_esc(e + os.sep) + "%")
    sql = (
        "SELECT fi.path AS path, "
        + order.repr_frame_sql("fi.id")
        + " AS sid FROM files fi WHERE "
        + " AND ".join(where)
    )
    rows = con.execute(sql, params).fetchall()

    pairs: List[Tuple[str, int]] = []
    for r in rows:
        sid = r["sid"]
        if sid is None:
            continue
        p = order.norm(r["path"])
        if pref and not (p == pref or p.startswith(pref + os.sep)):
            continue
        if excl and _under(p, excl):
            continue
        pairs.append((p, int(sid)))
    pairs.sort(key=lambda x: x[0])           # 排序 → 缓存键稳定、标签可复现

    paths = [p for p, _ in pairs]
    if not paths:
        return _empty_repr()
    slots = np.fromiter((s for _, s in pairs), dtype=np.int64, count=len(pairs))

    dmap: Dict[str, int] = {}
    dlab = np.empty(len(paths), dtype=np.int32)
    for i, p in enumerate(paths):
        d = os.path.dirname(p)
        j = dmap.get(d)
        if j is None:
            j = len(dmap)
            dmap[d] = j
        dlab[i] = j
    u, c = np.unique(dlab, return_counts=True)
    rev = {v: k for k, v in dmap.items()}
    dfiles = {rev[int(lab)]: int(cnt) for lab, cnt in zip(u.tolist(), c.tolist())}
    return {"paths": paths, "slots": slots, "dlab": dlab, "dmap": dmap, "dfiles": dfiles}


def _empty_repr() -> Dict[str, Any]:
    return {
        "paths": [], "slots": np.zeros(0, dtype=np.int64),
        "dlab": np.zeros(0, dtype=np.int32), "dmap": {}, "dfiles": {},
    }


# ---------------- 2. 结构剔除表 ----------------

def big_root_labels(
    dmap: Dict[str, int],
    dfiles: Dict[str, int],
    root_child_max: int,
    root_files_max: int = DEF_ROOT_FILES,
) -> Tuple[np.ndarray, List[str]]:
    """「大型根目录」的标签 —— 命中**任一**判据即算：

      · 判据一 ``root_child_max``：直接子目录数 >= 它（**容器夹**：挂着一堆子文件夹）
      · 判据二 ``root_files_max``：夹内文件数 >= 它（**堆场夹**：文件全平铺在自己身上，
        例如 ``D:\\media\\pool`` = 9267 个文件 / 只有 6 个直接子目录，
        判据一看不出来，但它显然不是「一份资源」）

    两者的**任一**都能置 0 关闭（不再是「0 = 全部命中」）。
    ⚠️ 判据二默认 3000 是**保守**取值：全库 267,210 文件里只有 3 个夹 >= 3000 文件
    （9267 / 3409 / 3151），影响的文件对仅 0.2%。调到 300 会连 88 个夹一起剔掉、
    其中不少是真资源大相册 —— 所以别随手调太低。
    """
    rcm = int(root_child_max or 0)
    rfm = int(root_files_max or 0)
    big: List[str] = []
    if rcm <= 0 and rfm <= 0:
        return np.zeros(0, dtype=np.int32), big
    child: Dict[str, int] = {}
    if rcm > 0:
        for d in dmap:
            par = os.path.dirname(d)
            if par and par != d:
                child[par] = child.get(par, 0) + 1
    for d in dmap:
        if rcm > 0 and child.get(d, 0) >= rcm:
            big.append(d)
        elif rfm > 0 and int(dfiles.get(d, 0)) >= rfm:
            big.append(d)
    big.sort()
    labs = np.array([dmap[d] for d in big], dtype=np.int32)
    return labs, big


def _is_direct_parent(a: str, b: str) -> bool:
    """a、b 是否**互为直接父子**（隔层的不算 —— 那种要保留）。"""
    a = a.rstrip("\\/")
    b = b.rstrip("\\/")
    return os.path.dirname(a) == b or os.path.dirname(b) == a


# ---------------- 3. 候选对 ----------------

def project(V: np.ndarray, dim: int, seed: int = PROJ_SEED) -> np.ndarray:
    """随机投影降维 + 重新归一化。实测 dim=128 时 0.95~0.98 各档召回全 100%。"""
    rng = np.random.default_rng(seed)
    P = (rng.standard_normal((V.shape[1], int(dim))) / np.sqrt(float(dim))).astype(np.float32)
    Vl = V @ P
    Vl /= np.maximum(np.linalg.norm(Vl, axis=1, keepdims=True), 1e-9)
    return Vl


def candidate_pairs(
    Vl: np.ndarray,
    th_low: float,
    on_tile: Optional[Callable[[int, int], None]] = None,
) -> Tuple[np.ndarray, np.ndarray]:
    """低维粗筛：所有 >= th_low 的 (i, j) 对，i < j。

    ⚠️ 三个关键点（都是实测换来的）：
      1) ``VlT`` 预转置 —— 别在每个瓦片里再转置一次（省 137MB 拷贝/瓦片）
      2) ``sel = flatnonzero(S.max(axis=1) >= th)`` 先定位命中行，再只对命中行 nonzero。
         直接对 1024x4096 全量 nonzero 是「候选收集 83s」的元凶，改完 14.7s。
      3) ★★★ ``gi`` **必须**是 ``sel[r] + s``，不是 ``r + s`` ★★★
         ``S[sel]`` 是花式索引生成的**子矩阵**，``np.nonzero`` 返回的 ``r`` 是它在子矩阵里的
         行号（0..len(sel)-1），要映射回原行必须过一层 ``sel[r]``。
         写成 ``r + s`` 会「漏一批 + 凭空造一批」：实测 2 万文件下，
         在 0.96 粗筛层漏掉 886 对（其中 545 对 512 维余弦 >= 0.99，即真同源漏检），
         同时多造 886 对（余弦中位 0.775，纯垃圾）。
         ⚠️ 这个 bug 极难被普通对拍发现 —— 如果参考实现也用 ``r + s``，两边会同错、看起来 100% 一致。
         验证必须用**写法不同**的参考（如直接 ``np.nonzero(S >= th)`` 对整块）。
    """
    N = Vl.shape[0]
    VlT = np.ascontiguousarray(Vl.T)
    ri_l: List[np.ndarray] = []
    ci_l: List[np.ndarray] = []
    for s in range(0, N, BR):
        e = min(s + BR, N)
        A = Vl[s:e]
        for c in range(s, N, BC):
            cc = min(c + BC, N)
            S = A @ VlT[:, c:cc]
            sel = np.flatnonzero(S.max(axis=1) >= th_low)
            if sel.size:
                r, q = np.nonzero(S[sel] >= th_low)
                if r.size:
                    gi = sel[r] + s
                    gj = q + c
                    keep = gi < gj
                    if keep.any():
                        ri_l.append(gi[keep].astype(np.int64))
                        ci_l.append(gj[keep].astype(np.int64))
        if on_tile is not None:
            on_tile(e, N)
    if not ri_l:
        return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64)
    return np.concatenate(ri_l), np.concatenate(ci_l)


def score_pairs(V: np.ndarray, ri: np.ndarray, ci: np.ndarray) -> np.ndarray:
    """用**原始 512 维**复核候选对的精确余弦（向量已归一化 → 点积即余弦）。"""
    out = np.empty(len(ri), dtype=np.float32)
    for i in range(0, len(ri), SCORE_CHUNK):
        r = ri[i: i + SCORE_CHUNK]
        c = ci[i: i + SCORE_CHUNK]
        out[i: i + SCORE_CHUNK] = np.einsum("ij,ij->i", V[r], V[c])
    return out


# ---------------- 3b. GPU 加速（可选） ----------------
#
# 实测（消费级独显 4GB / torch 2.5.1+cu124）：粗筛 9.9x、复核 9.1x，
# **候选对与 CPU 逐对完全一致**（不是近似 —— 因为粗筛阈值留了 0.03 余量，
# 浮点累加顺序差异不会翻越 0.96 这条线）。
#
# ⚠️ 显存预算（全库 26.7 万）：Vl 137MB + VlT 137MB + 瓦片 S(2048x16384) 134MB
#    ≈ 410MB，4GB 卡绰绰有余。若 OOM 会自动回退 CPU，不影响结果。

GPU_BR, GPU_BC = 2048, 16384      # GPU 瓦片尺寸（实测 4GB 卡下最优）
_gpu_state: Optional[Dict[str, Any]] = None
_gpu_probing = False


def gpu_info(force: bool = False, async_probe: bool = False) -> Dict[str, Any]:
    """探测 GPU 可用性。结果缓存，避免每次请求都 import torch（首次约 2~4s）。

    返回 ``{"ok": bool, "name": str, "reason": str}``。
    ``async_probe=True`` → **绝不同步阻塞**：没探测过就起个后台线程，
    立刻返回 ``{"pending": True}``（给高频调用的 ``/api/stats`` 用）。
    """
    global _gpu_state, _gpu_probing
    if _gpu_state is not None and not force:
        return dict(_gpu_state)
    if async_probe:
        if not _gpu_probing:
            _gpu_probing = True
            threading.Thread(target=lambda: gpu_info(force=True), daemon=True,
                             name="gpu-probe").start()
        return {"ok": False, "name": "", "reason": "检测中…", "pending": True}
    st: Dict[str, Any] = {"ok": False, "name": "", "reason": ""}
    try:
        import torch
    except Exception as e:
        st["reason"] = "未安装 torch（%s）" % type(e).__name__
        _gpu_state = st
        return dict(st)
    try:
        if not torch.cuda.is_available():
            st["reason"] = "torch 是 CPU 版，或没有可用的 CUDA 设备"
            _gpu_state = st
            return dict(st)
        st["ok"] = True
        st["name"] = torch.cuda.get_device_name(0)
        st["torch"] = torch.__version__
        try:
            free, total = torch.cuda.mem_get_info()
            st["vram_free_gb"] = round(free / 1024 ** 3, 2)
            st["vram_total_gb"] = round(total / 1024 ** 3, 2)
        except Exception:
            pass
    except Exception as e:
        st["reason"] = "%s: %s" % (type(e).__name__, e)
    _gpu_state = st
    return dict(st)


def _gpu_release() -> None:
    """尽力释放显存（失败无所谓）。"""
    try:
        import torch
        torch.cuda.empty_cache()
    except Exception:
        pass


def candidate_pairs_gpu(
    Vl: np.ndarray,
    th_low: float,
    on_tile: Optional[Callable[[int, int], None]] = None,
    BR: int = GPU_BR,
    BC: int = GPU_BC,
) -> Tuple[np.ndarray, np.ndarray]:
    """GPU 版低维粗筛。**与 CPU 版候选对完全一致**（已逐对对拍验证）。

    输入 ``Vl`` 必须已归一化（``project()`` 的输出即是）。
    """
    import torch

    X = torch.from_numpy(np.ascontiguousarray(Vl)).cuda()
    XT = X.T.contiguous()
    n = X.shape[0]
    ri_l: List[Any] = []
    ci_l: List[Any] = []
    try:
        for s in range(0, n, BR):
            e = min(s + BR, n)
            A = X[s:e]
            for c in range(s, n, BC):
                cc = min(c + BC, n)
                S = A @ XT[:, c:cc]
                sel = (S.max(dim=1).values >= th_low).nonzero(as_tuple=True)[0]
                if sel.numel():
                    r, q = (S[sel] >= th_low).nonzero(as_tuple=True)
                    if r.numel():
                        gi = sel[r] + s          # ★ 必须过一层 sel[]，见 CPU 版注释
                        gj = q + c
                        keep = gi < gj
                        if bool(keep.any()):
                            ri_l.append(gi[keep])
                            ci_l.append(gj[keep])
            if on_tile is not None:
                on_tile(e, n)
        if not ri_l:
            return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64)
        ri = torch.cat(ri_l).to("cpu", torch.int64).numpy()
        ci = torch.cat(ci_l).to("cpu", torch.int64).numpy()
        return ri, ci
    finally:
        del X, XT
        ri_l.clear()
        ci_l.clear()
        _gpu_release()


# ---------------- 3c. 广播型文件剪枝 ----------------
#
# 为什么必须有这条（实测全库 26.7 万文件）：
#   463 个文件（占 0.17%）跨 >= 8 个文件夹命中 → 制造了 **78.1%** 的文件夹对噪声。
#   最极端的一个文件跨了 **162 个夹** → 这 162 个夹两两互投，C(162,2) ≈ 13,000 对。
#   ``vote = min(...)`` 只防「一个文件对同一个夹投多票」，防不住这种「一对多」的广播。
#
# 判据：某文件在 >= K 个**不同文件夹**里都能找到 >= min_score 的对应 → 判为通用素材，
#       凡是它参与的文件对**全部作废**（不是只减 1 票 —— 它本身就是噪声源）。
# 纯后处理，不动投票口径；K=0 关闭。

def broadcast_prune(
    dlab: np.ndarray,
    paths: Sequence[str],
    ri: np.ndarray,
    ci: np.ndarray,
    n_dirs: int,
    bcast_max: int,
) -> Tuple[np.ndarray, List[Dict[str, Any]]]:
    """标记「广播型文件」并把它们参与的对全部剔除。

    返回 ``(keep_mask, top, n_bad)``：
      · ``keep_mask`` —— 与 ``ri`` / ``ci`` 等长的布尔数组（True = 保留）
      · ``top`` —— 跨夹命中数最多的文件（诊断用），[{dirs, path}, ...]
      · ``n_bad`` —— 判为通用素材的文件总数（top 只截前 20 条，别拿它算数）

    传入的 ``ri`` / ``ci`` 必须是**已通过分数 + 跨夹 + 大型根目录**筛选的对。
    """
    if len(ri) == 0 or int(bcast_max or 0) <= 0:
        return np.ones(len(ri), dtype=bool), [], 0
    nd = int(n_dirs)
    nf = len(paths)
    # 文件 i 命中的是**对端**那个夹：i 在 lo 侧 → 命中的是 hi 夹，反之亦然。
    fi = np.concatenate([ri, ci]).astype(np.int64)
    di = np.concatenate([dlab[ci], dlab[ri]]).astype(np.int64)
    # (文件, 夹) 去重 → 每个文件跨了几个**不同**的夹
    uniq = np.unique(fi * np.int64(nd) + di)
    fu, fc = np.unique(uniq // nd, return_counts=True)
    sel = fc >= int(bcast_max)
    if not sel.any():
        return np.ones(len(ri), dtype=bool), [], 0
    bad = fu[sel]
    flags = np.zeros(nf, dtype=bool)
    flags[bad] = True
    mask = ~(flags[ri] | flags[ci])
    order = np.argsort(-fc[sel])[:20]
    top = [{"dirs": int(fc[sel][i]), "path": str(paths[int(fu[sel][i])])} for i in order]
    return mask, top, int(bad.size)


# ---------------- 4. 计票 ----------------

def vote_dirs(
    dlab: np.ndarray, ri: np.ndarray, ci: np.ndarray, n_dirs: int, n_files: int
) -> Dict[int, int]:
    """按文件夹对聚合投票。**vote = min(左夹命中数, 右夹命中数)**。

    这是「一个文件对另一个文件夹最多投一票」的双向实现：
      · A 里 1 个「大众脸」文件匹配 B 里 15 个 → A 侧 1、B 侧 15 → min = 1 ✅
      · 两个完全相同的夹各 397 文件 → min = 397 ✅

    键 = ``lo * n_dirs + hi``（lo/hi 是排序后的夹标签）。
    """
    if len(ri) == 0:
        return {}
    nd = int(n_dirs)
    nf = int(n_files)
    la = dlab[ri].astype(np.int64)
    lb = dlab[ci].astype(np.int64)
    lo = np.minimum(la, lb)
    hi = np.maximum(la, lb)
    key = lo * nd + hi
    f0 = np.where(la == lo, ri, ci)      # 落在 lo 夹那一侧的文件
    f1 = np.where(la == lo, ci, ri)
    u0, _ = np.unique(key * nf + f0, return_counts=True)
    u1, _ = np.unique(key * nf + f1, return_counts=True)
    k0, n0 = np.unique(u0 // nf, return_counts=True)
    k1, n1 = np.unique(u1 // nf, return_counts=True)
    d0 = dict(zip(k0.tolist(), n0.tolist()))
    d1 = dict(zip(k1.tolist(), n1.tolist()))
    return {int(k): min(d0.get(k, 0), d1.get(k, 0)) for k in set(d0) | set(d1)}


def pair_best(
    dlab: np.ndarray, ri: np.ndarray, ci: np.ndarray,
    n_dirs: int, scores: np.ndarray,
) -> Dict[int, float]:
    """每个「文件夹对」里**最高**的那一对文件相似度，键与 ``vote_dirs`` 完全一致
    （``lo * n_dirs + hi``，lo/hi 排序后）。

    界面拿它显示「最高 99.8%」——票数只说"有多少对相似"，说不清"最像到什么程度"；
    功能五跳功能二看明细时也用它填卡片的最高相似度。
    """
    if len(ri) == 0:
        return {}
    nd = int(n_dirs)
    la = dlab[ri].astype(np.int64)
    lb = dlab[ci].astype(np.int64)
    key = np.minimum(la, lb) * nd + np.maximum(la, lb)
    uk, inv = np.unique(key, return_inverse=True)
    mx = np.zeros(len(uk), dtype=np.float32)
    # np.maximum.at 是「无缓冲」累积，同一夹对的多条会取最大（不能用 += 那类写法）
    np.maximum.at(mx, inv.reshape(-1), np.asarray(scores, dtype=np.float32))
    return {int(u): float(m) for u, m in zip(uk.tolist(), mx.tolist())}


# ---------------- 5. 主流程 ----------------

def _bucket(vote: int) -> str:
    for name, lo, hi in BUCKETS:
        if lo <= vote <= hi:
            return name
    return "1"


def _conf(vote: int) -> str:
    if vote >= CONF_HIGH:
        return "high"
    if vote >= CONF_MID:
        return "mid"
    return "low"


def compute(
    con,
    store,
    sources: Optional[Sequence[str]] = None,
    exclude_paths: Optional[Sequence[str]] = None,
    path_prefix: Optional[str] = None,
    kind: str = "",
    min_score: float = DEF_MIN_SCORE,
    min_vote: int = DEF_MIN_VOTE,
    low_dim: int = DEF_LOW_DIM,
    root_child_max: int = DEF_ROOT_CHILD,
    root_files_max: int = DEF_ROOT_FILES,
    broadcast_max: int = DEF_BCAST,
    max_dir_pairs: int = DEF_MAX_DIRPAIRS,
    use_cache: bool = True,
    refresh: bool = False,
    use_gpu: bool = False,
    on_progress: Optional[Callable[[float, str, str], None]] = None,
) -> Dict[str, Any]:
    """主入口：返回结构化结果。**纯只读。**

    ``on_progress(pct, stage, msg)`` 会被反复调用（0~100）。
    ``refresh=True`` → 删掉这份缓存并重算（并写回）。
    ``use_gpu=True`` → 粗筛走 CUDA（结果与 CPU 逐对一致；失败自动回退，不报错）。
    """
    t_all = time.perf_counter()
    timings: Dict[str, float] = {}

    _last: List[Any] = [None, -1.0]

    def _p(pct: float, stage: str, msg: str = "") -> None:
        if on_progress is None:
            return
        # 节流：同一阶段内百分比变化 < 1.0 就跳过（矩阵乘会回调几百次）
        if pct < 100.0 and stage == _last[0] and abs(pct - _last[1]) < 1.0:
            return
        _last[0], _last[1] = stage, pct
        try:
            on_progress(float(pct), stage, msg)
        except Exception:      # 进度回调绝不能把计算带崩
            pass

    _p(0.0, "collect", "读取索引元数据…")
    t = time.perf_counter()
    rep = collect_repr(con, sources, exclude_paths, path_prefix, kind or None)
    paths, slots, dmap, dfiles = rep["paths"], rep["slots"], rep["dmap"], rep["dfiles"]
    n_files, n_dirs = len(paths), len(dmap)
    timings["collect"] = round(time.perf_counter() - t, 3)

    base = {
        "files": n_files, "dirs": n_dirs, "candidates": 0, "pairs": 0, "dir_pairs": 0,
        "bucket": {}, "items": [], "truncated": False, "cached": False,
        "timings": timings, "cached_at": None,
        "params": {"min_score": float(min_score), "min_vote": int(min_vote),
                   "low_dim": int(low_dim), "root_child_max": int(root_child_max),
                   "root_files_max": int(root_files_max), "broadcast_max": int(broadcast_max),
                   "use_gpu": bool(use_gpu)},
        "backend": "",                       # "gpu" / "cpu" / "cache"
        "device": "",                        # 本次实际用来算的设备（型号 / "CPU" / "缓存"）
        "dropped": {"same_dir": 0, "big_root": 0, "parent_child": 0,
                    "below_vote": 0, "broadcast": 0},
        "big_roots": [],
        "broadcast_files": 0,                # 被判为「通用素材」的文件数
        "broadcast_top": [],                 # 跨夹最多的文件（诊断用，最多 20 条）
    }
    if n_files == 0:
        base["elapsed_ms"] = round((time.perf_counter() - t_all) * 1000, 1)
        return base
    _p(3.0, "collect", "范围内 %d 个文件 / %d 个文件夹" % (n_files, n_dirs))

    # 粗筛阈值始终比目标低 >= 0.03 → 调 min_score 不用重算候选
    th_low = max(0.0, min(float(DEF_TH_LOW), float(min_score) - 0.03))
    gen = index_gen(con)
    key = cache_key(sources, exclude_paths, path_prefix, kind, low_dim, th_low,
                    n_files, gen)
    cpath = cache_dir() / ("cand_%s.npz" % key)
    base["cache_key"] = key
    if refresh:
        use_cache = True                      # 重算后照常写回，供下次复用
        try:
            cpath.unlink()
        except OSError:
            pass

    ri: Optional[np.ndarray] = None
    ci: Optional[np.ndarray] = None
    exact: Optional[np.ndarray] = None
    cached = False
    if use_cache and cpath.exists():
        try:
            z = np.load(cpath, allow_pickle=False)
            ri, ci, exact = z["ri"], z["ci"], z["exact"]
            cached = True
            base["backend"] = "cache"
            base["device"] = "缓存"
            _p(78.0, "cache", "命中缓存（%d 个候选对）" % len(ri))
        except Exception as e:
            log.warning("候选缓存读取失败，重算：%s", e)
            ri = ci = exact = None

    if ri is None:
        _p(5.0, "vectors", "读取向量（%d 个）…" % n_files)
        t = time.perf_counter()
        V = np.empty((n_files, store.dim), dtype=np.float32)
        for s0 in range(0, n_files, READ_STEP):
            e0 = min(s0 + READ_STEP, n_files)
            V[s0:e0] = store.read_gather(slots[s0:e0])
            _p(5.0 + 6.0 * e0 / n_files, "vectors", "读取向量 %d/%d" % (e0, n_files))
        V /= np.maximum(np.linalg.norm(V, axis=1, keepdims=True), 1e-9)
        timings["vectors"] = round(time.perf_counter() - t, 3)

        t = time.perf_counter()
        _p(12.0, "project", "降维到 %d 维…" % low_dim)
        Vl = project(V, int(low_dim))
        timings["project"] = round(time.perf_counter() - t, 3)

        t = time.perf_counter()
        tile_step = GPU_BR if use_gpu else BR
        total_blocks = (n_files + tile_step - 1) // tile_step

        def _tile(done: int, _total: int) -> None:
            _p(14.0 + 60.0 * (done / max(n_files, 1)), "matrix",
               "相似度矩阵 %d/%d 块" % ((done + tile_step - 1) // tile_step, total_blocks))

        backend = "cpu"
        ri = ci = None                      # type: ignore[assignment]
        if use_gpu:
            info = gpu_info()
            if info["ok"]:
                _p(13.5, "matrix", "GPU 粗筛（%s）…" % (info.get("name") or "CUDA"))
                try:
                    ri, ci = candidate_pairs_gpu(Vl, th_low, _tile)
                    backend = "gpu"
                except Exception as e:
                    log.warning("GPU 粗筛失败，自动回退 CPU：%s", e)
                    _gpu_release()
                    ri = ci = None
            else:
                log.info("GPU 不可用（%s），用 CPU", info.get("reason"))
        if ri is None:
            ri, ci = candidate_pairs(Vl, th_low, _tile)
        timings["matrix"] = round(time.perf_counter() - t, 3)
        timings["backend"] = backend
        # backend 只说明「走哪条路」，device 说明「本次实际用来算的设备」
        base["backend"] = "gpu" if backend == "gpu" else "cpu"
        base["device"] = (gpu_info().get("name") or "GPU") if backend == "gpu" else "CPU"
        del Vl

        _p(76.0, "score", "复核 %d 个候选对…" % len(ri))
        t = time.perf_counter()
        exact = score_pairs(V, ri, ci)
        timings["score"] = round(time.perf_counter() - t, 3)
        del V

        if use_cache:
            try:
                np.savez_compressed(
                    cpath,
                    ri=ri.astype(np.int64), ci=ci.astype(np.int64),
                    exact=exact.astype(np.float32),
                )
                timings["cache_save"] = round(time.perf_counter() - t, 3)
            except Exception as e:
                log.warning("候选缓存写入失败：%s", e)

    # ---- 阈值筛选 + 剔同夹 + 剔大型根目录 + 剪广播型文件 ----
    _p(88.0, "vote", "按文件夹对计票…")
    t = time.perf_counter()
    dlab = rep["dlab"]
    ok_score = exact >= float(min_score)
    ok_dir = dlab[ri] != dlab[ci]
    dropped_same = int(np.count_nonzero(ok_score & ~ok_dir))

    labs, big = big_root_labels(dmap, dfiles, root_child_max, root_files_max)
    if labs.size:
        ok_big = ~(np.isin(dlab[ri], labs) | np.isin(dlab[ci], labs))
    else:
        ok_big = np.ones(len(ri), dtype=bool)
    dropped_big = int(np.count_nonzero(ok_score & ok_dir & ~ok_big))

    keep = ok_score & ok_dir & ok_big
    ri2, ci2 = ri[keep], ci[keep]
    sc2 = exact[keep]                       # 跟着 ri2/ci2 走的精确分（下面算「夹对最高分」用）
    timings["filter"] = round(time.perf_counter() - t, 3)

    # 广播型文件剪枝（必须排在计票**之前**：它不是「减 1 票」，而是把票源整体作废）
    t = time.perf_counter()
    bmask, btop, bcast_files = broadcast_prune(
        dlab, paths, ri2, ci2, n_dirs, broadcast_max)
    dropped_bcast = int(np.count_nonzero(~bmask))
    ri2, ci2 = ri2[bmask], ci2[bmask]
    sc2 = sc2[bmask]
    timings["prune"] = round(time.perf_counter() - t, 3)
    n_pairs = int(len(ri2))

    t = time.perf_counter()
    votes = vote_dirs(dlab, ri2, ci2, n_dirs, n_files)
    best_map = pair_best(dlab, ri2, ci2, n_dirs, sc2)     # 夹对 → 最高相似度
    timings["vote"] = round(time.perf_counter() - t, 3)

    # ---- 剔直接父子 + 排序 + 分档 ----
    t = time.perf_counter()
    rev = {v: k for k, v in dmap.items()}
    dropped_pc = 0
    dropped_low = 0
    items: List[Dict[str, Any]] = []
    for k, v in votes.items():
        if v < int(min_vote):
            dropped_low += 1
            continue
        da = rev.get(int(k // n_dirs), "")
        db = rev.get(int(k % n_dirs), "")
        if not da or not db:
            continue
        if _is_direct_parent(da, db):
            dropped_pc += 1
            continue
        na = int(dfiles.get(da, 0))
        nb = int(dfiles.get(db, 0))
        va = float(v) / float(na or 1)      # A 夹被覆盖的比例
        vb = float(v) / float(nb or 1)      # B 夹被覆盖的比例
        items.append({
            "vote": int(v),
            # ratio 保留（= 较小一侧的覆盖 = max(va, vb)）—— 排序与兼容用
            "ratio": round(float(v) / float(min(na, nb) or 1), 4),
            # ★ 拆成两个：一眼看出是「完全同源」还是「大夹里蹭了一个小夹」
            #   （实测有 669 文件 ↔ 1 文件 的 case，旧口径显示「重合率 100%」，误导）
            "cover_a": round(va, 4),
            "cover_b": round(vb, 4),
            "conf": _conf(int(v)),
            # 这一夹对里**最像**的一对文件有多像（票数说"有多少对"，它说"最像到什么程度"）
            "best": round(float(best_map.get(int(k), 0.0)), 4),
            "a": {"path": da, "name": os.path.basename(da), "files": na},
            "b": {"path": db, "name": os.path.basename(db), "files": nb},
        })
    items.sort(key=lambda x: (-x["vote"], -x["ratio"], x["a"]["path"]))
    timings["rank"] = round(time.perf_counter() - t, 3)

    bucket: Dict[str, int] = {}
    for it in items:
        bn = _bucket(it["vote"])
        bucket[bn] = bucket.get(bn, 0) + 1
    total_items = len(items)

    base.update({
        "candidates": int(len(ri)),
        "pairs": n_pairs,
        "dir_pairs": total_items,
        "bucket": bucket,
        "items": items[: int(max_dir_pairs)],
        "truncated": total_items > int(max_dir_pairs),
        "cached": cached,
        "cached_at": (
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cpath.stat().st_mtime))
            if cached and cpath.exists() else None
        ),
        "params": base["params"] | {"th_low": float(th_low)},
        "dropped": {
            "same_dir": dropped_same,
            "big_root": dropped_big,
            "parent_child": dropped_pc,
            "below_vote": dropped_low,
            "broadcast": dropped_bcast,
        },
        "big_roots": big[:40],
        "broadcast_files": int(bcast_files),
        "broadcast_top": btop,
        "elapsed_ms": round((time.perf_counter() - t_all) * 1000, 1),
    })
    _p(100.0, "done", "完成：%d 个文件夹对" % total_items)
    return base


def clear_cache(prefix: str = "") -> int:
    """清缓存（返回删了几个文件）。``prefix`` 为空则全清。"""
    n = 0
    for f in cache_dir().glob("cand_%s*.npz" % prefix):
        try:
            f.unlink()
            n += 1
        except OSError:
            pass
    return n
