# -*- coding: utf-8 -*-
"""全局常量。所有魔法数字集中在这里，别散落到模块里。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# ---------------- 业务 ----------------
NEW_FOLDER_NAME = "新建文件夹"
DEFAULT_API = "http://127.0.0.1:8787"
# 后端启动脚本的推荐位置（同仓库 backend/run.bat）。界面上可以改成别的路径，
# 这里只用来「第一次打开时把框填好」——文件不存在就留空，不硬塞一个假路径。
DEFAULT_BACKEND_SCRIPT = str(ROOT.parent.parent / "backend" / "run.bat")

# ---------------- 落盘路径 ----------------
# 都放在项目根（main.py 所在目录），与旧版行为一致
LAST_LOG_PATH = ROOT / "sortFile_last.json"      # 旧版单条记录（只在迁移时读）
HISTORY_DIR = ROOT / "sortFile_history"          # 整理历史：一次整理 = 一条快照
HISTORY_INDEX = HISTORY_DIR / "index.json"       # 快照摘要（清单只读它，不读全量 steps）
PREFS_PATH = ROOT / "sortFile_prefs.json"        # 界面配置
CRASH_LOG_PATH = ROOT / "sortFile_crash.log"     # 崩溃现场
CRASH_LOG_MAX = 400 * 1024                       # 超过则截断重来

# ---------------- 扩展名 ----------------
# 与 Drecall 的 app/config.py 保持一致
IMAGE_EXT = {
    ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif",
    ".tif", ".tiff", ".jfif", ".avif",
}
VIDEO_EXT = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".ts",
    ".m4v", ".webm", ".mpg", ".mpeg", ".rmvb", ".rm", ".vob", ".3gp",
}
MEDIA_EXT = IMAGE_EXT | VIDEO_EXT

# ---------------- 功能二 / 三 的界面尺寸 ----------------
THUMB_BOX = 170     # 功能三卡片大图边长
ROW_BOX = 34        # 功能二明细行小图边长
HEAD_BOX = 56       # 功能二卡片头缩略图边长

# ---------------- 调度 ----------------
PUMP_INTERVAL_MS = 25    # 每拍间隔
PUMP_MAX_CALLS = 6       # 每拍最多执行几个回调（限流，让缩略图一行行填）
