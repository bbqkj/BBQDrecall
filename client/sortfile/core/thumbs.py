# -*- coding: utf-8 -*-
"""缩略图引擎。

职责：把「拉图」这件事彻底挪出主线程。
  · 主线程只管 `request(keys, box)` 和从 `cached(key)` 取图；
  · 工作线程负责真正解码 / 走后端 /api/thumb/{fid}；
  · 一批做完 emit 一次 batch 信号，主线程转成 viewport().update()。

两条硬规则（都是踩过的坑）：
  1. 不能「队列一空线程就退」——主线程两次 request 之间有天然空档，
     线程提前退出会导致后续队列永远没人消费，表现为「只画了前十几张」。
     改成空闲超过 IDLE_MS 才退。
  2. 关窗时先 `shutdown()` 置 _running=False，工作线程 emit 前必须再判一次，
     否则会撞上 `RuntimeError: Internal C++ object already deleted`。
"""
from __future__ import annotations

import time
from typing import Callable

from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap

# 优先本地解码的任务最多一次取多少字节；太大容易卡住工作线程
BATCH = 12
IDLE_MS = 400


class ThumbEngine(QObject):
    """后台缩略图引擎。

    `loader(key, box) -> QPixmap | None` 由上层注入：
      · 生产：按 key 里的 fid 走 /api/thumb/{fid}，失败则本地 _decode_local
      · 演示：`sim_render`（纯色块 + 文件名）
    返回 None 表示这一张拿不到，主线程会画占位框。
    """

    batch = Signal(int, list)          # (generation, [(key, QPixmap)])

    def __init__(self, loader: Callable[[str, int], QPixmap | None] | None = None,
                 parent=None):
        super().__init__(parent)
        self._loader = loader or sim_render
        self._cache: dict[str, QPixmap] = {}
        self._gen = 0
        self._queue: list[tuple[str, int]] = []
        self._thread: QThread | None = None
        self._running = True
        self._miss: set[str] = set()   # 明确失败的 key，别反复重试
        self._done = 0                 # 造图计数（给日志用）

    # ---------------- 主线程接口 ----------------
    def cached(self, key: str) -> QPixmap | None:
        return self._cache.get(key)

    def count(self) -> int:
        return len(self._cache)

    def stats(self) -> tuple[int, int]:
        return self._done, len(self._miss)

    def set_loader(self, loader: Callable[[str, int], QPixmap | None]) -> None:
        self._loader = loader

    def request(self, keys: list[str], box: int, gen: int = 0) -> None:
        """把 key 排队。已在缓存或已确认失败的会被跳过。"""
        if not self._running:
            return
        todo = [(k, box) for k in dict.fromkeys(keys)
                if k and k not in self._cache and k not in self._miss]
        if not todo:
            return
        self._queue.extend(todo)
        self._gen = gen
        self._ensure_thread()

    def clear(self) -> None:
        self._cache.clear()
        self._miss.clear()
        self._queue.clear()

    # ---------------- 线程管理 ----------------
    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.isRunning():
            return
        if not self._running:
            return
        eng = self

        class _Worker(QThread):
            def run(self):
                idle = 0
                while eng._running and idle < IDLE_MS:
                    q = eng._queue
                    if not q:
                        self.msleep(20)
                        idle += 20
                        continue
                    idle = 0
                    chunk, eng._queue = q[:BATCH], q[BATCH:]
                    out = []
                    for key, box in chunk:
                        if not eng._running:
                            return
                        try:
                            pm = eng._loader(key, box)
                        except Exception:
                            pm = None
                        if pm is None or pm.isNull():
                            eng._miss.add(key)
                            continue
                        eng._cache[key] = pm
                        eng._done += 1
                        out.append((key, pm))
                    if not eng._running:
                        return
                    if out:
                        try:
                            eng.batch.emit(eng._gen, out)
                        except RuntimeError:
                            return
                    self.msleep(4)

        self._thread = _Worker()
        self._thread.start()

    def shutdown(self) -> None:
        """关窗前必须调。置停 + 等线程收尾，避免析构后仍 emit。"""
        self._running = False
        th = self._thread
        if th is not None and th.isRunning():
            th.wait(2500)
        self._thread = None
        self._queue.clear()


# ============================================================
# 默认 loader：演示用的确定性色块
# ============================================================
def sim_render(key: str, box: int) -> QPixmap:
    """按 key 哈希出稳定颜色。没接后端时用它，保证界面有东西看。"""
    h = abs(hash(key)) % 360
    pm = QPixmap(box, box)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    val = 96 + (h % 60)              # 96..155，明度方差够大 → 每张都不一样
    p.setBrush(QColor.fromHsv(h, 82, val))
    p.setPen(QPen(QColor(255, 255, 255, 26), 1))
    r = box - 1
    rad = max(3, box // 7)
    p.drawRoundedRect(0, 0, r, r, rad, rad)
    if box >= 40:
        p.setPen(QColor(232, 230, 224, 215))
        f = QFont("Consolas")
        f.setPixelSize(max(9, int(box * 0.12)))
        p.setFont(f)
        p.drawText(pm.rect(), Qt.AlignCenter, key.rsplit("/", 1)[-1][:14])
    p.end()
    return pm


def decode_bytes(raw: bytes, box: int) -> QPixmap | None:
    """把后端返回的字节解成 QPixmap。

    注意：QPixmap 只能在 GUI 线程创建，所以这里产出 QImage 更安全，
    但 QImage 构造本身是线程安全的 —— 由调用方决定用哪个。
    本函数返回 QImage（可跨线程），UI 层再用 QPixmap.fromImage 转换。
    """
    from PySide6.QtGui import QImage
    img = QImage()
    if not img.loadFromData(raw):
        return None
    if img.width() > box or img.height() > box:
        img = img.scaled(box, box, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    return img
