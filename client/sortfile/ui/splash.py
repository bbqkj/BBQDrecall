# -*- coding: utf-8 -*-
"""启动加载动画（splash）。

为什么需要
----------
六个功能页是同步构造的（`build_pages` 实测约 1.5~2s）。旧版在这段时间里
什么都不显示，用户只看到窗口迟迟不出现、甚至误以为弹了一堆小窗口 —— 体验很差。

这里给一个**独立的无边框启动画面**：
  · 窗口一建好就立刻 show（远早于主窗口）
  · 画一个自绘的旋转弧线 + 进度条 + 当前阶段文案
  · 主窗口就绪后再淡出，平滑过渡（`fade_out`）

原则：**绝不在主线程里 sleep**。所有动画靠 QTimer 驱动，构建过程用
`processEvents()` 空隙抽帧，保证弧线是转的、不是卡死的。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, QRectF
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

from .theme import C, FS_BODY, FS_H1, FS_SMALL


class LoadingSplash(QWidget):
    """无边框启动画面：品牌 + 旋转弧 + 进度条 + 阶段文案。

    用法::

        splash = LoadingSplash()
        splash.show()
        QApplication.processEvents()

        splash.stage("正在装配功能页…", 0.35)
        win = MainWindow(...)
        ...
        splash.stage("准备就绪", 1.0)
        splash.finish(win)      # 淡出并显示主窗口

    任何一步都不阻塞事件循环，弧线始终在转。
    """

    W = 420
    H = 220
    ARC_SIZE = 46

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Splash")
        self.setWindowFlags(
            Qt.SplashScreen | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedSize(self.W, self.H)

        self._angle = 0
        self._progress = 0.0
        self._status = "正在启动…"
        self._closing = False

        # 自绘动画节拍：约 60fps，只更新角度与进度，极轻
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

        self._center_on_screen()

    # ---- 屏幕居中 ----
    def _center_on_screen(self) -> None:
        scr = QApplication.primaryScreen()
        if scr is None:
            return
        g = scr.availableGeometry()
        self.move(g.center().x() - self.W // 2,
                  g.center().y() - self.H // 2)

    # ---- 对外接口 ----
    def stage(self, text: str, progress: float | None = None) -> None:
        """更新阶段文案 / 进度（0~1）。会即时抽一帧，让用户马上看到。"""
        self._status = text
        if progress is not None:
            self._progress = max(0.0, min(1.0, float(progress)))
        QApplication.processEvents()
        self.update()

    def finish(self, window, fade_ms: int = 260) -> None:
        """淡出 splash 并显示主窗口。

        先 show 主窗口再淡出，避免出现「主窗口还没出来、splash 已经没了」
        的空档闪烁。
        """
        if self._closing:
            return
        self._closing = True
        self._timer.stop()

        window.show()
        window.raise_()
        window.activateWindow()

        # 淡出用窗口透明度，结束后自毁；主窗口此时已可见，无空档
        step = max(1, int(fade_ms // 16))
        self._fade_step = 0.0
        self._fade_inc = 1.0 / step
        self._fade_timer = QTimer(self)
        self._fade_timer.setInterval(16)
        self._fade_timer.timeout.connect(self._fade_tick)
        self._fade_timer.start()

    def _fade_tick(self) -> None:
        self._fade_step += self._fade_inc
        if self._fade_step >= 1.0:
            self._fade_timer.stop()
            self.hide()
            self.close()
            self.deleteLater()
            # 释放模块级引用，避免持有一个已 deleteLater 的对象
            global _ACTIVE
            if _ACTIVE is self:
                _ACTIVE = None
            return
        self.setWindowOpacity(1.0 - self._fade_step)

    # ---- 动画 ----
    def _tick(self) -> None:
        self._angle = (self._angle + 9) % 360
        self.update()

    # ---- 绘制 ----
    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        # 圆角底 + 细描边（沿用暗色设计系统的卡片色）
        p.setPen(QPen(QColor(C["line2"]), 1))
        p.setBrush(QColor(C["card"]))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.W - 1, self.H - 1), 14, 14)

        # ---- 旋转弧 ----
        cx, cy = self.W / 2, 78.0
        r = self.ARC_SIZE / 2
        rect = QRectF(cx - r, cy - r, self.ARC_SIZE, self.ARC_SIZE)
        # 底环（弱）
        pen = QPen(QColor(C["line2"]), 4)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        p.drawArc(rect, 0, 360 * 16)
        # 进度弧（主色，随角度旋转）
        pen = QPen(QColor(C["accent"]), 4)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        p.drawArc(rect, int(-self._angle * 16), int(270 * 16))

        # ---- 品牌 ----
        p.setPen(QColor(C["fg"]))
        f = QFont("Microsoft YaHei UI", 15)
        f.setBold(True)
        p.setFont(f)
        p.drawText(QRectF(0, 108, self.W, 30), Qt.AlignHCenter, "sortFile")

        # ---- 阶段文案 ----
        p.setPen(QColor(C["fg2"]))
        p.setFont(QFont("Microsoft YaHei UI", FS_SMALL))
        p.drawText(QRectF(0, 140, self.W, 24), Qt.AlignHCenter, self._status)

        # ---- 进度条底 ----
        bar_x, bar_w, bar_h = 48.0, self.W - 96.0, 6.0
        bar_y = 174.0
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(C["sunken"]))
        p.drawRoundedRect(QRectF(bar_x, bar_y, bar_w, bar_h), 3, 3)
        # ---- 进度条填充 ----
        fill = bar_w * self._progress
        if fill > 0:
            p.setBrush(QColor(C["accent"]))
            p.drawRoundedRect(QRectF(bar_x, bar_y, fill, bar_h), 3, 3)


# 保持一个引用，防止未被父级接管时被 GC
_ACTIVE: LoadingSplash | None = None


def show_splash() -> LoadingSplash:
    """创建并显示启动画面（返回实例，调用方负责 finish）。"""
    global _ACTIVE
    _ACTIVE = LoadingSplash()
    _ACTIVE.show()
    QApplication.processEvents()
    return _ACTIVE
