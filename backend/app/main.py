"""FastAPI 服务：网页 + 检索 + 索引任务。

启动：python -m app.main    （或 run.bat）
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np  # noqa: F401  （保留：编码返回值类型标注用得到）
from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from PIL import Image

from . import config as cfgmod
from . import db, dupe, embed, ingest, match, missing, order, thumbs, video
from .index import VectorStore
from .search import Searcher

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s"
)
log = logging.getLogger("drecall")

CFG: Dict[str, Any] = cfgmod.load()
cfgmod.ensure_dirs(CFG)
thumbs.configure(CFG["thumb"]["max_side"], CFG["thumb"]["cache_items"])

CON = db.connect(cfgmod.db_path(CFG))
WEB_DIR = cfgmod.ROOT / "web"

DB_LOCK = threading.Lock()
SEARCH_LOCK = threading.Lock()
ENC_LOCK = threading.Lock()
JOB_LOCK = threading.Lock()

STORE: Optional[VectorStore] = None
SEARCHER: Optional[Searcher] = None
ENCODER = None

JOB: Dict[str, Any] = {
    "state": "idle", "kind": "", "label": "", "source": None,
    "stage": "", "message": "", "done": 0, "total": 0, "stages": {},
    "started": 0.0, "finished": 0.0, "result": None, "error": None,
}
# 待跑任务队列（增量复查可以连着点，排在当前任务后面）
JOB_QUEUE: deque = deque()
STAGE_LABELS = {
    "index": "总进度", "model": "加载模型", "scan": "扫描目录",
    "image": "图片编码", "video": "视频索引",
}


# ---------------- 模型 / 向量库 ----------------

def detect_dim() -> Optional[int]:
    """从 config.json 里读维度，避免为了知道维度去加载 torch。"""
    f = cfgmod.model_dir(CFG) / "config.json"
    if not f.exists():
        return None
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return None
    return int(d.get("projection_dim") or 512)


def model_ready() -> bool:
    return detect_dim() is not None


def ensure_store(dim: Optional[int] = None) -> Optional[VectorStore]:
    global STORE, SEARCHER
    if STORE is not None:
        return STORE
    dim = dim or detect_dim()
    if not dim:
        return None
    STORE = VectorStore(cfgmod.store_dir(CFG), dim)
    SEARCHER = Searcher(CON, STORE)
    log.info("向量库就绪：dim=%d capacity=%d", STORE.dim, STORE.info()["capacity"])
    return STORE


def get_encoder():
    """加载模型（首次约十几秒），顺带把向量库对上号。"""
    global ENCODER
    with ENC_LOCK:
        if ENCODER is None:
            enc = embed.Encoder(
                cfgmod.model_dir(CFG), CFG["model"]["device"], CFG["model"]["batch_size"]
            )
            st = ensure_store(enc.dim)
            if st is not None:
                st.check_model(enc.model_name)
            ENCODER = enc
        return ENCODER


# ---------------- 任务 ----------------

def _job_progress(
    stage: str,
    done: int,
    total: int,
    msg: str,
    eta: Optional[float] = None,
    finished: bool = False,
    note: str = "",
) -> None:
    """更新某个阶段的进度（扫描/图片编码/视频索引各自一条，界面并行显示）。

    stages 整体换新 dict 再赋值：读取线程拿到的永远是完整的一份，不会撞上
    「序列化到一半 key 变了」。
    """
    stages = dict(JOB.get("stages") or {})
    rec = dict(
        stages.get(stage)
        or {"label": STAGE_LABELS.get(stage, stage), "state": "running",
            "done": 0, "total": 0, "eta": None, "message": "", "note": ""}
    )
    rec["done"] = int(done)
    rec["total"] = int(total)
    rec["message"] = msg
    rec["note"] = note or ""
    done_now = bool(finished) or (total > 0 and done >= total)
    rec["state"] = "done" if done_now else "running"
    rec["eta"] = 0 if done_now else (None if eta is None else max(0, int(eta)))
    stages[stage] = rec
    JOB["stages"] = stages
    if not finished:
        JOB["stage"] = stage
        JOB["message"] = msg
        JOB["done"] = int(done)
        JOB["total"] = int(total)


def _queue_view() -> List[Dict[str, Any]]:
    with JOB_LOCK:
        return [
            {"kind": q["kind"], "label": q["label"], "source": q.get("source")}
            for q in JOB_QUEUE
        ]


def job_view() -> Dict[str, Any]:
    out = {k: v for k, v in JOB.items() if k != "result"}
    out["queue"] = _queue_view()
    return out


def _job_begin(kind: str, label: str, source: Optional[str]) -> None:
    """切换当前任务（调用方须持有 JOB_LOCK）。"""
    JOB.update(
        state="running", kind=kind, label=label or kind, source=source,
        stage="", message="准备中…", done=0, total=0, stages={},
        started=time.time(), finished=0.0, result=None, error=None,
    )


def _job_runner(item: Dict[str, Any]) -> None:
    """跑完一个任务后紧接着取队列里的下一个，队列空了才真正停下来。"""
    while True:
        try:
            res = item["fn"]()
            JOB.update(state="done", result=res, message="完成")
        except Exception as e:
            log.exception("任务失败：%s", item["kind"])
            JOB.update(state="error", message=f"{type(e).__name__}: {e}", error=str(e)[:500])
        JOB["finished"] = time.time()
        with JOB_LOCK:
            nxt = JOB_QUEUE.popleft() if JOB_QUEUE else None
            if nxt is not None:
                log.info("开始队列中的任务：%s", nxt["label"])
                _job_begin(nxt["kind"], nxt["label"], nxt.get("source"))
        if nxt is None:
            return
        item = nxt


def start_job(
    kind: str,
    fn,
    label: str = "",
    source: Optional[str] = None,
    queue: bool = False,
) -> str:
    """返回 started（立即开始）/ queued（已排队）/ busy（有任务在跑且不允许排队）。"""
    item = {"kind": kind, "label": label or kind, "source": source, "fn": fn}
    with JOB_LOCK:
        if JOB["state"] == "running":
            if not queue:
                return "busy"
            JOB_QUEUE.append(item)
            return "queued"
        _job_begin(kind, label, source)
    threading.Thread(target=_job_runner, args=(item,), name=f"job-{kind}", daemon=True).start()
    return "started"


def _do_scan():
    """任务线程用独立连接：SQLite 连接不跨线程共享，避免游标状态互相踩。"""
    con = db.connect(cfgmod.db_path(CFG))
    try:
        with DB_LOCK:
            out = ingest.scan(con, CFG, _job_progress)
    finally:
        con.close()
    _invalidate()
    return out


def _do_index(retry_errors: bool = False, only: Optional[str] = None,
              folder: Optional[str] = None, full: bool = False):
    _job_progress("model", 0, 0, "加载模型…")
    enc = get_encoder()
    _job_progress("model", 1, 1, "模型就绪", finished=True)
    con = db.connect(cfgmod.db_path(CFG))
    try:
        with DB_LOCK:
            out = ingest.run(
                con, CFG, STORE, enc, _job_progress, retry_errors=retry_errors,
                only=only, folder=folder, full=full,
            )
    finally:
        con.close()
    _invalidate()
    return out


def _invalidate() -> None:
    if SEARCHER is not None:
        SEARCHER.invalidate()


# 模型已在本地就顺手把向量库开出来，这样状态栏一打开就能看到容量
if model_ready():
    try:
        ensure_store()
    except Exception as e:  # 维度不一致之类的问题不该拦住服务启动
        log.warning("向量库初始化失败：%s", e)


app = FastAPI(title="Drecall", version="0.1.0")


# ---------------- 页面 ----------------

@app.get("/")
def index():
    f = WEB_DIR / "index.html"
    if not f.exists():
        return HTMLResponse("<h1>web/index.html 缺失</h1>", status_code=500)
    return FileResponse(f, media_type="text/html; charset=utf-8")


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)


# ---------------- 状态 ----------------

@app.get("/api/stats")
def api_stats():
    st = db.stats(CON)
    srcs = cfgmod.sources(CFG, only_existing=False)
    st.update(
        {
            "job": job_view(),
            "model_ready": model_ready(),
            "model_loaded": ENCODER is not None,
            "model_dir": str(cfgmod.model_dir(CFG)),
            "device": CFG["model"]["device"],
            "store": STORE.info() if STORE else None,
            "sources": [
                {"name": s["name"], "path": str(s["path"]), "kind": s["kind"]} for s in srcs
            ],
            # 能力标记：桌面端（sortFile）靠它判断「后端是不是旧版本、参数会不会被忽略」。
            # 有新接口/新参数就往这里加一条，改完记得重启服务（旧进程不会自己更新）。
            "caps": {
                "folder_order": True,            # POST /api/folder_order
                "folder_match": True,            # POST /api/folder_match
                "search_scope": True,            # search 的 collection/source/exclude
                "folder_match_scope": True,      # folder_match 的 collection/source/exclude
                "folder_match_kind": True,       # folder_match 的 kind=image/video
                "folder_match_more": True,       # POST /api/folder_match_more（单个目标文件夹的全部相似对）
                "folder_match_self": True,       # folder_match_more 的 exclude_self（同夹自查：屏蔽自配对）
                "folder_match_multi_frame": True,  # folder_match_more 的 multi_frame（视频多帧对比：时间对齐均值，备用方案）
                "file_match": True,              # POST /api/file_match（单视频/单图查库：按文件聚合）
                "missing_update": True,          # POST /api/missing/update（改名/移动/删除）
                "search_reuse": True,            # /api/search 的 path 参数：命中已入库文件就不重新编码
                "folder_sync": True,             # POST /api/job/folder（拖入文件夹只更新它的索引）
                "file_missing": True,            # POST /api/files/missing（删进回收站后立刻标失效）
                "find_dupes": True,              # POST /api/find_dupes（全库相似资源发现，功能五）
                "find_dupes_gpu": True,          # find_dupes 的 use_gpu 参数（粗筛走 CUDA）
            },
            # GPU 状态（桌面端用它决定「GPU 加速」勾选框是否可点）
            # ⚠️ 用 async_probe：绝不让 /api/stats 卡在首次 import torch（2~4s）
            "gpu": dupe.gpu_info(async_probe=True),
        }
    )
    return st


# ---------------- 检索 ----------------

def _resolve_scope(
    collection: Optional[str], source: Optional[str], exclude: Optional[str]
) -> Tuple[Optional[List[str]], Optional[List[str]], Dict[str, Any]]:
    """把「查询集 / 目录 / 去除集」解析成 (sources, exclude_paths, 回显信息)。

    · collection 给了 → 只在该集合包含的来源里搜（sources 列表）
    · source 给了     → 再收窄到这一个来源；两个都给了取交集
    · exclude 给了    → 该去除集里的文件夹（含子目录）不参与
    三个都没给 → (None, None, {})，即全库（保持老行为，少一次 SQL）。

    /api/search 与 /api/folder_match 共用这一套，避免两边口径漂移。
    """
    only_srcs: Optional[List[str]] = None
    exclude_paths: Optional[List[str]] = None
    echo: Dict[str, Any] = {}
    if collection:
        col = next(
            (c for c in (CFG.get("collections") or []) if str(c.get("name")) == collection),
            None,
        )
        if col is None:
            raise HTTPException(404, f"集合不存在：{collection}")
        only_srcs = [str(s) for s in (col.get("sources") or [])]
        if not only_srcs:
            raise HTTPException(400, f"集合「{collection}」没有包含任何来源")
        echo["collection"] = collection
    if source:
        only_srcs = [source] if only_srcs is None else [s for s in only_srcs if s == source]
        if not only_srcs:
            raise HTTPException(400, f"目录「{source}」不在所选查询集里")
        echo["source"] = source
    if exclude:  # 去除集（按路径）：这些文件夹及其子目录下的内容从查询范围里排除
        eset = next((s for s in _exclude_sets() if s["name"] == exclude), None)
        if eset is None:
            raise HTTPException(404, f"去除集不存在：{exclude}")
        exclude_paths = eset["paths"]
        echo["exclude"] = exclude
    return only_srcs, exclude_paths, echo


def _indexed_vector(raw_path: str) -> Optional[np.ndarray]:
    """图片查询的快捷路径：这张图已经在索引里、而且没变过 → 直接拿现成向量。

    以前 /api/search 是无条件 encode_images 的，哪怕这张图刚从库里搜出来、
    库里明明存着它的向量。省下的是**单张图的编码**（几十毫秒级），
    不是搜索的大头（整库扫描才是），但白扔的活没必要干。

    对不上的情况一律返回 None 走重新编码：路径不在库里、文件已被改过
    （大小或修改时间对不上，说明库里的向量是旧的）、拿不到向量。
    """
    p = str(raw_path or "").strip().strip('"')
    if not p:
        return None
    try:
        st = os.stat(p)
    except OSError:
        return None
    # 路径大小写一律不敏感地比（库里存的是磁盘原始大小写）
    key = os.path.normcase(os.path.normpath(p))
    row = CON.execute(
        "SELECT id, size, mtime FROM files WHERE lower(path)=? AND status='done'", (key,)
    ).fetchone()
    if row is None:
        return None
    if int(row["size"]) != st.st_size or abs(float(row["mtime"]) - st.st_mtime) > 0.5:
        return None
    # 和 order.indexed_frames 同一个口径：跳过片头取第 2 帧（见 order.repr_frame_sql）
    fr = CON.execute(
        f"SELECT {order.repr_frame_sql('?')} AS id", (int(row["id"]), int(row["id"]))
    ).fetchone()
    if fr is None or fr["id"] is None:
        return None
    ensure_store()
    if STORE is None:
        return None
    v = np.asarray(STORE.read(np.asarray([int(fr["id"])], dtype=np.int64))[0], dtype=np.float32)
    n = float(np.linalg.norm(v))
    if n <= 1e-6:
        return None
    # 必须重新归一化：向量在库里是 fp16 存的，长度会差个万分之一左右。
    # 不归一化的话「自己搜自己」的分数是 1.0001 而不是 1.0，和编码出来的
    # 查询向量也不是同一个尺度（所有分数会整体差一点点）。
    return v / n


@app.post("/api/search")
async def api_search(
    image: Optional[UploadFile] = File(None),
    text: Optional[str] = Form(None),
    path: Optional[str] = Form(None),
    kind: Optional[str] = None,
    limit: Optional[int] = None,
    min_score: Optional[float] = None,
    collection: Optional[str] = None,
    source: Optional[str] = None,
    exclude: Optional[str] = None,
):
    if not model_ready():
        raise HTTPException(503, f"模型未就绪，请先运行 python -m app.fetch_model（{cfgmod.model_dir(CFG)}）")
    ensure_store()
    if SEARCHER is None or SEARCHER.count() == 0:
        raise HTTPException(409, "索引为空，请先在页面上点「建立索引」")

    # 搜索范围＝纯筛选（不扫描、不复查）：集合与单目录都只是限定条件，两个都给了就取交集
    only_srcs, exclude_paths, _echo = _resolve_scope(collection, source, exclude)

    qtext = (text or "").strip()
    enc = get_encoder()
    if qtext:  # 文字搜图：encode_text 与图像向量同一空间（都 L2 归一化），不需要重建索引
        with SEARCH_LOCK:
            vec = enc.encode_text([qtext])[0]
        query_info: Dict[str, Any] = {"text": qtext}
    elif image is not None:
        raw = await image.read()
        try:
            im = Image.open(io.BytesIO(raw))
            im.load()
        except Exception as e:
            raise HTTPException(400, f"图片无法解析：{e}")
        im = im.convert("RGB")
        # 客户端知道这张图在磁盘上的路径时（桌面端 sortFile 会把 image_path 一起送来），
        # 先看库里有没有现成向量；没有/对不上才真去编码。
        vec = _indexed_vector(path) if path else None
        reused = vec is not None
        if vec is None:
            with SEARCH_LOCK:
                vec = enc.encode_images([im])[0]
        query_info = {
            "width": im.width,
            "height": im.height,
            "bytes": len(raw),
            "reused": reused,          # True = 没编码，直接用库里的向量
        }
    else:
        raise HTTPException(400, "请提供图片或文字查询（image 文件 或 text 文字）")

    s = CFG["search"]
    res = SEARCHER.search(
        vec,
        top_k=int(s["top_k"]),
        max_per_file=int(s["max_per_file"]),
        min_score=float(min_score if min_score is not None else s["min_score"]),
        limit=int(limit or s["limit"]),
        kind=kind or None,
        sources=only_srcs,
        exclude_paths=exclude_paths,
    )
    res["query"] = query_info
    res["collection"] = collection or None
    res["exclude"] = exclude or None
    res["source"] = source or None
    res["gpu"] = enc.gpu_mem()
    return res


@app.post("/api/durations")
def api_durations(payload: Dict[str, Any] = Body(...)):
    """按路径批量取**已存**的时长（files.dur），另外可以顺手把客户端已知的时长写回库里。

    给桌面端 sortFile 用：它要判断「两个视频时长相同 = 大概率同一个视频」，
    以前是自己在本地逐个 ffprobe（单次 ~0.8s，几十个文件就卡住）。现在：

      · 请求 `paths` → 直接拿库里存过的时长（毫秒级，一次 SQL）；
      · 客户端自己探到的时长用 `own_durs` 回传（{路径: 秒}），写进 files.dur ——
        这样**同一个文件一辈子只探一次**，下次谁问都是白拿；
      · 传 `probe=true` 时后端也能自己补探，但最多 max_probe 个（默认 0）：
        ffprobe 单次 ~0.8s，接口里批量探测会把请求拖死，所以默认不做。
    """
    raw = payload.get("paths")
    if isinstance(raw, str):
        raw = [raw]
    paths = [str(p).strip().strip('"') for p in (raw or []) if str(p or "").strip()]
    out: Dict[str, Any] = {"durs": db.durations_of(CON, paths), "probed": 0, "missing": []}

    # 客户端回传的已知时长 → 落库
    own = payload.get("own_durs") or {}
    saved = 0
    if isinstance(own, dict) and own:
        for p, d in list(own.items())[:2000]:
            try:
                dv = float(d)
            except (TypeError, ValueError):
                continue
            if dv <= 0:
                continue
            q = str(p).strip().strip('"')
            row = CON.execute(
                "SELECT id FROM files WHERE lower(path)=?", (q.lower(),)
            ).fetchone()
            if row is None:
                continue
            db.set_duration(CON, int(row["id"]), dv)
            out["durs"][q] = dv
            out["durs"][q.lower()] = dv
            saved += 1
        if saved:
            CON.commit()
    out["saved"] = saved

    do_probe = payload.get("probe") is True
    try:
        max_probe = max(0, min(200, int(payload.get("max_probe") or 0)))
    except (TypeError, ValueError):
        max_probe = 0
    have = {k.lower() for k in out["durs"]}
    todo = [p for p in paths if p.lower() not in have]
    out["missing"] = todo
    if not (do_probe and max_probe and todo):
        return out
    # 现场补探（上限很小；ffprobe 单次 ~0.8s，所以必须限量）
    from . import video as vidmod

    n = 0
    for p in todo[:max_probe]:
        q = Path(os.path.expandvars(p))
        if not q.is_file():
            continue
        try:
            info = vidmod.probe(q, 30.0)
            dur = float(info.get("duration") or 0.0)
        except Exception:
            continue
        if dur <= 0:
            continue
        row = CON.execute(
            "SELECT id FROM files WHERE lower(path)=?", (str(q).lower(),)
        ).fetchone()
        if row is not None:
            db.set_duration(CON, int(row["id"]), dur)
            n += 1
        out["durs"][p] = dur
        out["durs"][str(q)] = dur
    if n:
        CON.commit()
    out["probed"] = n
    out["missing"] = [p for p in todo if p not in out["durs"]]
    return out


@app.get("/api/thumb/{frame_id}")
def api_thumb(frame_id: int, size: Optional[int] = None):
    row = CON.execute(
        "SELECT f.ts, fi.path, fi.status, fi.id AS fid, fi.dur FROM frames f "
        "JOIN files fi ON fi.id=f.file_id WHERE f.id=?",
        (frame_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "帧不存在")
    p = Path(row["path"])
    if not p.exists():
        raise HTTPException(404, "源文件已不存在")
    try:
        data = thumbs.get_thumb(p, row["ts"], size)
    except Exception as e:
        raise HTTPException(500, f"出图失败：{e}")
    # 顺手把「还没存过时长」的视频补上：ffmpeg 已经在为这张图解码这个文件了，
    # 再跑一次 ffprobe（~0.8s）是重活，所以丢到后台线程，绝不拖慢出图。
    if row["dur"] is None and row["ts"] is not None:
        fid, vp = int(row["fid"]), p

        def _fill_dur(fid=fid, vp=vp):
            try:
                from . import video as vidmod

                dur = float(vidmod.probe(vp, 30.0).get("duration") or 0.0)
                if dur > 0:
                    with DB_LOCK:
                        db.set_duration(CON, fid, dur)
                        CON.commit()
            except Exception:
                pass

        threading.Thread(target=_fill_dur, daemon=True).start()
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "max-age=600"})


@app.get("/api/file/{file_id}")
def api_file(file_id: int, download: int = 0):
    row = CON.execute("SELECT path FROM files WHERE id=?", (file_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "文件不存在")
    p = Path(row["path"])
    if not p.exists():
        raise HTTPException(404, "源文件已不存在")
    return FileResponse(p, filename=p.name if download else None)


@app.post("/api/reveal/{file_id}")
def api_reveal(file_id: int):
    row = CON.execute("SELECT path FROM files WHERE id=?", (file_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "文件不存在")
    p = Path(row["path"])
    if not p.exists():
        raise HTTPException(404, "源文件已不存在")
    try:
        subprocess.Popen(["explorer", "/select,", str(p)])
    except Exception as e:
        raise HTTPException(500, f"打开资源管理器失败：{e}")
    return {"ok": True}


# ---------------- 单个文件查库（「这个视频是哪个」） ----------------

@app.post("/api/file_match")
def api_file_match(payload: Dict[str, Any] = Body(...)):
    """给**一个文件**（视频，或图片），找出库里跟它最像的其它文件。

    为什么能这么便宜：库里每个视频本来就是多帧（`config.video.max_frames`，
    默认 120 帧 / 0.5s 间隔铺满全片），视频的"所有帧向量"早就躺在索引里了。
    这里只要把查询视频也拆成同样多的帧，一次 `search_many` 扫全库拿帧级命中，
    再按**文件**聚合（`match.file_aggregate`）即可 —— 一次 memmap 扫描的钱。

    和 `/api/search` 的区别（别再混）：
      · search 是「一帧」查全库，结果是**帧**，每个文件最多 max_per_file 条；
      · 本接口是「一个视频」查全库，结果是**文件**，带覆盖率（有多少查询帧
        在这个文件里找到了对应）。视频查询走 search 会得到上百行同一个文件。

    只读接口：查完不写库。查询文件没建索引时现场抽帧 + 编码（结果只留内存），
    所以同一个视频每次拖都要重算 —— 想要免费就先建索引。
    """
    raw = str(payload.get("path") or "").strip().strip('"')
    if not raw:
        raise HTTPException(400, "请提供 path（一个视频或图片文件）")
    f = Path(os.path.expandvars(raw))
    if not f.is_file():
        raise HTTPException(404, f"文件不存在：{f}")
    ext = f.suffix.lower()
    is_video = ext in cfgmod.VIDEO_EXT
    if not is_video and ext not in cfgmod.IMAGE_EXT:
        raise HTTPException(400, f"只支持视频/图片文件：{ext}")

    if not model_ready():
        raise HTTPException(
            503, f"模型未就绪，请先运行 python -m app.fetch_model（{cfgmod.model_dir(CFG)}）"
        )
    ensure_store()
    if SEARCHER is None or SEARCHER.count() == 0:
        raise HTTPException(409, "索引为空，请先在页面上点「建立索引」")

    do_encode = payload.get("encode_missing", True) is not False
    only_srcs, exclude_paths, _echo = _resolve_scope(
        (payload.get("collection") or None),
        (payload.get("source") or None),
        (payload.get("exclude") or None),
    )
    try:
        max_frames = int(payload.get("max_frames") or CFG["video"]["max_frames"])
        min_score = float(payload.get("min_score")
                          if payload.get("min_score") is not None else 0.80)
        topk = int(payload.get("topk") or 12)
        limit = int(payload.get("limit") or 30)
        evidence_per_file = int(payload.get("evidence_per_file") or 24)
    except (TypeError, ValueError):
        raise HTTPException(
            400, "max_frames/min_score/topk/limit/evidence_per_file 需要是数字"
        )
    max_frames = max(1, min(600, max_frames))
    evidence_per_file = max(1, min(500, evidence_per_file))

    t0 = time.perf_counter()

    # ---- 1) 查询帧向量：索引里有就直接拿（免费），没有才现场抽帧编码 ----
    qid = None
    dur = 0.0
    vecs: Optional[np.ndarray] = None
    slots: List[Optional[int]] = []
    times: List[Optional[float]] = []
    reused = encoded = 0

    row = CON.execute(
        "SELECT id, kind, dur FROM files WHERE lower(path)=? AND status='done'",
        (str(f).lower(),),
    ).fetchone()
    if row is not None:
        qid = int(row["id"])
        dur = float(row["dur"] or 0)
        srows = CON.execute(
            "SELECT id, ts FROM frames WHERE file_id=? ORDER BY id", (qid,)
        ).fetchall()
        if srows and STORE is not None:
            ids = np.asarray([int(r["id"]) for r in srows], dtype=np.int64)
            V = STORE.read(ids)
            keep = np.linalg.norm(V, axis=1) > 1e-6
            if bool(keep.any()):
                vecs = np.asarray(V[keep], dtype=np.float32)
                slots = [int(i) for i, k in zip(ids, keep) if k]
                times = [r["ts"] for r, k in zip(srows, keep) if k]
                reused = int(keep.sum())

    if vecs is None or len(vecs) == 0:
        if not do_encode:
            raise HTTPException(400, "这个文件还没建索引，且本次未开启现场编码")
        imgs: List[Any] = []
        if is_video:
            vcfg = dict(CFG)
            vopts = dict(CFG.get("video") or {})
            vopts["max_frames"] = max_frames
            vcfg["video"] = vopts
            got = video.extract(f, vcfg)
            fr = got.get("frames") or []
            imgs = [im for _ts, im, _h in fr]
            times = [float(ts) for ts, _im, _h in fr]
            dur = float((got.get("info") or {}).get("duration") or dur or 0)
            if not imgs:
                raise HTTPException(400, "这个视频抽帧失败（编码/容器不支持？）")
        else:
            imgs = [embed.load_image(f)]
            times = [0.0]
            if dur <= 0:
                dur = 0.0
        with SEARCH_LOCK:
            V = get_encoder().encode_images(imgs)
        vecs = np.asarray(V, dtype=np.float32)
        slots = [None] * len(imgs)
        encoded = int(len(imgs))

    nq = int(vecs.shape[0])
    Q = vecs / np.clip(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-12, None)

    # ---- 2) 一次扫全库（nq 个查询帧共用一次 memmap 读取）----
    t_scan = time.perf_counter()
    with SEARCH_LOCK:
        fids, fslots, scores = SEARCHER.search_many(
            Q, top_k=topk, sources=only_srcs, exclude_paths=exclude_paths
        )
    scan_ms = round((time.perf_counter() - t_scan) * 1000, 1)

    # ---- 3) 展开成帧级 hits（过阈值、去掉查询文件自己）----
    skip_id = {qid} if qid is not None else set()
    hits: List[Tuple[int, int, int, float]] = []
    for qi in range(nq):
        for j in range(int(fids.shape[1])):
            fid = int(fids[qi, j])
            if fid < 0 or fid in skip_id:
                continue
            sc = float(scores[qi, j])
            if sc < min_score:
                continue
            hits.append((qi, fid, int(fslots[qi, j]), sc))

    # ---- 4) 按文件聚合（覆盖率优先）----
    cands = match.file_aggregate(
        CON, hits, nq=nq, qpath=str(f),
        qkind="video" if is_video else "image", qdur=dur,
        qslots=slots, qtimes=times,
        limit=limit, evidence_per_file=evidence_per_file,
        exclude_file_ids=skip_id,
    )
    for c in cands:
        c["evidence"].sort(key=lambda e: -e["score"])

    # 查询视频自己的封面帧（界面「来源」卡要显示一张图，让用户确认拖的是哪个）。
    # 只有入过库才有帧 id；现场编码的帧不写库，给 None，界面显示占位。
    qcover = next((int(x) for x in slots if x is not None), None)

    return {
        "path": str(f), "name": f.name,
        "kind": "video" if is_video else "image",
        "dur": dur or None,
        "cover_frame_id": qcover,
        "frames": nq,
        "reused": reused,          # 复用了库里多少帧向量
        "encoded": encoded,        # 现场编码了多少帧（0 = 全程没编码）
        "in_index": qid is not None and reused > 0,
        "min_score": min_score,
        "max_frames": max_frames,
        "candidates": cands,
        "total_candidates": len(cands),
        "scan_ms": scan_ms,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


# ---------------- 按文件夹相似排序（桌面端 sortFile 用） ----------------

@app.post("/api/folder_order")
def api_folder_order(payload: Dict[str, Any] = Body(...)):
    """给一个文件夹，返回里面媒体文件的「相似排序」清单。

    只读接口：不建索引、不改索引、不动磁盘上的任何文件。已经在索引里的文件直接
    复用库里的向量（几乎免费），没索引的现场编码一次（结果只留在内存里）。
    """
    raw = str(payload.get("dir") or "").strip().strip('"')
    if not raw:
        raise HTTPException(400, "请提供 dir（文件夹路径）")
    folder = Path(os.path.expandvars(raw))
    if not folder.is_dir():
        raise HTTPException(404, f"文件夹不存在：{folder}")

    recursive = bool(payload.get("recursive"))
    # 默认「相似度优先」（mode 缺省 = sim）；要旧的文件名同族分组行为得显式传 name+sim
    mode = "name+sim" if str(payload.get("mode") or "").lower() == "name+sim" else "sim"
    with_video = payload.get("video", True) is not False
    do_encode = payload.get("encode_missing", True) is not False
    try:
        max_files = int(payload.get("max_files") or order.MAX_FILES)
    except (TypeError, ValueError):
        max_files = order.MAX_FILES

    t0 = time.perf_counter()
    images, videos, others = order.collect_files(folder, recursive, with_video)
    files = images + videos
    base: Dict[str, Any] = {
        "dir": str(folder),
        "mode": mode,
        "recursive": recursive,
        "total": len(files),
        "images": len(images),
        "videos": len(videos),
        "non_media": others,
        "items": [],
        "groups": [],
    }
    if not files:
        base["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return base
    if len(files) > max_files:
        raise HTTPException(
            413, f"文件夹里有 {len(files)} 个媒体文件，超过单次上限 {max_files}"
        )

    # 1) 复用索引里已有的向量
    vecs: Dict[str, np.ndarray] = {}
    ensure_store()
    hits = order.indexed_frames(CON, files)
    if STORE is not None and hits:
        keys = list(hits.keys())
        slots = np.fromiter((hits[k] for k in keys), dtype=np.int64, count=len(keys))
        for k, v in zip(keys, STORE.read(slots)):
            v = np.asarray(v, dtype=np.float32)
            if float(np.linalg.norm(v)) > 1e-6:
                vecs[k] = v
    reused = len(vecs)

    # 2) 没索引的现场编码（不写库、不给 frames 加行）
    missing = [p for p in files if order.norm(p) not in vecs]
    skipped = []
    encoded = 0
    if missing and do_encode:
        if not model_ready():
            raise HTTPException(
                503, f"模型未就绪，无法现场编码：请先运行 python -m app.fetch_model（{cfgmod.model_dir(CFG)}）"
            )
        got, skipped = order.encode_missing(missing, get_encoder(), SEARCH_LOCK, CFG)
        vecs.update(got)
        encoded = len(got)
    elif missing:
        skipped = [(p, "未建索引，且本次未开启现场编码") for p in missing]

    # 3) 排序
    items, groups, degraded = order.sort_paths(files, vecs, mode)
    for it in items:
        it["path"] = str(it["path"])
    base.update(
        {
            "items": items,
            "groups": groups,
            "reused": reused,
            "encoded": encoded,
            "unvectorized": len(missing) - encoded,
            "skipped": [{"path": str(p), "reason": r} for p, r in skipped],
            "degraded": degraded,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    )
    return base


# ---------------- 查找相似资源文件夹（桌面端 sortFile 用） ----------------

@app.post("/api/folder_match")
def api_folder_match(payload: Dict[str, Any] = Body(...)):
    """给一个文件夹，找出库里「和它多处相似」的其它文件夹。

    只读接口：不改索引、不动磁盘上的任何文件。
    已经在索引里的文件直接复用库里的向量，没索引的现场编码一次（不写库）。
    """
    raw = str(payload.get("dir") or "").strip().strip('"')
    if not raw:
        raise HTTPException(400, "请提供 dir（文件夹路径）")
    folder = Path(os.path.expandvars(raw))
    if not folder.is_dir():
        raise HTTPException(404, f"文件夹不存在：{folder}")
    if not model_ready():
        raise HTTPException(
            503, f"模型未就绪，请先运行 python -m app.fetch_model（{cfgmod.model_dir(CFG)}）"
        )
    ensure_store()
    if SEARCHER is None or SEARCHER.count() == 0:
        raise HTTPException(409, "索引为空，请先在页面上点「建立索引」")

    recursive = bool(payload.get("recursive"))
    with_video = payload.get("video", True) is not False
    kind = str(payload.get("kind") or "").strip().lower()   # "" / image / video
    if kind == "image":
        with_video = False
    do_encode = payload.get("encode_missing", True) is not False
    # 查询范围：和 /api/search 同一套（查询集 / 目录 / 去除集）
    only_srcs, exclude_paths, echo = _resolve_scope(
        (payload.get("collection") or None),
        (payload.get("source") or None),
        (payload.get("exclude") or None),
    )
    try:
        min_score = float(payload.get("min_score") if payload.get("min_score") is not None else 0.82)
        topk = int(payload.get("topk") or 60)
        max_q = int(payload.get("max_q") or 12)
        min_files = int(payload.get("min_files") or 2)
        limit = int(payload.get("limit") or 50)
        evidence_per_dir = int(payload.get("evidence_per_dir") or 64)
    except (TypeError, ValueError):
        raise HTTPException(400, "min_score/topk/max_q/min_files/limit/evidence_per_dir 需要是数字")
    # 每侧最多给多少条明细（首屏够铺满就行；要看**全部**走 /api/folder_match_more 按需补全）
    evidence_per_dir = max(1, min(2000, evidence_per_dir))

    t0 = time.perf_counter()
    images, videos, others = order.collect_files(folder, recursive, with_video)
    if kind == "image":
        files = images
    elif kind == "video":
        files = videos
    else:
        files = images + videos
    if not files:
        return {
            "dir": str(folder), "files": 0, "queried": 0, "candidates": [],
            "total_candidates": 0, "images": 0, "videos": 0, "non_media": others,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    # 1) 代表向量：索引里有就复用
    vecs: Dict[str, np.ndarray] = {}
    hits = order.indexed_frames(CON, files)
    if STORE is not None and hits:
        keys = list(hits.keys())
        slots = np.fromiter((hits[k] for k in keys), dtype=np.int64, count=len(keys))
        for k, v in zip(keys, STORE.read(slots)):
            v = np.asarray(v, dtype=np.float32)
            if float(np.linalg.norm(v)) > 1e-6:
                vecs[k] = v
    reused = len(vecs)

    # 2) 没索引的现场编码（不写库）
    missing = [p for p in files if order.norm(p) not in vecs]
    skipped: List[Any] = []
    encoded = 0
    if missing and do_encode:
        got, skipped = order.encode_missing(missing, get_encoder(), SEARCH_LOCK, CFG)
        vecs.update(got)
        encoded = len(got)
    elif missing:
        skipped = [(p, "未建索引，且本次未开启现场编码") for p in missing]

    # 3) 比对 + 按文件夹聚合
    with SEARCH_LOCK:
        res = match.dir_match(
            SEARCHER, CON, folder, files, vecs,
            min_score=min_score, topk=topk, max_q=max_q,
            min_files=min_files, limit=limit, recursive=recursive,
            sources=only_srcs, exclude_paths=exclude_paths,
            evidence_per_dir=evidence_per_dir,
            qslots=hits,          # 查询文件 → 索引里的代表帧，界面用它出「查询侧」缩略图
        )
    res.update({
        "images": len(images), "videos": len(videos), "non_media": others,
        "reused": reused, "encoded": encoded,
        "unvectorized": len(missing) - encoded,
        "skipped": [{"path": str(p), "reason": r} for p, r in skipped],
        # 多帧开关：**全库模式暂不支持**（只对 folder_match_more 生效）。
        # 原因：全库是 ANN top-k 召回，多帧只能加查询行、聚合仍要取「每文件最高分」，
        # 分数会重新饱和（实测随机不相干视频对的全帧最大分中位数 0.8941），
        # 反而更多假阳性。要做对需要「召回后再对候选做时间对齐精排」，是另一条链路。
        "multi_frame": False,
        "multi_frame_note": (
            "全库模式暂不支持多帧（ANN 召回口径不同，多帧会重新饱和）；"
            "请用「文件夹:文件夹」或「文件夹自查」勾选多帧。"
        ) if payload.get("multi_frame") is True else "",
    })
    res.update(echo)          # collection / source / exclude 回显，界面显示当前范围
    return res


@app.post("/api/folder_match_more")
def api_folder_match_more(payload: Dict[str, Any] = Body(...)):
    """「加载更多」：把**两个文件夹之间所有相似的文件对**列出来（局部两两精确）。

    和 /api/folder_match 的区别：那个是「全库扫一次、每查询只留 top-k」且**每个文件只留一条**；
    这个是局部精确 —— 把「查询向量 × 目标目录向量」算一遍余弦矩阵，把**每一个** ≥ min_score
    的 (查询文件, 目标文件) 组合都列出来。

    界面用**降阈值**实现「加载更多」：查询 0.99 只出 1 对 → 点一次把 min_score 降 0.05 再调一次，
    多出来的对接着列，越往后相似度越低。

    界面默认走 `per_file_best=True`：每个文件只留**最像**的那一条（源→目标 = 每个查询文件
    在该目录里最像的那个；目标→源 = 该目录里每个文件在查询集里最像的那个），
    于是每行都是「比对最像」、行数 ≈ 文件数。传 `per_file_best=false` 才是老口径（列所有对）。

    返回的每一行都带两侧的**代表帧 id**（`query_frame_id` / `frame_id`），界面据此出预览图。

    只读接口：不改索引、不动磁盘；默认不现场编码（补全不该偷偷重编码），
    传 encode_missing=true 才会对没索引的文件补编码。

    ``multi_frame``（可选，默认 false）：**视频多帧比对**，备用方案。
      true 时每个文件不再只比 1 个代表向量，而是取索引里的多帧（默认最多 64 帧、
      跳过片头），分数改成「时间对齐后的逐帧余弦均值」（偏移 ±multi_shift 帧）。
      单帧模式下代表帧一旦落在片头/黑场，整条视频就被判成异源；多帧把这个风险摊平，
      代价是耗时约 2 倍（实测 277 个文件的自查：3.0s → 6.2s）。
      ⚠️ 多帧分数与单帧**不是一个尺度**（同一对：单帧 0.92 ≈ 多帧 0.84），
      阈值要相应下调，建议 0.80~0.86。
    """
    raw = str(payload.get("dir") or "").strip().strip('"')          # 查询文件夹（源）
    tgt = str(payload.get("target_dir") or "").strip().strip('"')   # 要比对的另一个文件夹
    if not raw or not tgt:
        raise HTTPException(400, "请提供 dir（查询文件夹）与 target_dir（另一个文件夹）")
    folder = Path(os.path.expandvars(raw))
    target = Path(os.path.expandvars(tgt))
    if not folder.is_dir():
        raise HTTPException(404, f"查询文件夹不存在：{folder}")
    if not target.is_dir():
        raise HTTPException(404, f"目标文件夹不存在：{target}")
    if not model_ready():
        raise HTTPException(
            503, f"模型未就绪，请先运行 python -m app.fetch_model（{cfgmod.model_dir(CFG)}）"
        )
    ensure_store()
    if SEARCHER is None or SEARCHER.count() == 0:
        raise HTTPException(409, "索引为空，请先在页面上点「建立索引」")

    recursive = bool(payload.get("recursive"))
    with_video = payload.get("video", True) is not False
    kind = str(payload.get("kind") or "").strip().lower()
    if kind == "image":
        with_video = False
    elif kind == "video":
        with_video = True
    do_encode = payload.get("encode_missing", False) is True   # 默认**不**编码
    per_file_best = payload.get("per_file_best") is True       # 默认列"所有文件对"    # 撞上 max_pairs 时留哪一批：默认 auto（没撞就按分数降序；撞了就留**最低分**那档）
    # —— 这是「加载更多」点下去有没有反应的关键，见 match.dir_pairs 的 prefer 说明。
    prefer = str(payload.get("prefer") or "auto").strip().lower()
    if prefer not in ("auto", "high", "low"):
        prefer = "auto"
    side = str(payload.get("side") or "both").strip().lower()
    if side not in ("fwd", "rev", "both"):
        side = "both"
    # 「第一次加载更多」= 只列**时长相同**的对（比 CLIP 相似度更硬的判据，且零成本）。
    # 见 match.dir_pairs 的 dur_only / dur_tol 说明。
    dur_only = payload.get("dur_only") is True
    # 「文件夹自查」= dir 与 target_dir 是同一个夹，要屏蔽「文件跟自己」那一格
    exclude_self = payload.get("exclude_self") is True
    # 「视频多帧比对」（可选备用方案，默认关）：每个文件用索引里的多帧向量，
    # 分数改成「时间对齐后的逐帧余弦均值」。单帧模式一个字都不动。
    multi_frame = payload.get("multi_frame") is True
    try:
        multi_cap = int(payload.get("multi_frames") or 64)
        multi_shift = int(
            payload.get("multi_shift") if payload.get("multi_shift") is not None else 3
        )
    except (TypeError, ValueError):
        raise HTTPException(400, "multi_frames/multi_shift 需要是数字")
    multi_cap = max(0, min(600, multi_cap))
    multi_shift = max(0, min(30, multi_shift))
    try:
        min_score = float(payload.get("min_score") if payload.get("min_score") is not None else 0.82)
        max_q = int(payload.get("max_q") or 12)
        max_pairs = int(payload.get("max_pairs") or 4000)
        dur_tol = float(payload.get("dur_tol") if payload.get("dur_tol") is not None else 1.0)
        # 「最多列出 N 个」：这个接口里 N 是**对数**（候选文件夹只有 1 个，没意义）。
        # 之前界面根本没传，于是这个框在双夹/自查下改了没反应。
        limit = int(payload.get("limit") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "min_score/max_q/max_pairs/dur_tol/limit 需要是数字")
    limit = max(0, min(200000, limit))
    max_pairs = max(1, min(200000, max_pairs))
    if not (dur_tol >= 0):
        dur_tol = 1.0
    # dur_only 那一趟**天然只出几十行**（时长相等的对本来就不多），安全阀顺手收紧，
    # 防止「时长全都探不出来 → 无限放宽」时把整个笛卡尔积倒给界面。
    if dur_only:
        max_pairs = min(max_pairs, 800)

    # ---- 查询侧：和 folder_match 同一套挑法（挑 max_q 个代表向量） ----
    images, videos, _others = order.collect_files(folder, recursive, with_video)
    files = images if kind == "image" else (videos if kind == "video" else images + videos)
    if not files:
        return {"dir": str(folder), "target_dir": str(target), "queried": 0,
                "target_files": 0, "evidence": [], "evidence_rev": [],
                "total": 0, "total_rev": 0, "has_more": False, "has_more_rev": False,
                "elapsed_ms": 0.0}

    qvecs = _load_vecs(files)                   # 索引里有就复用
    qmiss = [p for p in files if order.norm(p) not in qvecs]
    if qmiss and do_encode:
        got, _sk = order.encode_missing(qmiss, get_encoder(), SEARCH_LOCK, CFG)
        qvecs.update(got)
    queries = match.pick_queries(files, qvecs, max_q)
    # 查询侧每文件的代表帧：界面用它出「查询侧」缩略图（和 /api/folder_match 一样）。
    # ⚠️ 必须给：不给的话 dir_pairs 产出的每行 query_frame_id 都是 None，
    #    界面按索引取图取不到、退回读本地文件也画不出来 —— 表现就是「满屏白图」。
    q_frames = order.indexed_frames(CON, [p for p, _v in queries])

    # ---- 目标侧：这个目录里的媒体文件 + 它们的向量（默认只取索引里已有的） ----
    t_images, t_videos, _o2 = order.collect_files(target, recursive, with_video)
    tfiles = (t_images if kind == "image"
              else (t_videos if kind == "video" else t_images + t_videos))
    tvecs = _load_vecs(tfiles)
    tmiss = [p for p in tfiles if order.norm(p) not in tvecs]
    if tmiss and do_encode:
        got, _sk = order.encode_missing(tmiss, get_encoder(), SEARCH_LOCK, CFG)
        tvecs.update(got)

    # kind / file_id 一次性查好（dir_pairs 只做矩阵乘，不做逐行 SQL）
    # ⚠️ 两个坑，都得绕开：
    #   1) `tvecs` 的键来自 `order.indexed_frames`，是**小写**的（`d:\media\...`），
    #      而 files 表里存的是**原始大小写**（`D:\Media\...`）；
    #   2) 拼 SQL 时 `... WHERE path IN (?,?) COLLATE NOCASE` 是**无效**的 ——
    #      COLLATE 加在括号后面不作用于 IN 的元素比较（实测仍区分大小写）。
    #      正确做法是把左值写成 `path COLLATE NOCASE`，且**逐值**比较。
    # 用 `lower(path) = ?` 最直白可靠（对大小写拉丁字母都成立），走全表也只在
    # 一次接口调用里发生一次、且 path 上有索引够用；这里按 400 个一批做。
    trows: Dict[str, Dict[str, Any]] = {}
    trows_by_id: Dict[int, str] = {}          # files.id → 归一化路径（下面查代表帧用）
    paths = [str(p) for p in tvecs.keys()]
    for i in range(0, len(paths), 400):
        chunk = paths[i: i + 400]
        if not chunk:
            continue
        ph = ",".join("?" * len(chunk))
        for r in CON.execute(
            f"SELECT id, path, kind, dur FROM files WHERE lower(path) IN ({ph})",
            [c.lower() for c in chunk],
        ):
            npath = order.norm(r["path"])
            trows[npath] = {"id": int(r["id"]), "kind": r["kind"], "path": r["path"],
                            "dur": r["dur"]}
            trows_by_id[int(r["id"])] = npath

    # 目标侧每个文件的**代表帧**（= 该文件 id 最小的那一帧，和 `order.indexed_frames` 同口径）。
    # 界面拿它去 /api/thumb/{id} 出「命中侧」缩略图；不给的话这一侧就是空白。
    # ⚠️ 必须先按 `trows` 拿到 files.id：`tvecs` 的键是小写路径、files 表里是原始大小写，
    #    直接拿路径去 JOIN 会全部落空（见上面两条注释）。
    t_frames: Dict[str, int] = {}
    ids = [int(r["id"]) for r in trows.values()]
    if ids:
        ph = ",".join("?" * len(ids))
        for row in CON.execute(
            f"SELECT file_id, {order.repr_frame_sql('t.file_id')} AS fid FROM "
            f"(SELECT DISTINCT file_id FROM frames WHERE file_id IN ({ph})) t",
            ids,
        ):
            npath = trows_by_id.get(int(row["file_id"]))
            if npath:
                t_frames[npath] = int(row["fid"])

    # ---- 多帧（可选）：两侧都取索引里的多帧向量，打分改成时间对齐均值 ----
    # 只读索引；没索引的文件不参与（和单帧口径一致 —— 这个接口默认不现场编码）。
    mq: Dict[str, np.ndarray] = {}
    mq_slots: Dict[str, List[int]] = {}
    mt: Dict[str, np.ndarray] = {}
    mt_slots: Dict[str, List[int]] = {}
    if multi_frame:
        mq, mq_slots = _multi_vecs([p for p, _v in queries], cap=multi_cap)
        mt, mt_slots = _multi_vecs(list(tvecs.keys()), cap=multi_cap)

    t0 = time.perf_counter()
    # 两侧时长（files.dur，视频才有）：后端存过就直接给界面，别让前端为「时长相同」
    # 这个判断去逐个文件跑 ffprobe（单次 ~0.8s，几十个就卡住了）。
    q_durs = db.durations_of(CON, [str(p) for p, _v in queries])
    # ⚠️ 两套键都给：trows 的键是归一化（小写）路径，而明细行里回的是 files 表的原始大小写，
    #    dir_pairs 收到的时长表必须两种写法都能查中（否则「时长相同」全落空）。
    t_durs = {}
    for _np, _r in trows.items():
        _d = _r.get("dur")
        try:
            _d = float(_d) if _d is not None else 0.0
        except (TypeError, ValueError):
            _d = 0.0
        if _d > 0:
            t_durs[_np] = _d
            if _r.get("path"):
                t_durs[str(_r["path"])] = _d
    res = match.dir_pairs(
        CON, target, queries, tvecs, file_rows=trows,
        q_frames=q_frames, t_frames=t_frames,
        q_durs=q_durs, t_durs=t_durs,
        min_score=min_score, max_pairs=max_pairs,
        per_file_best=per_file_best, side=side, prefer=prefer,
        dur_only=dur_only, dur_tol=dur_tol, exclude_self=exclude_self,
        multi_q=mq or None, multi_t=mt or None,
        multi_q_slots=mq_slots or None, multi_t_slots=mt_slots or None,
        multi_shift=multi_shift,
    )
    # limit：只截「这一页给多少行」，`total` 保持真实值（界面靠它显示"还有多少没显示"）。
    # 截断放在 dir_pairs 之后：它内部已经按分数排好序，取前 N 条就是对的那一批。
    if limit:
        full = len(res.get("evidence") or [])
        res["evidence"] = (res.get("evidence") or [])[:limit]
        res["evidence_rev"] = (res.get("evidence_rev") or [])[:limit]
        res["limited"] = full > limit or full == limit and full > 0
        res["returned"] = len(res["evidence"])
    else:
        res["limited"] = False
        res["returned"] = len(res.get("evidence") or [])

    res.update({
        "dir": str(folder), "target_dir": str(target),
        "queried": len(queries), "target_files": len(tfiles),
        # 目标目录里有多少个文件是有向量可比对的（没索引且没开编码的就补不了）
        "target_compared": len(tvecs), "target_missing": len(tmiss) - len(tvecs),
        "reused": len(qvecs), "encoded": len(qmiss) if do_encode else 0,
        # 多帧开关的回显（界面据此提示「这一页用的是多帧口径」）
        "multi_frame": bool(mq and mt),
        "multi_frames": int(multi_cap),
        "multi_shift": int(multi_shift),
        "multi_files": len(mt),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    })
    return res


# ---------------- 功能五：相似资源发现（全库跨文件夹投票） ----------------

DUPE_LOCK = threading.Lock()
DUPE_TASKS: Dict[str, Dict[str, Any]] = {}     # token → 任务状态
DUPE_KEEP = 8                                  # 内存里最多留几个历史任务


def _dupe_sig(raw: Dict[str, Any]) -> str:
    """任务 / 结果标识：由**全部**参数算出（同一组参数重复点 → 复用同一任务）。

    含 ``use_gpu``：否则「先不勾 GPU 跑一遍、再勾上 GPU」会命中上一份结果，
    状态栏显示的仍是 CPU，看起来像「勾了没用」。
    """
    keys = ("collection", "source", "exclude", "path", "kind", "min_score",
            "min_vote", "low_dim", "root_child_max", "root_files_max",
            "broadcast_max", "max_dir_pairs", "refresh", "use_gpu")
    sig = {k: raw.get(k) for k in keys}
    return hashlib.sha1(
        json.dumps(sig, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]


def _dupe_gc() -> None:
    """只留最近 DUPE_KEEP 个**已结束**的任务，防内存无限增长。"""
    with DUPE_LOCK:
        if len(DUPE_TASKS) <= DUPE_KEEP:
            return
        done = sorted(
            ((k, t) for k, t in DUPE_TASKS.items() if t.get("state") != "running"),
            key=lambda x: x[1].get("finished") or 0.0,
        )
        for k, _ in done[: max(0, len(DUPE_TASKS) - DUPE_KEEP)]:
            DUPE_TASKS.pop(k, None)


def _dupe_view(t: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "state": t.get("state") or "running",
        "pct": round(float(t.get("pct") or 0.0), 1),
        "stage": t.get("stage") or "",
        "msg": t.get("msg") or "",
        "error": t.get("error"),
        "gpu_note": t.get("gpu_note") or "",
    }


@app.post("/api/find_dupes")
def api_find_dupes(payload: Optional[Dict[str, Any]] = Body(default=None)):
    """功能五·相似资源发现：在查询范围内找出「可能同源」的文件夹对。

    流程（用户定的口径）：
      ① 找范围内**跨文件夹**且相似度 >= ``min_score``（默认 0.99）的文件对
      ② 按文件夹对聚合投票 —— ``vote = min(左夹命中数, 右夹命中数)``
      ③ 按票数排序（高票 = 大概率同源）

    结构剔除：同文件夹 / **直接父子目录** / **大型根目录**（直接子目录数 或 夹内文件数）
    / **广播型文件**（跨 >= broadcast_max 个夹命中 → 判为通用素材，票全部作废）。
    ⚠️ 隔层的祖先关系**保留**（那种往往是真同源的两份拷贝）。

    请求（都是可选的）::

        {collection, source, exclude, path,        # 查询范围（前三个复用 _resolve_scope）
         kind: ""|"image"|"video",                 # 只比图片 / 只比视频
         min_score: 0.99,                          # 相似度下限
         min_vote: 1,                              # 票数下限（1 = 全给，界面自己分档）
         low_dim: 128,                             # 粗筛降维（越小越快、召回实测 100%）
         root_child_max: 20,                       # 大型根目录判据一：直接子目录数 >= 它（0 = 关）
         root_files_max: 3000,                     # 大型根目录判据二：夹内文件数 >= 它（0 = 关）
         broadcast_max: 8,                         # 通用素材剪枝：跨 >= 它个夹命中 → 票作废（0 = 关）
         max_dir_pairs: 2000,                      # 返回的文件夹对上限
         use_gpu: false,                           # true = 粗筛走 CUDA（无 GPU / 失败会自动回退）
         refresh: false}                           # true = 忽略缓存重算

    **异步**：立刻返回 ``{token, state, pct, stage, msg}``，随后轮询
    ``GET /api/find_dupes/poll?token=xxx`` 取进度与结果（``state=done`` 时带 ``result``）。

    只读接口：不改索引、不动磁盘。全库首次约 90s（开 GPU 约 20s），
    **结果会缓存**（二次 0.1s）；同一组参数重复请求会复用同一个正在跑的任务，
    不会并行压机器。GPU 与 CPU 的候选对**逐对完全一致**，只是快慢不同。
    """
    raw: Dict[str, Any] = dict(payload or {})

    def _f(key: str, dflt: float) -> float:
        v = raw.get(key)
        return float(dflt) if v is None or v == "" else float(v)

    def _i(key: str, dflt: int) -> int:
        v = raw.get(key)
        return int(dflt) if v is None or v == "" else int(v)

    collection = str(raw.get("collection") or "").strip() or None
    source = str(raw.get("source") or "").strip() or None
    exclude = str(raw.get("exclude") or "").strip() or None
    path_prefix = str(raw.get("path") or "").strip().strip('"') or None
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in ("image", "video"):
        kind = ""
    try:
        min_score = _f("min_score", dupe.DEF_MIN_SCORE)
        min_vote = _i("min_vote", dupe.DEF_MIN_VOTE)
        low_dim = _i("low_dim", dupe.DEF_LOW_DIM)
        root_child_max = _i("root_child_max", dupe.DEF_ROOT_CHILD)
        root_files_max = _i("root_files_max", dupe.DEF_ROOT_FILES)
        broadcast_max = _i("broadcast_max", dupe.DEF_BCAST)
        max_dir_pairs = _i("max_dir_pairs", dupe.DEF_MAX_DIRPAIRS)
    except (TypeError, ValueError):
        raise HTTPException(400, "min_score/min_vote/low_dim/root_child_max/"
                                 "root_files_max/broadcast_max/max_dir_pairs 需要是数字")
    if not (0.0 < min_score <= 1.0):
        raise HTTPException(400, "min_score 需要在 (0, 1] 之间")
    min_vote = max(1, min_vote)
    low_dim = max(32, min(512, low_dim))
    root_child_max = max(0, root_child_max)
    root_files_max = max(0, root_files_max)
    broadcast_max = max(0, broadcast_max)
    max_dir_pairs = max(1, min(20000, max_dir_pairs))
    refresh = raw.get("refresh") is True
    use_cache = not refresh
    use_gpu = raw.get("use_gpu") is True

    # 查询范围（查询集 / 目录 / 去除集）—— 和 /api/search 共用一套口径
    sources, exclude_paths, echo = _resolve_scope(collection, source, exclude)
    if path_prefix:
        echo["path"] = path_prefix

    if not model_ready():
        raise HTTPException(503, f"模型未就绪，请先运行 python -m app.fetch_model（{cfgmod.model_dir(CFG)}）")
    ensure_store()
    if STORE is None:
        raise HTTPException(409, "向量库不可用，请先建立索引")
    if SEARCHER is not None and SEARCHER.count() == 0:
        raise HTTPException(409, "索引为空，请先在页面上点「建立索引」")

    token = _dupe_sig(raw)
    try:
        gen_now = dupe.index_gen(CON)
    except Exception:                       # noqa: BLE001 —— 拿不到就当 0，不影响计算
        gen_now = 0
    with DUPE_LOCK:
        t = DUPE_TASKS.get(token)
        if t is not None and t.get("state") == "running":
            return {"token": token, "scope": echo, **_dupe_view(t)}
        if t is not None and t.get("state") == "done" and t.get("result"):
            # 同一组参数刚算过 → 直接给内存里那份（不算缓存命中，标注一下免得混淆）。
            # ⚠️ 索引变了（代数不同）绝不能复用 —— 否则重新索引/拖入新文件夹后，
            #    结果会一直停在旧的那份，看起来就像「清缓存无效」。
            if int(t.get("gen") or 0) == int(gen_now):
                return {"token": token, "scope": echo, **_dupe_view(t), "task_hit": True,
                        "result": t.get("result"), "elapsed_ms": 0.0}
            log.info("相似资源内存结果已过期（索引代数 %s → %s），重算", t.get("gen"), gen_now)
            DUPE_TASKS.pop(token, None)
        busy = [k for k, v in DUPE_TASKS.items() if v.get("state") == "running"]
    if busy:
        raise HTTPException(409, "已有相似资源发现任务在计算中，请等它完成或等待结果")

    # 索引任务在跑时不用 GPU：CLIP 编码本身就占着显存，硬抢容易 OOM，
    # 而且两者都是 GPU 密集，抢起来两边都慢。（结果与 CPU 完全一致，只是慢些）
    gpu_note = ""
    if use_gpu and JOB.get("state") == "running":
        use_gpu = False
        gpu_note = "索引任务进行中，本次自动改用 CPU（避免抢占显存）"
        log.info(gpu_note)

    kwargs = dict(
        sources=sources, exclude_paths=exclude_paths, path_prefix=path_prefix,
        kind=kind, min_score=min_score, min_vote=min_vote, low_dim=low_dim,
        root_child_max=root_child_max, root_files_max=root_files_max,
        broadcast_max=broadcast_max, max_dir_pairs=max_dir_pairs,
        use_cache=use_cache, refresh=refresh, use_gpu=use_gpu,
    )
    task: Dict[str, Any] = {
        "state": "running", "pct": 0.0, "stage": "start", "msg": "准备计算…",
        "result": None, "error": None, "scope": echo,
        "started": time.time(), "finished": 0.0, "gpu_note": gpu_note,
        "gen": int(gen_now),                 # 算这份结果时的索引代数（变了就不许复用）
    }
    with DUPE_LOCK:
        DUPE_TASKS[token] = task

    def _cb(pct: float, stage: str, msg: str) -> None:
        with DUPE_LOCK:
            task["pct"], task["stage"], task["msg"] = pct, stage, msg

    def _work() -> None:
        try:
            res = dupe.compute(CON, STORE, on_progress=_cb, **kwargs)  # type: ignore[arg-type]
            with DUPE_LOCK:
                task["result"] = res
                task["state"] = "done"
                task["pct"] = 100.0
                task["finished"] = time.time()
        except Exception as e:      # noqa: BLE001
            log.exception("相似资源发现计算失败")
            with DUPE_LOCK:
                task["state"] = "error"
                task["error"] = "%s: %s" % (type(e).__name__, e)
                task["finished"] = time.time()

    threading.Thread(target=_work, name="dupe-%s" % token, daemon=True).start()
    _dupe_gc()
    return {"token": token, "scope": echo, **_dupe_view(task)}


@app.get("/api/find_dupes/poll")
def api_find_dupes_poll(token: str = ""):
    """轮询功能五任务：``state`` 为 ``running`` / ``done`` / ``error``。

    ``done`` 时带 ``result``（结构见 ``app/dupe.py::compute``）。
    """
    tk = str(token or "").strip()
    if not tk:
        raise HTTPException(400, "缺少 token")
    with DUPE_LOCK:
        t = DUPE_TASKS.get(tk)
        if t is None:
            raise HTTPException(404, "任务不存在或已过期，请重新发起")
        out = dict(_dupe_view(t))
        if t.get("state") == "done":
            out["result"] = t.get("result")
        out["scope"] = t.get("scope") or {}
        out["elapsed_ms"] = round(
            ((t.get("finished") or time.time()) - (t.get("started") or time.time())) * 1000, 1
        )
    return out


@app.post("/api/find_dupes/clear")
def api_find_dupes_clear(payload: Optional[Dict[str, Any]] = Body(default=None)):
    """清空功能五的缓存：**磁盘候选缓存 + 内存里已算完的任务结果**。

    返回 ``{cleared: 删了几个文件, tasks: 清了几份内存结果, dir: 缓存目录}``。

    ⚠️ 只删磁盘是不够的：同一组参数再点「开始查找」时，``/api/find_dupes``
    会先命中内存里那份 ``state=done`` 的任务并原样返回（``task_hit``，0.0s），
    用户会以为「清了缓存还是秒回旧结果」。所以这里把内存任务一起清掉；
    正在跑的（``running``）保留，否则前端轮询的 token 会失效。
    """
    p = dict(payload or {})
    all_flag = p.get("all") is not False                    # 默认全清
    key = str(p.get("key") or "")
    n = dupe.clear_cache() if all_flag else dupe.clear_cache(prefix=key)

    if all_flag:
        gone = [k for k, t in DUPE_TASKS.items() if t.get("state") != "running"]
    else:
        gone = [k for k in (key,)
                if k and k in DUPE_TASKS and DUPE_TASKS[k].get("state") != "running"]
    with DUPE_LOCK:
        for k in gone:
            DUPE_TASKS.pop(k, None)
    return {"cleared": n, "tasks": len(gone), "dir": str(dupe.cache_dir())}


def _load_vecs(files: Sequence[Path]) -> Dict[str, np.ndarray]:
    """从索引里读这些文件已有的代表向量（不编码、不写库）。"""
    out: Dict[str, np.ndarray] = {}
    frames = order.indexed_frames(CON, files)
    if STORE is None or not frames:
        return out
    keys = list(frames.keys())
    slots = np.fromiter((frames[k] for k in keys), dtype=np.int64, count=len(keys))
    for k, v in zip(keys, STORE.read(slots)):
        v = np.asarray(v, dtype=np.float32)
        if float(np.linalg.norm(v)) > 1e-6:
            out[k] = v
    return out


def _multi_vecs(
    files: Sequence[Path], cap: int = 64, skip_head: bool = True
) -> Tuple[Dict[str, np.ndarray], Dict[str, List[int]]]:
    """读这些文件在索引里的**全部帧**向量（归一化），只读，不编码、不写库。

    返回 (mat, slots)：
      mat   {归一化路径: (帧数, 维) float32，已按行归一化}
      slots {归一化路径: [帧 id, ...]} 和 mat 的行一一对应（界面出预览图用）

    这是「视频多帧比对」的数据源（可选开关，见 /api/folder_match_more 的
    ``multi_frame``）。单帧口径下每个文件只读 1 个代表向量，一旦那帧落在片头
    （黑场/台标），整条视频就被判成异源 —— 多帧把这个风险摊平。

    cap：每个文件最多取多少帧（0 = 不限制）。默认 64 —— 库里的采样上限是
    120 点（关键帧去重后约 110 帧），64 已经足够覆盖，且把「文件对 × 帧对」
    的成本压到 1/3。这是多帧在双夹/自查上仍然秒级的关键。
    skip_head：跳过第 1 帧（片头），和 ``order.repr_frame_sql`` 同一个口径。
      实测这对「只差水印」的视频，跳过片头后对齐均值更高、假阳性更低。
    """
    mat: Dict[str, np.ndarray] = {}
    slots: Dict[str, List[int]] = {}
    if STORE is None or not files:
        return mat, slots
    # 路径 → files.id（大小写两种写法都要兼容：库里存的是原始大小写）
    pairs: List[Tuple[str, int]] = []
    for i in range(0, len(files), 400):
        chunk = [str(p) for p in files[i: i + 400]]
        ph = ",".join("?" * len(chunk))
        for r in CON.execute(
            f"SELECT id, path FROM files WHERE lower(path) IN ({ph})",
            [c.lower() for c in chunk],
        ):
            pairs.append((order.norm(r["path"]), int(r["id"])))
    if not pairs:
        return mat, slots
    # 一次把所有文件的帧 id 查出来（别每个文件一次 SQL：几十上百个文件时那就是
    # 上百次往返，实测比批量慢一个数量级）。
    fid_of_path = {fid: npath for npath, fid in pairs}
    ids_by_file: Dict[int, List[int]] = {}
    fids = [fid for _n, fid in pairs]
    for i in range(0, len(fids), 400):
        chunk = fids[i: i + 400]
        ph = ",".join("?" * len(chunk))
        for r in CON.execute(
            f"SELECT file_id, id FROM frames WHERE file_id IN ({ph}) "
            "ORDER BY file_id, id",
            chunk,
        ):
            ids_by_file.setdefault(int(r["file_id"]), []).append(int(r["id"]))
    # 先按文件裁到 cap（跳过片头），再**合并成一次 STORE.read**：memmap 读取有
    # 固定开销，逐文件读 12 次 ≈ 300ms，合并成一次是 30ms 量级。
    plan: List[Tuple[str, List[int]]] = []
    flat: List[int] = []
    for fid, ids in ids_by_file.items():
        npath = fid_of_path.get(fid)
        if not npath or not ids:
            continue
        if skip_head and len(ids) > 2:
            ids = ids[1:]
        if cap and len(ids) > cap:
            pick = np.linspace(0, len(ids) - 1, int(cap)).astype(int)
            ids = [ids[i] for i in pick]
        plan.append((npath, ids))
        flat.extend(ids)
    if not flat:
        return mat, slots
    allV = np.asarray(STORE.read(np.asarray(flat, dtype=np.int64)), dtype=np.float32)
    allV = allV.reshape(len(flat), -1)
    at = 0
    for npath, ids in plan:
        V = allV[at: at + len(ids)]
        at += len(ids)
        n = np.linalg.norm(V, axis=1, keepdims=True)
        n[n < 1e-9] = 1.0
        mat[npath] = V / n
        slots[npath] = ids
    return mat, slots


# ---------------- 目录配置 ----------------

@app.get("/api/sources")
def api_sources():
    out = []
    for s in CFG.get("sources") or []:
        p = cfgmod.resolve(s.get("path", ""))
        out.append(
            {
                "name": str(s.get("name", "")),
                "path": str(s.get("path", "")),
                "abs": str(p),
                "enabled": bool(s.get("enabled", True)),
                "kind": str(s.get("kind", "auto")),
                "exists": p.is_dir(),
                "files": int(
                    CON.execute(
                        "SELECT COUNT(*) FROM files WHERE source=?", (str(s.get("name", "")),)
                    ).fetchone()[0]
                ),
            }
        )
    return {"sources": out}


@app.post("/api/sources")
def api_source_save(payload: Dict[str, Any] = Body(...)):
    path = str(payload.get("path") or "").strip().strip('"')
    if not path:
        raise HTTPException(400, "路径不能为空")
    name = str(payload.get("name") or "").strip() or Path(path).name or "source"
    srcs: List[Dict[str, Any]] = [
        dict(s) for s in (CFG.get("sources") or []) if str(s.get("name")) != name
    ]
    srcs.append(
        {
            "name": name,
            "path": path.replace("\\", "/"),
            "enabled": bool(payload.get("enabled", True)),
            "kind": str(payload.get("kind") or "auto"),
        }
    )
    CFG["sources"] = srcs
    cfgmod.save(CFG)
    return {"ok": True, "name": name, "abs": str(cfgmod.resolve(path)), "exists": cfgmod.resolve(path).is_dir()}


@app.delete("/api/sources")
def api_source_delete(name: str):
    srcs = [dict(s) for s in (CFG.get("sources") or []) if str(s.get("name")) != name]
    if len(srcs) == len(CFG.get("sources") or []):
        raise HTTPException(404, "目录不存在")
    CFG["sources"] = srcs
    cfgmod.save(CFG)
    return {"ok": True}


@app.post("/api/sources/toggle")
def api_source_toggle(payload: Dict[str, Any] = Body(...)):
    name = str(payload.get("name") or "")
    for s in CFG.get("sources") or []:
        if str(s.get("name")) == name:
            s["enabled"] = bool(payload.get("enabled", True))
            cfgmod.save(CFG)
            return {"ok": True, "enabled": s["enabled"]}
    raise HTTPException(404, "目录不存在")


# ---------------- 搜索集合 ----------------
# 集合 = 名字（自定义）+ 若干「来源名」；只影响搜索范围，不动索引数据。

def _collections() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for c in CFG.get("collections") or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        out.append({"name": name, "sources": [str(s) for s in (c.get("sources") or [])]})
    return out


@app.get("/api/collections")
def api_collections():
    per_src = {
        str(r["source"]): int(r["files"])
        for r in CON.execute("SELECT source, COUNT(*) files FROM files GROUP BY source")
    }
    cols = _collections()
    for c in cols:
        c["files"] = sum(per_src.get(s, 0) for s in c["sources"])
    return {"collections": cols}


@app.post("/api/collections")
def api_collection_save(payload: Dict[str, Any] = Body(...)):
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "集合名不能为空")
    sources = [str(s) for s in (payload.get("sources") or []) if str(s).strip()]
    if not sources:
        raise HTTPException(400, "至少要选一个来源")
    known = {str(s.get("name")) for s in (CFG.get("sources") or [])}
    unknown = [s for s in sources if s not in known]
    if unknown:
        raise HTTPException(400, "来源不存在：" + "、".join(unknown))
    # 同名视为覆盖（改名靠先删后建）
    rest = [c for c in _collections() if c["name"] != name]
    rest.append({"name": name, "sources": sources})
    rest.sort(key=lambda c: c["name"])
    CFG["collections"] = rest
    cfgmod.save(CFG)
    log.info("集合已保存：%s → %s", name, sources)
    return {"ok": True, "name": name, "sources": sources}


@app.delete("/api/collections")
def api_collection_delete(name: str):
    cols = _collections()
    rest = [c for c in cols if c["name"] != name]
    if len(rest) == len(cols):
        raise HTTPException(404, "集合不存在")
    CFG["collections"] = rest
    cfgmod.save(CFG)
    return {"ok": True}


# ---------------- 路径去除集 ----------------
# 去除集 = 名字（自定义）+ 若干「文件夹路径」。路径不必是已索引的目录，常见是某个大目录
# 下的子文件夹；搜索时把这些路径（含其子目录）下的内容从查询范围里排除，只影响搜索。

def _exclude_sets() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for s in CFG.get("exclude_sets") or []:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "").strip()
        if not name:
            continue
        paths = [str(p).strip() for p in (s.get("paths") or []) if str(p).strip()]
        out.append({"name": name, "paths": paths})
    return out


def _norm_ex_paths(raw) -> List[str]:
    """路径归一：展开环境变量、相对路径按项目根展开、斜杠统一、去尾部分隔符；按大小写去重。"""
    out: List[str] = []
    seen: set = set()
    for p in raw or []:
        s = str(p).strip().strip('"')
        if not s:
            continue
        s = str(cfgmod.resolve(s))
        k = s.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(s)
    return out


@app.get("/api/exclude_sets")
def api_exclude_sets():
    sets = _exclude_sets()
    for s in sets:
        s["missing"] = [p for p in s["paths"] if not Path(p).is_dir()]
    return {"sets": sets}


@app.post("/api/exclude_sets")
def api_exclude_set_save(payload: Dict[str, Any] = Body(...)):
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "去除集名称不能为空")
    paths = _norm_ex_paths(payload.get("paths"))
    if not paths:
        raise HTTPException(400, "请至少填写一个文件夹路径")
    # 同名视为覆盖（改名靠先删后建）
    rest = [s for s in _exclude_sets() if s["name"] != name]
    rest.append({"name": name, "paths": paths})
    rest.sort(key=lambda s: s["name"])
    CFG["exclude_sets"] = rest
    cfgmod.save(CFG)
    log.info("去除集已保存：%s → %s", name, paths)
    return {"ok": True, "name": name, "paths": paths}


@app.delete("/api/exclude_sets")
def api_exclude_set_delete(name: str):
    sets = _exclude_sets()
    rest = [s for s in sets if s["name"] != name]
    if len(rest) == len(sets):
        raise HTTPException(404, "去除集不存在")
    CFG["exclude_sets"] = rest
    cfgmod.save(CFG)
    return {"ok": True}


# ---------------- 索引设置 ----------------

@app.get("/api/ingest_settings")
def api_ingest_settings():
    ing = CFG.get("ingest") or {}
    return {
        "video_workers": int(ing.get("video_workers", 2) or 1),
        "min_workers": 1,
        "max_workers": 8,
    }


@app.post("/api/ingest_settings")
def api_ingest_settings_save(payload: Dict[str, Any] = Body(...)):
    """改「视频并行抽帧」数；改动在下次「建立索引」时生效，不影响正在跑的任务。"""
    try:
        w = int(payload.get("video_workers"))
    except (TypeError, ValueError):
        raise HTTPException(400, "video_workers 必须是整数")
    if not 1 <= w <= 8:
        raise HTTPException(400, "video_workers 取值范围 1~8")
    CFG.setdefault("ingest", {})["video_workers"] = w
    cfgmod.save(CFG)
    log.info("并行抽帧数已改为 %d（下次任务生效）", w)
    return {"ok": True, "video_workers": w}


# ---------------- 索引数据管理（删除索引） ----------------

@app.get("/api/index_sources")
def api_index_sources():
    """按来源列出已索引的数据量，供界面做「清除索引」。"""
    rows = CON.execute(
        "SELECT source AS name, COUNT(*) AS files,"
        " SUM(kind='image') AS images, SUM(kind='video') AS videos,"
        " SUM(status='done') AS done, SUM(status='pending') AS pending,"
        " SUM(status='error') AS errored, SUM(status='missing') AS missing"
        " FROM files GROUP BY source"
    ).fetchall()
    frames = {
        (str(r["source"]), str(r["kind"])): int(r["n"])
        for r in CON.execute(
            "SELECT f.source AS source, f.kind AS kind, COUNT(*) AS n FROM frames fr"
            " JOIN files f ON f.id = fr.file_id GROUP BY f.source, f.kind"
        )
    }
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for r in rows:
        name = str(r["name"])
        seen.add(name)
        out.append(
            {
                "name": name, "files": int(r["files"]),
                "frames": frames.get((name, "image"), 0) + frames.get((name, "video"), 0),
                "images": int(r["images"] or 0), "videos": int(r["videos"] or 0),
                "frames_image": frames.get((name, "image"), 0),
                "frames_video": frames.get((name, "video"), 0),
                "done": int(r["done"] or 0), "pending": int(r["pending"] or 0),
                "error": int(r["errored"] or 0), "missing": int(r["missing"] or 0),
            }
        )
    for s in CFG.get("sources") or []:  # 配置里还没索引数据的来源也列出来（0 条）
        name = str(s.get("name") or "")
        if name and name not in seen:
            out.append({"name": name, "files": 0, "frames": 0, "images": 0, "videos": 0,
                        "frames_image": 0, "frames_video": 0,
                        "done": 0, "pending": 0, "error": 0, "missing": 0})
    out.sort(key=lambda x: (-x["files"], x["name"]))
    return {"sources": out}


# ---------------- 失败文件 ----------------

@app.get("/api/errors")
def api_errors(limit: int = 500):
    """失败文件清单（供界面查看失败原因，可按 id 定位到资源管理器）。"""
    limit = max(1, min(2000, int(limit)))
    total = int(CON.execute("SELECT COUNT(*) FROM files WHERE status='error'").fetchone()[0])
    rows = CON.execute(
        "SELECT id, source, path, kind, size, err, done_at FROM files WHERE status='error'"
        " ORDER BY source, path LIMIT ?",
        (limit,),
    ).fetchall()
    items = [
        {
            "id": int(r["id"]), "source": str(r["source"]), "path": str(r["path"]),
            "name": Path(r["path"]).name, "kind": str(r["kind"]),
            "size": int(r["size"] or 0), "err": str(r["err"] or "（未记录原因）"),
            "failed_at": float(r["done_at"] or 0),
        }
        for r in rows
    ]
    return {"total": total, "shown": len(items), "items": items}


# ---------------- 失效文件（missing） ----------------

@app.post("/api/missing/quick")
def api_missing_quick(payload: Optional[Dict[str, Any]] = Body(default=None)):
    """快速检索失效索引：只对磁盘做一次「文件还在不在」的核对。

    不重扫目录树、不重新编码、不改库、不动磁盘 —— 纯只读，所以随时可点。
    实测 26.8 万条索引 0.9 秒（同样的事逐个 os.path.exists 要 147 秒）。
    返回 gone（磁盘上已没有）/ changed（还在但大小变了 → 索引该重建）
    两份清单，外加按来源的统计。see app/missing.py 里的耗时对比表。
    """
    payload = payload or {}
    src = str(payload.get("source") or "").strip()
    try:
        limit = int(payload.get("limit") or 500)
    except (TypeError, ValueError):
        raise HTTPException(400, "limit 需要是数字")
    res = missing.quick_check(CON, source=src, limit=limit)
    log.info(
        "快速检索：核对 %d 个文件 / %d 个目录 → 失效 %d、大小变化 %d，用时 %.2f s",
        res["checked"], res["dirs"], res["gone_total"], res["changed_total"],
        res["elapsed_ms"] / 1000.0,
    )
    return res


@app.post("/api/missing/mark")
def api_missing_mark(payload: Dict[str, Any] = Body(...)):
    """把快速检索检出的文件标成失效（status='missing'）。

    只改状态、不删索引，所以后悔了还能在「失效文件」里看到它们；
    真要腾空间再点「清理全部失效索引」。
    """
    paths = payload.get("paths")
    if not isinstance(paths, list) or not paths:
        raise HTTPException(400, "缺少 paths（快速检索检出的路径列表）")
    if JOB["state"] == "running":
        raise HTTPException(409, "有任务正在运行，等它结束再更新状态")
    with DB_LOCK:
        n = missing.mark_missing(CON, [str(p) for p in paths])
    _invalidate()
    log.info("快速检索：已把 %d 个失效文件标记为 missing", n)
    return {"ok": True, "marked": n}


@app.post("/api/missing/update")
def api_missing_update(payload: Optional[Dict[str, Any]] = Body(default=None)):
    """更新现有索引：把「改名 / 移动 / 删除」同步回索引里。

    dry_run=true（默认）只回清单、一个字都不写 —— 界面拿它做「应用前预览」。
    改名与移动只改 files.path（帧与向量原样保留，不重新编码）；删除只把状态改成
    missing（索引与向量都留着，想腾空间再点「清理全部失效索引」）。
    磁盘上的文件一个都不动。

    找新位置的判据是「大小完全相同 + 修改时间差 ≤1 秒 + 媒体类型一致」，
    所以应用前一定看一眼预览清单；真动库时还会在 data/ 下留一份改动记录。
    """
    payload = payload or {}
    src = str(payload.get("source") or "").strip()
    try:
        limit = int(payload.get("limit") or 300)
    except (TypeError, ValueError):
        raise HTTPException(400, "limit 需要是数字")
    dry = payload.get("dry_run", True) is not False
    force = bool(payload.get("force"))

    srcs = cfgmod.sources(CFG, only_existing=False)
    if src:
        hit = [s for s in srcs if s["name"] == src]
        if not hit:
            raise HTTPException(404, f"目录不存在或未在配置里：{src}")
        if not Path(str(hit[0]["path"])).is_dir():
            raise HTTPException(409, f"这个目录读不到（硬盘没插 / 盘符变了？）：{hit[0]['path']}")
    # 走的是**全部**来源的目录树：只扫一个来源的话，「文件搬到别的来源目录下」
    # 会被当成删除。source 只用来筛这次处理哪一批索引记录。
    roots = [(s["name"], str(s["path"])) for s in srcs]
    if not roots:
        raise HTTPException(400, "没有可用的来源目录")

    t0 = time.perf_counter()
    plan = missing.plan_update(
        CON, roots, source=src, follow=bool(CFG["ingest"].get("follow_symlinks"))
    )
    res = missing.sample(plan, limit)
    res["dry_run"] = dry
    res["scan_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    if dry:
        log.info(
            "更新索引预览：核对 %d 条 → 改名 %d、移动 %d、已删除 %d、内容变化 %d（用时 %.1fs）",
            res["checked"], res["renamed_total"], res["moved_total"],
            res["deleted_total"], res["changed_total"], res["scan_ms"] / 1000.0,
        )
        return res

    if JOB["state"] == "running":
        raise HTTPException(409, "有任务正在运行，等它结束再更新索引")
    with DB_LOCK:
        out = missing.apply_update(CON, plan, force=force,
                                   record_dir=cfgmod.ROOT / "data")
    if out.get("applied"):
        _invalidate()          # 路径变了，检索结果的路径缓存要作废
    res["apply"] = out
    res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    log.info(
        "更新索引：改名 %d、移动 %d、标记失效 %d%s（用时 %.1fs）",
        out["renamed"], out["moved"], out["deleted"],
        "（被安全阀拦下）" if out.get("blocked") else "", res["elapsed_ms"] / 1000.0,
    )
    return res


@app.get("/api/missing")
def api_missing(limit: int = 500):
    """已从磁盘消失（或不在监控目录里）的文件清单，供界面确认后清理索引。"""
    limit = max(1, min(5000, int(limit)))
    total = int(CON.execute("SELECT COUNT(*) FROM files WHERE status='missing'").fetchone()[0])
    rows = CON.execute(
        "SELECT id, source, path, kind, n_frames, size FROM files WHERE status='missing'"
        " ORDER BY source, path LIMIT ?",
        (limit,),
    ).fetchall()
    items = [
        {
            "id": int(r["id"]), "source": str(r["source"]), "path": str(r["path"]),
            "name": Path(r["path"]).name, "kind": str(r["kind"]),
            "n_frames": int(r["n_frames"] or 0), "size": int(r["size"] or 0),
        }
        for r in rows
    ]
    return {"total": total, "shown": len(items), "items": items}


@app.post("/api/missing/purge")
def api_missing_purge():
    """清掉全部失效（missing）记录的索引：帧级联删除，不动磁盘。

    不做自动清理：磁盘没插、盘符变了都会让整批文件「消失」，
    自动删会把几小时的索引白扔掉，所以只在界面点按钮才执行。
    """
    if JOB["state"] == "running":
        raise HTTPException(409, "有任务正在运行，等它结束再清理")
    with DB_LOCK:
        n_frames = int(
            CON.execute(
                "SELECT COUNT(*) FROM frames WHERE file_id IN"
                " (SELECT id FROM files WHERE status='missing')"
            ).fetchone()[0]
        )
        # 先把这些文件所在的目录从 mtime 缓存里摘掉：它们刚被删了记录，缓存不能再
        # 拿「目录没变」把它们当成还在（下次扫描会重新枚举这几个目录）。
        gone_dirs = {
            os.path.dirname(str(r["path"]))
            for r in CON.execute("SELECT path FROM files WHERE status='missing'")
        }
        db.dir_forget_exact(CON, gone_dirs)
        n_files = CON.execute("DELETE FROM files WHERE status='missing'").rowcount
        CON.commit()
    _invalidate()
    log.info("已清理失效索引：%d 个文件 / %d 帧（%d 个目录缓存已失效）",
             n_files, n_frames, len(gone_dirs))
    return {"ok": True, "files": n_files, "frames": n_frames}


@app.post("/api/sources/purge")
def api_source_purge(payload: Dict[str, Any] = Body(...)):
    """删除某个来源的索引记录（files + frames 级联），不动源文件。

    清掉后该来源若仍在 config 里且启用，下次「建立索引」会重新收录、重新编码。
    """
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "缺少 name")
    if JOB["state"] == "running":
        raise HTTPException(409, "有任务正在运行，等它结束再清除")
    src = next(
        (s for s in cfgmod.sources(CFG, only_existing=False) if s["name"] == name), None
    )
    with DB_LOCK:
        n_frames = int(
            CON.execute(
                "SELECT COUNT(*) FROM frames WHERE file_id IN"
                " (SELECT id FROM files WHERE source=?)",
                (name,),
            ).fetchone()[0]
        )
        n_files = CON.execute("DELETE FROM files WHERE source=?", (name,)).rowcount  # frames 走级联
        # 这个来源的记录被清空了，目录 mtime 缓存必须跟着丢 —— 否则下次扫描会认为
        # 「目录没变」而跳过，这个来源就再也收录不回来了。
        n_dirs = db.dir_forget(CON, str(src["path"])) if src else db.dir_forget(CON)
        CON.commit()
    _invalidate()
    log.info("已清除来源 %s 的索引：%d 个文件 / %d 帧（%d 个目录缓存已失效）",
             name, n_files, n_frames, n_dirs)
    return {"ok": True, "source": name, "files": n_files, "frames": n_frames}


@app.post("/api/files/missing")
def api_files_missing(payload: Dict[str, Any] = Body(...)):
    """把一批路径标成失效（桌面端把文件删进回收站后立刻调用）。

    只改 files.status，帧与向量都留着：删掉的文件马上从检索/比对结果里消失
    （Searcher 的候选池不含 missing）；从回收站还原后，下次同步这个文件夹
    （功能四 / 增量复查）会把它原地恢复成 done，不重新编码。
    """
    raw = payload.get("paths")
    if isinstance(raw, str):
        raw = [raw]
    keys = []
    for p in raw or []:
        s = str(p or "").strip().strip('"')
        if s:
            keys.append(os.path.normcase(os.path.normpath(os.path.expandvars(s))))
    keys = list(dict.fromkeys(keys))
    if not keys:
        raise HTTPException(400, "缺少 paths（要标成失效的路径，可以是数组或单个字符串）")
    n = 0
    now = time.time()
    with DB_LOCK:
        for i in range(0, len(keys), 400):
            chunk = keys[i: i + 400]
            ph = ",".join("?" * len(chunk))
            rows = CON.execute(
                f"SELECT id, status FROM files WHERE lower(path) IN ({ph})", chunk
            ).fetchall()
            for r in rows:
                if r["status"] == "missing":
                    continue
                CON.execute(
                    "UPDATE files SET status='missing', err=?, done_at=? WHERE id=?",
                    ("已删除（回收站可还原）", now, int(r["id"])),
                )
                n += 1
        CON.commit()
    if n:
        _invalidate()          # 候选池变了，检索缓存要作废（帧数不变，靠这一步刷新）
    log.info("标记失效：请求 %d 条路径，命中 %d 个已入库文件", len(keys), n)
    return {"ok": True, "files": n}


@app.post("/api/admin/clear_index")
def api_clear_index():
    """清空全部索引：DB 记录 + 向量库（连槽位一起重置）。"""
    global STORE, SEARCHER
    if JOB["state"] == "running":
        raise HTTPException(409, "有任务正在运行，等它结束再清空")
    with DB_LOCK:
        n_frames = int(CON.execute("SELECT COUNT(*) FROM frames").fetchone()[0])
        n_files = int(CON.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        CON.execute("DELETE FROM frames")
        CON.execute("DELETE FROM files")
        db.dir_forget(CON)          # 连目录 mtime 缓存一起清，下次是干净的首次全扫
        CON.commit()
    # Windows 下 memmap 句柄会锁住向量文件，必须先 close 再删目录
    if STORE is not None:
        STORE.close()
    shutil.rmtree(cfgmod.store_dir(CFG), ignore_errors=True)
    STORE = None
    SEARCHER = None
    if detect_dim():
        ensure_store()  # 建回一个空库，状态栏立刻恢复可用
    log.info("已清空索引：%d 个文件 / %d 帧", n_files, n_frames)
    return {"ok": True, "files": n_files, "frames": n_frames}


# ---------------- 任务入口 ----------------

@app.get("/api/job")
def api_job():
    return job_view()


@app.post("/api/job/incr")
def api_job_incr(payload: Dict[str, Any] = Body(...)):
    """单目录增量复查：只扫这个目录、只编码它下面待处理的文件。

    按钮不阻塞：当前有任务在跑时排队等（可连点多个目录），空闲时立刻开始。
    注意：这条必须声明在 /api/job/{kind} 前面，否则会被它先匹配走。
    """
    name = str(payload.get("source") or "").strip()
    if not name:
        raise HTTPException(400, "缺少 source")
    known = {
        str(s.get("name")) for s in (CFG.get("sources") or []) if s.get("enabled", True)
    }
    if name not in known:
        raise HTTPException(404, f"目录不存在或未启用：{name}")

    with JOB_LOCK:
        busy_same = (
            JOB["state"] == "running" and JOB["kind"] == "incr" and JOB.get("source") == name
        )
        queued_same = any(q["source"] == name and q["kind"] == "incr" for q in JOB_QUEUE)
        dup = busy_same or queued_same
    if dup:
        return {"ok": True, "state": "dup", "source": name, "position": 0}

    st = start_job(
        "incr", lambda: _do_index(only=name), label=f"增量复查 {name}", source=name, queue=True
    )
    with JOB_LOCK:
        pos = len(JOB_QUEUE)
    log.info("增量复查 %s：%s", name, st)
    return {"ok": True, "state": st, "source": name, "position": pos}


@app.post("/api/job/folder")
def api_job_folder(payload: Dict[str, Any] = Body(...)):
    """更新单个文件夹的索引（功能四：把文件夹拖进来，只同步它相关的那部分）。

    范围收窄到这个文件夹：登记它下面的新增/变化文件；改名/移动沿用「同大小同修改
    时间且旧路径已消失」的认领逻辑，只改路径、不重新编码；文件夹里已消失的记录标成
    失效。文件夹之外的索引一律不动。
    与 /api/job/incr 一样：有任务在跑就排队（可以连拖几个文件夹），重复请求返回 dup。
    注意：这条必须声明在 /api/job/{kind} 前面，否则会被它先匹配走。
    """
    raw = str(payload.get("path") or "").strip().strip('"')
    if not raw:
        raise HTTPException(400, "缺少 path")
    p = Path(os.path.expandvars(raw))
    if not p.is_dir():
        raise HTTPException(400, f"文件夹不存在或读不到：{p}")
    try:
        src = ingest._source_for_path(CFG, p)
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    if not Path(str(src["path"])).is_dir():
        raise HTTPException(409, f"存放它的来源目录读不到（硬盘没插 / 盘符变了？）：{src['path']}")

    label = f"更新文件夹索引 {os.path.normpath(str(p))}"
    with JOB_LOCK:
        dup = (
            JOB["state"] == "running"
            and JOB["kind"] == "folder"
            and JOB.get("label") == label
        ) or any(q["kind"] == "folder" and q["label"] == label for q in JOB_QUEUE)
    if dup:
        return {"ok": True, "state": "dup", "source": src["name"], "path": str(p), "position": 0}

    st = start_job(
        "folder", lambda: _do_index(folder=str(p)), label=label, source=src["name"], queue=True
    )
    with JOB_LOCK:
        pos = len(JOB_QUEUE)
    log.info("更新文件夹索引 %s（来源 %s）：%s", p, src["name"], st)
    return {"ok": True, "state": st, "source": src["name"], "path": str(p), "position": pos}


@app.post("/api/job/{kind}")
def api_job_start(kind: str, payload: Optional[Dict[str, Any]] = Body(default=None)):
    body = payload or {}
    # full=true：忽略目录 mtime 缓存、逐文件真比对（慢一次，能发现「内容原地改写」）
    full = bool(body.get("full"))
    if kind == "scan":
        st = start_job("scan", lambda: _do_scan(), label="扫描目录")
    elif kind == "index":
        label = "全量重扫" if full else "建立索引"
        st = start_job("index", lambda: _do_index(False, full=full), label=label)
    elif kind == "retry":
        st = start_job("retry", lambda: _do_index(True), label="重试失败")
    elif kind == "model":
        st = start_job("model", lambda: get_encoder().dim, label="加载模型")
    else:
        raise HTTPException(400, f"未知任务：{kind}")
    if st == "busy":
        raise HTTPException(409, f"已有任务在跑：{JOB['label'] or JOB['kind']}")
    return {"ok": True, "kind": kind, "state": st, "full": full}


@app.post("/api/admin/reload")
def api_reload():
    global CFG
    CFG = cfgmod.load()
    thumbs.configure(CFG["thumb"]["max_side"], CFG["thumb"]["cache_items"])
    return {"ok": True, "sources": len(CFG.get("sources") or [])}


@app.post("/api/admin/clear_thumbs")
def api_clear_thumbs():
    thumbs.cache_clear()
    return {"ok": True}


def main() -> None:
    import uvicorn

    host = CFG["server"]["host"]
    port = int(CFG["server"]["port"])
    log.info("Drecall 启动： http://%s:%d   根目录 %s", host, port, cfgmod.ROOT)
    log.info("模型：%s", "已就绪" if model_ready() else f"缺失 → {cfgmod.model_dir(CFG)}")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()