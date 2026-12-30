"""按需出图。

帧本身绝不落盘：命中后拿 (路径, 时间点) 现取一张 JPEG，
再用内存 LRU 顶住滚动时的重复请求。
"""

from __future__ import annotations

import io
import logging
import subprocess
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image

log = logging.getLogger("drecall.thumbs")

_CACHE: "OrderedDict[Tuple, bytes]" = OrderedDict()
_LOCK = threading.Lock()
_MAX_ITEMS = 256

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def configure(max_side: int, cache_items: int) -> None:
    global _MAX_ITEMS, _DEFAULT_SIDE
    _MAX_ITEMS = max(16, int(cache_items))
    _DEFAULT_SIDE = max(64, int(max_side))


_DEFAULT_SIDE = 360


def _cache_get(key: Tuple) -> Optional[bytes]:
    with _LOCK:
        data = _CACHE.get(key)
        if data is not None:
            _CACHE.move_to_end(key)
        return data


def _cache_put(key: Tuple, data: bytes) -> None:
    with _LOCK:
        _CACHE[key] = data
        _CACHE.move_to_end(key)
        while len(_CACHE) > _MAX_ITEMS:
            _CACHE.popitem(last=False)


def cache_clear() -> None:
    with _LOCK:
        _CACHE.clear()


# ---------- 出图 ----------

def _image_thumb(path: Path, max_side: int) -> bytes:
    from PIL import ImageOps

    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im)
        if getattr(im, "is_animated", False):
            im.seek(0)
        im = im.convert("RGB")
        im.thumbnail((max_side, max_side), Image.BILINEAR)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=82, optimize=False)
        return buf.getvalue()


def _video_thumb(path: Path, ts: float, max_side: int) -> bytes:
    """用 ffmpeg 取指定时间点的一帧。输出走管道，不写临时文件。"""
    ss = max(0.0, float(ts or 0.0))
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-ss", f"{ss:.3f}",
        "-i", str(path),
        "-frames:v", "1", "-an", "-sn",
        "-vf", f"scale={max_side}:{max_side}:force_original_aspect_ratio=decrease",
        "-f", "mjpeg", "-q:v", "4",
        "-",
    ]
    p = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=30, creationflags=_CREATE_NO_WINDOW,
    )
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError(f"ffmpeg 取帧失败: {p.stderr.decode('utf-8', 'ignore')[:200]}")
    return p.stdout


def get_thumb(path: Path, ts: Optional[float] = None, max_side: Optional[int] = None) -> bytes:
    side = int(max_side or _DEFAULT_SIDE)
    key = (str(path), None if ts is None else round(float(ts), 2), side)
    data = _cache_get(key)
    if data is not None:
        return data
    if ts is None:
        data = _image_thumb(path, side)
    else:
        data = _video_thumb(path, float(ts), side)
    _cache_put(key, data)
    return data