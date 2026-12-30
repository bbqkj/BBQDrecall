# -*- coding: utf-8 -*-
"""Drecall 后端客户端。

把旧版散落的 urllib 调用收拢到一处：统一超时、统一错误消息、统一 JSON 解析。
所有异常都抛 `ApiError`，调用方只需 catch 一种。
"""
from __future__ import annotations

import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .const import DEFAULT_API


class ApiError(RuntimeError):
    """所有后端交互失败的统一异常。"""


def _base(url: str) -> str:
    return (url or DEFAULT_API).rstrip("/")


def _read_json(r) -> dict:
    raw = r.read()
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError) as e:
        raise ApiError(f"返回不是合法 JSON：{e}") from e


# ---------------- 基础动词 ----------------
def api_post(base_url: str, path: str, payload: dict, timeout: float = 3600) -> dict:
    url = _base(base_url) + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return _read_json(r)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise ApiError(f"HTTP {e.code} {body or e.reason}") from e
    except urllib.error.URLError as e:
        raise ApiError(f"连不上 {url}（{e.reason}）") from e
    except ApiError:
        raise
    except Exception as e:
        raise ApiError(f"请求失败：{e}") from e


def api_get(base_url: str, path: str, timeout: float = 30) -> dict:
    url = _base(base_url) + path
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return _read_json(r)
    except ApiError:
        raise
    except Exception as e:
        raise ApiError(f"取 {path} 失败：{e}") from e


def api_bytes(url: str, timeout: float = 60) -> bytes:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.read()
    except Exception as e:
        raise ApiError(f"下载失败：{e}") from e


def api_ping(base_url: str, timeout: float = 5) -> bool:
    try:
        api_get(base_url, "/api/stats", timeout=timeout)
        return True
    except ApiError:
        return False


