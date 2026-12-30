"""配置加载：多目录语料配置 + 全局路径约定。

配置文件是 config.yaml，随时可改；来源目录列表是它的 sources 字段，
增删目录只动配置，不动代码（阶段1 起就保持这条约束，方便阶段3 换沙盒）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.yaml"

IMAGE_EXT = {
    ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif",
    ".tif", ".tiff", ".jfif", ".avif",
}
VIDEO_EXT = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".ts",
    ".m4v", ".webm", ".mpg", ".mpeg", ".rmvb", ".rm", ".vob", ".3gp",
}

# 走目录树时一律跳过的目录（系统/版本控制/依赖缓存，里面不可能有用户的媒体文件）。
# ingest.iter_media 与 missing._walk_roots 共用同一份，避免两边的「扫描范围」口径漂移。
SKIP_DIRS = {"$RECYCLE.BIN", "System Volume Information", ".git", "node_modules", "__pycache__"}

DEFAULTS: Dict[str, Any] = {
    "server": {"host": "127.0.0.1", "port": 8787},
    "model": {
        "local_dir": "models/chinese-clip-vit-base-patch16",
        "hf_repo": "OFA-Sys/chinese-clip-vit-base-patch16",
        "ms_repo": "AI-ModelScope/chinese-clip-vit-base-patch16",
        "device": "cuda",
        "batch_size": 16,
    },
    "store": {"dir": "data/index"},
    "search": {"top_k": 300, "max_per_file": 3, "min_score": 0.20, "limit": 60},
    "ingest": {"video_enabled": False, "follow_symlinks": False, "commit_every": 200,
               "video_workers": 2},  # 同时抽帧的视频数（并行提速，4GB 显存别开太大）
    # 视频抽帧参数：按时长均匀采样（interval）→ phash 去重；长视频点数封顶后自动均摊
    "video": {
        "max_frames": 120,         # 单个视频最多入库帧数
        "interval": 0.5,           # 采样间隔（秒）：时长/间隔 超过 max_frames 就按上限均摊
        "dedup_hamming": 4,        # phash 汉明距离 ≤ 该值算重复帧
        "hwaccel": "cuda",         # 解码加速：cuda / auto / none（失败自动回退软解）
        "timeout": 1800,           # 单个视频的解码超时（秒）
    },
    "thumb": {"max_side": 360, "cache_items": 256},
    "sources": [],
    # 搜索集合：名字自定义，成员是上面 sources 里的「来源名」；搜索时可只搜某个集合
    "collections": [],
    # 路径去除集：名字自定义，成员是任意「文件夹路径」（常见是大目录里的子文件夹，
    # 不必是已索引的目录）；搜索时把这些路径（含其子目录）下的内容从范围里排除
    "exclude_sets": [],
}


def _deep_merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load(path: Path | None = None) -> Dict[str, Any]:
    """读配置；缺字段用 DEFAULTS 补齐。"""
    p = Path(path) if path else CONFIG_PATH
    raw: Dict[str, Any] = {}
    if p.exists():
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return _deep_merge(DEFAULTS, raw)


def save(cfg: Dict[str, Any], path: Path | None = None) -> None:
    p = Path(path) if path else CONFIG_PATH
    p.write_text(
        yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, default_flow_style=False),
        encoding="utf-8",
    )


def resolve(value: str) -> Path:
    """相对路径按项目根目录展开，支持 %USERPROFILE% 之类的环境变量。"""
    s = os.path.expandvars(str(value)).strip().strip('"')
    p = Path(s)
    return p if p.is_absolute() else (ROOT / p)


def db_path(cfg: Dict[str, Any]) -> Path:
    return ROOT / "data" / "drecall.db"


def store_dir(cfg: Dict[str, Any]) -> Path:
    return resolve(cfg["store"]["dir"])


def model_dir(cfg: Dict[str, Any]) -> Path:
    return resolve(cfg["model"]["local_dir"])


def sources(cfg: Dict[str, Any], only_existing: bool = True) -> List[Dict[str, Any]]:
    """启用的来源目录，path 已解析成绝对路径。"""
    out: List[Dict[str, Any]] = []
    for i, src in enumerate(cfg.get("sources") or []):
        if not isinstance(src, dict) or not src.get("path"):
            continue
        if not src.get("enabled", True):
            continue
        p = resolve(src["path"])
        if only_existing and not p.is_dir():
            continue
        out.append(
            {
                "name": str(src.get("name") or f"source{i + 1}"),
                "path": p,
                "kind": str(src.get("kind") or "auto").lower(),
            }
        )
    return out


def ensure_dirs(cfg: Dict[str, Any]) -> None:
    (ROOT / "data").mkdir(parents=True, exist_ok=True)
    store_dir(cfg).mkdir(parents=True, exist_ok=True)