# -*- coding: utf-8 -*-
"""Drecall 后端的「一键启动」小工具。

界面上「Drecall 地址」下面配一行启动脚本（默认同仓库的 backend/run.bat），
点「启动后端」就把它拉起来 —— 省得每次先去双击 bat 再回来刷。

三条设计原则：

  · **只认脚本文件，不认命令行**：.bat / .cmd / .exe / .ps1 都行，
    路径里的空格、中文一律按 argv 传，不用手写引号，也不会被 shell 拆错；
  · **等价于双击**：Windows 上 .bat/.cmd 走 `os.startfile`（ShellExecute），
    所以 bat 里的 `cd /d "%~dp0"` 照常生效，控制台窗口照常留着
    （想看日志、想停服务，直接关那个窗口就行）；
  · **不接管进程**：不记 pid、不管结束。我们只负责「拉起来」和「等它变可就绪」，
    所以 sortFile 关掉不会带走后端，后端挂了也不用在这里收拾。

注意别在 UI 线程里调 `wait_ready` —— 它最多会阻塞 `timeout` 秒。
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from . import api as A

# 可以拿来「启动」的脚本后缀
STARTABLE_EXT = {".bat", ".cmd", ".exe", ".com", ".ps1"}

# 等后端就绪的默认上限（秒）：首次启动要加载模型，给得宽一点
WAIT_SECONDS = 45.0
POLL_INTERVAL = 0.7


def clean_path(text: str) -> str:
    """把用户可能带进来的引号/空格清掉，返回可直接用的路径串。"""
    s = (text or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    return s


def startable(path: str | Path) -> bool:
    """这个路径现在能不能点「启动」：存在 + 后缀认得。"""
    p = Path(clean_path(str(path)))
    if not p.is_file():
        return False
    return p.suffix.lower() in STARTABLE_EXT


def argv_of(path: str | Path) -> list[str] | None:
    """拼出启动用的 argv。

    返回 None 表示「别用 Popen，走 ShellExecute（os.startfile）」——
    .bat/.cmd 在自己的 cmd 窗口里跑，这样和用户双击完全一致。
    """
    p = Path(clean_path(str(path)))
    ext = p.suffix.lower()
    if ext in (".bat", ".cmd"):
        return None
    if ext == ".ps1":
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(p)]
    return [str(p)]


def _spawn(path: Path, argv: list[str] | None) -> None:
    """真正拉起进程（测试里会被换掉）。"""
    cwd = str(path.parent)
    if argv is None:
        # Windows：ShellExecute，等价双击；macOS/Linux 兜底用 Popen
        if os.name == "nt" and hasattr(os, "startfile"):
            os.startfile(str(path))                     # type: ignore[attr-defined]
            return
        argv = [str(path)]
    subprocess.Popen(argv, cwd=cwd, close_fds=True)


def launch(script: str | Path, spawn=None) -> tuple[bool, str]:
    """拉起后端启动脚本。返回 (成功?, 给用户看的一句话)。

    `spawn` 只为测试留的口子，签名 `spawn(Path, argv|None)`。
    """
    p = Path(clean_path(str(script)))
    if not str(p) or str(p) == ".":
        return False, "还没配置启动脚本 —— 点「选择…」挑 Drecall 的 run.bat"
    if not p.exists():
        return False, f"启动脚本不存在：{p}"
    if not p.is_file():
        return False, f"这不是文件：{p}"
    if p.suffix.lower() not in STARTABLE_EXT:
        return False, (f"认不出这个后缀：{p.suffix or '（无后缀）'} —— "
                       f"支持 {' / '.join(sorted(STARTABLE_EXT))}")
    argv = argv_of(p)
    try:
        (spawn or _spawn)(p, argv)
    except OSError as e:
        return False, f"启动失败：{e}"
    except Exception as e:                                  # noqa: BLE001
        return False, f"启动失败：{e}"
    return True, f"已拉起 {p.name}"


def api_ready(url: str, timeout: float = 1.2) -> bool:
    """后端现在能不能应答（读一次 /api/stats 就算）。"""
    try:
        A.api_stats(url, timeout=timeout)
        return True
    except Exception:                                       # noqa: BLE001
        return False


def wait_ready(url: str, timeout: float = WAIT_SECONDS,
               interval: float = POLL_INTERVAL,
               should_stop=None) -> bool:
    """轮询到后端可应答，或超时。`should_stop()` 返回 True 时提前放弃。"""
    deadline = time.time() + max(0.0, timeout)
    while True:
        if should_stop is not None and should_stop():
            return False
        if api_ready(url):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(interval)