# ---------------- 功能三 · 内容搜索 ----------------
def api_search(base_url: str, *, text=None, image_path=None, kind=None,
               limit=60, min_score=0.25, collection=None, source=None,
               exclude=None, timeout: float = 900) -> dict:
    """POST /api/search —— 文字搜图 / 以图搜图（multipart）。

    查询参数只保留非空项；body 必须给 text 或 image_path 之一。
    """
    qs = urllib.parse.urlencode({k: v for k, v in {
        "kind": kind or "",
        "limit": int(limit) if limit else "",
        "min_score": f"{float(min_score):.4f}" if min_score is not None else "",
        "collection": collection or "",
        "source": source or "",
        "exclude": exclude or "",
    }.items() if v != ""})

    url = _base(base_url) + "/api/search" + (("?" + qs) if qs else "")
    boundary = "----sortFileBoundary" + uuid.uuid4().hex

    buf = io.BytesIO()

    def w(b: bytes):
        buf.write(b)

    def part(name: str, value):
        w(f"--{boundary}\r\n".encode())
        w(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        w(str(value).encode("utf-8"))
        w(b"\r\n")

    if text:
        part("text", text)

    if image_path:
        p = Path(image_path)
        w(f"--{boundary}\r\n".encode())
        w((f'Content-Disposition: form-data; name="image"; '
           f'filename="{p.name}"\r\n'
           f'Content-Type: application/octet-stream\r\n\r\n').encode("utf-8"))
        w(p.read_bytes())
        w(b"\r\n")
        # 把磁盘路径一并送去，后端可复用已有向量
        part("path", str(p))

    if not text and not image_path:
        raise RuntimeError("查询需要 text 或 image_path 之一")

    w(f"--{boundary}--\r\n".encode())

    req = urllib.request.Request(
        url, data=buf.getvalue(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return _read_json(r)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise ApiError(f"HTTP {e.code} {body or e.reason}") from e
    except urllib.error.URLError as e:
        raise ApiError(f"连不上 {url}（{e.reason}）") from e
    except ApiError:
        raise
    except Exception as e:
        raise ApiError(f"请求失败：{e}") from e


# ---------------- 缩略图 ----------------
def thumb_url(base_url: str, frame_id, size: int) -> str:
    return f"{_base(base_url)}/api/thumb/{frame_id}?size={size}"


def fetch_thumbs_raw(base_url: str, items, size: int, key="frame_id",
                     workers: int = 8) -> tuple[dict, dict]:
    """并发取缩略图字节。返回 (bytes_map, bad_map)。

    这里只负责取字节，解码交给调用方（UI 层），保持本模块无 GUI 依赖。
    """
    jobs = {}
    for it in items:
        fid = it.get(key) if isinstance(it, dict) else it
        if not fid or fid in jobs:
            continue
        jobs[fid] = thumb_url(base_url, fid, size)

    if not jobs:
        return {}, {}

    out, bad = {}, {}
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        futs = {pool.submit(api_bytes, u, 60): fid for fid, u in jobs.items()}
        for fut in as_completed(futs):
            fid = futs[fut]
            try:
                raw = fut.result()
                if not raw:
                    raise ValueError("空响应")
                out[fid] = raw
            except Exception as e:
                bad[fid] = str(e)[:60]
    return out, bad


# ---------------- 功能四 · 更新索引 ----------------
def api_stats(base_url: str, timeout: float = 8) -> dict:
    """GET /api/stats —— 同时用于功能四前置校验与功能五 GPU 探测。"""
    return api_get(base_url, "/api/stats", timeout=timeout)


def api_job_folder(base_url: str, path) -> dict:
    """POST /api/job/folder —— 提交文件夹索引更新任务。

    ⚠️ 功能四已经不用它了（那一套「只同步这个夹 + 标失效 + 认领」就是用户要
    去掉的淘汰方案），接口留着是因为旧版脚本/探针还在调，别当死代码删。
    """
    return api_post(base_url, "/api/job/folder", {"path": str(path)}, timeout=30)


def api_job_start(base_url: str, kind: str, payload: dict | None = None) -> dict:
    """POST /api/job/{kind} —— 起一个整库任务（网页版「建立索引 / 全量重扫」走这条）。

    kind:
      · "index"  → payload {"full": False/True}：
          False = 建立索引（只扫动过的目录，按目录 mtime，日常几秒）
          True  = 全量重扫（忽略目录缓存、逐文件真比对，机械盘约 2 分钟）
      · "scan"   → 只登记、不编码
      · "retry"  → 重试失败项
    已有任务在跑时后端回 409（不是排队），由调用方提示「等当前任务结束」。
    """
    return api_post(base_url, f"/api/job/{kind}", payload or {}, timeout=30)


def api_job(base_url: str, timeout: float = 15) -> dict:
    """GET /api/job —— 当前任务进度。"""
    return api_get(base_url, "/api/job", timeout=timeout)


# ---------------- 功能五 · 相似资源排查 ----------------
def api_find_dupes(base_url: str, body: dict, timeout: float = 120) -> dict:
    return api_post(base_url, "/api/find_dupes", body, timeout=timeout)


def api_find_dupes_poll(base_url: str, token: str, timeout: float = 60) -> dict:
    return api_get(base_url, f"/api/find_dupes/poll?token={token}", timeout=timeout)


def api_find_dupes_clear(base_url: str, timeout: float = 60) -> dict:
    return api_post(base_url, "/api/find_dupes/clear", {}, timeout=timeout)


# ---------------- 功能一 · 相似排序 ----------------
def api_folder_order(base_url: str, folder) -> dict:
    """POST /api/folder_order —— 拿相似排序。注意端点与功能二不同。"""
    return api_post(base_url, "/api/folder_order",
                    {"dir": str(folder), "recursive": False, "mode": "sim"},
                    timeout=3600)


# ---------------- 功能二 · 找相似资源 ----------------
def api_folder_match(base_url: str, body: dict, timeout: float = 1800) -> dict:
    return api_post(base_url, "/api/folder_match", body, timeout=timeout)


def api_folder_match_more(base_url: str, body: dict, timeout: float = 1800) -> dict:
    return api_post(base_url, "/api/folder_match_more", body, timeout=timeout)


def api_file_match(base_url: str, *, path: str, min_score: float = 0.80,
                   max_frames: int = 120, limit: int = 30, topk: int = 12,
                   evidence_per_file: int = 24, collection: str | None = None,
                   source: str | None = None, exclude: str | None = None,
                   encode_missing: bool = True,
                   timeout: float = 1800) -> dict:
    """POST /api/file_match —— 单个文件（视频/图片）查库，结果按**文件**聚合。

    与 `/api/search` 的分工：那个是「一帧」查全库、结果是帧；
    这个是「一个视频」查全库、结果是文件（带覆盖率），视频查询必须走这个。
    """
    body = {
        "path": str(path),
        "min_score": float(min_score),
        "max_frames": int(max_frames),
        "limit": int(limit),
        "topk": int(topk),
        "evidence_per_file": int(evidence_per_file),
        "encode_missing": bool(encode_missing),
    }
    if collection:
        body["collection"] = collection
    if source:
        body["source"] = source
    if exclude:
        body["exclude"] = exclude
    return api_post(base_url, "/api/file_match", body, timeout=timeout)


def api_post_durations(base_url: str, own_durs: dict, timeout: float = 60) -> dict:
    """POST /api/durations —— 本地探到的时长回传落库。"""
    return api_post(base_url, "/api/durations", {"own_durs": own_durs},
                    timeout=timeout)


# ---------------- 查询范围 ----------------
def api_scope_lists(base_url: str, timeout: float = 30) -> dict:
    """一次取回三张列表，供 ScopeBar 填候选。

    这里**原样透传**后端返回，不做形态归一 —— 归一化交给
    `ui.widgets.ScopeBar._rows`，因为后端历史上有三种形态：
      · `{"collections": [{"name":..., "sources":[...]}]}`（旧版 / 实测）
      · `{"sources":     [{"name":..., "path":...}]}`      （旧版 / 实测）
      · `{"sets":        []}`                              （实测 exclude_sets）
      · `{"items": [...]}`                                 （预留）
    早先这里用 `.get("items")` 拆包会把非 items 形态拆成空，实测发现
    「查询集 0 · 目录 0」就是这么来的。
    """
    out = {"collections": [], "sources": [], "excludes": {}}
    try:
        out["collections"] = api_get(base_url, "/api/collections", timeout)
    except ApiError:
        pass
    try:
        out["sources"] = api_get(base_url, "/api/sources", timeout)
    except ApiError:
        pass
    try:
        ex = api_get(base_url, "/api/exclude_sets", timeout) or {}
        out["excludes"] = ex if isinstance(ex, dict) else {}
    except ApiError:
        pass
    return out
