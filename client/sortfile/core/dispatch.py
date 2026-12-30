# -*- coding: utf-8 -*-
"""崩溃现场记录 + 主线程调度器。

旧版核心机制「后台线程 → 主线程」在这里重做成一个显式的 `UiQueue`：
  · 工作线程只投递，绝不碰界面
  · 主线程按固定节拍消费，每拍限流（让缩略图一行行填，而不是一下全亮）
"""
from __future__ import annotations

import queue
import sys
import threading
import time
import traceback
from typing import Callable

from PySide6.QtCore import QObject, QTimer, Signal

from .const import CRASH_LOG_MAX, CRASH_LOG_PATH, PUMP_INTERVAL_MS, PUMP_MAX_CALLS


# ============================================================
# 主线程调度器
# ============================================================
class UiQueue(QObject):
    """工作线程 → 主线程的唯一通道。

    · `log(msg)`：往日志区追加一行（不占每拍预算）
    · `post(fn)`：在主线程执行 fn
    """

    logged = Signal(str)          # 供日志面板订阅

    def __init__(self, parent=None):
        super().__init__(parent)
        self._q: queue.Queue = queue.Queue()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._pump)
        self._timer.start(PUMP_INTERVAL_MS)
        self._closing = False
        self.on_error: Callable[[str, str], None] | None = None

    # ---- 投递（线程安全）----
    def log(self, msg: str) -> None:
        self._q.put(("log", str(msg)))

    def post(self, fn: Callable[[], None]) -> None:
        self._q.put(("call", fn))

    # ---- 消费（只在主线程）----
    def _pump(self) -> None:
        if self._closing:
            return
        budget = PUMP_MAX_CALLS
        while budget > 0:
            try:
                kind, payload = self._q.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.logged.emit(payload)
                continue          # 日志不占预算
            try:
                payload()
            except Exception:
                text = traceback.format_exc()
                if self.on_error:
                    self.on_error("UI 回调出错", text)
            budget -= 1

    def schedule(self, delay_ms: int, fn: Callable[[], None]) -> None:
        """在主线程延迟执行（替代 tk 的 after）。"""
        QTimer.singleShot(max(0, int(delay_ms)), fn)

    def stop(self) -> None:
        self._closing = True
        self._timer.stop()


# ============================================================
# 崩溃记录
# ============================================================
class CrashLog:
    """把异常写到界面 + 落盘 + stderr，并复位卡死状态。"""

    def __init__(self):
        self._on_ui: Callable[[str], None] | None = None
        self._resetters: list[Callable[[], None]] = []
        self._lock = threading.Lock()

    def bind_ui(self, fn: Callable[[str], None]) -> None:
        """界面就绪后绑定：写日志区的回调。"""
        self._on_ui = fn

    def add_resetter(self, fn: Callable[[], None]) -> None:
        """注册「复位卡死状态」的回调（把 processing 置 False、按钮解禁等）。"""
        self._resetters.append(fn)

    def note(self, title: str, text: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        body = text if text.endswith("\n") else text + "\n"
        line = f"【{title}】{stamp}\n{body}"

        if self._on_ui:
            try:
                self._on_ui(line.rstrip())
            except Exception:
                pass

        with self._lock:
            try:
                if CRASH_LOG_PATH.exists() and CRASH_LOG_PATH.stat().st_size > CRASH_LOG_MAX:
                    CRASH_LOG_PATH.unlink()
                with open(CRASH_LOG_PATH, "a", encoding="utf-8") as f:
                    f.write(f"\n===== {stamp} · {title} =====\n{body}")
            except OSError:
                pass

        try:
            print(body, file=sys.stderr)
        except Exception:
            pass

        self._reset()

    def _reset(self) -> None:
        for fn in self._resetters:
            try:
                fn()
            except Exception:
                pass

    def warn_last(self) -> str | None:
        """启动时检查上次是否崩过。返回提示文案（无则 None）。"""
        try:
            if CRASH_LOG_PATH.exists() and CRASH_LOG_PATH.stat().st_size > 0:
                return f"上次运行留下崩溃记录：{CRASH_LOG_PATH}"
        except OSError:
            pass
        return None

    def clear(self) -> None:
        try:
            if CRASH_LOG_PATH.exists():
                CRASH_LOG_PATH.unlink()
        except OSError:
            pass

    # ---- 安装全局钩子 ----
    def install_hooks(self) -> None:
        threading.excepthook = self._thread_hook
        sys.excepthook = self._sys_hook

    def _thread_hook(self, args) -> None:
        text = "".join(traceback.format_exception(
            args.exc_type, args.exc_value, args.exc_traceback))
        self.note("后台线程出错", text)

    def _sys_hook(self, exc, val, tb) -> None:
        text = "".join(traceback.format_exception(exc, val, tb))
        self.note("未捕获异常", text)
