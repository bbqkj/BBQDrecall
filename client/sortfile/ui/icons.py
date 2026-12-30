# -*- coding: utf-8 -*-
"""自绘小图标。

⚠️ 为什么不放进 `theme.py`：那边管**配色与 QSS**，这里管**几何形状**——
   改动的理由完全不同（换主题 vs 调图标形状），混一起迟早互相牵连。

图标一律用 `QPainter` 现画，不带资源文件：
  · 打包后也要能跑（不用 `resource` / 外部 png）；
  · 自绘能跟着主题色走，暗色/亮色不用各备一套。

DPR 说明：pixmap 按 2 倍像素画、再 `setDevicePixelRatio(2)`，
所以 QPainter 里用的是**逻辑坐标**（和 `size` 一致），在 HiDPI 屏上不糊。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap

from .theme import C


def _quad_pixmap(expand: bool, color: str, size: int = 16) -> QPixmap:
    """四角图标。

    · `expand=True`（进入全屏）：四个 **L 的拐角落在画面四角**，臂朝画面中心
      伸 —— 视觉上「往外撑」；
    · `expand=False`（还原）：拐角**收进中心一侧**、开口朝四角 —— 视觉上
      「往里收」。

    两态刻意画成「拐角位置互换」而不是简单平移：平移在小尺寸下几乎看不出
    差别（14px 时四段会糊成一个方框），用户就分不清当前点下去是放大还是还原。
    """
    pm = QPixmap(size * 2, size * 2)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.transparent)

    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    pen = QPen(QColor(color), 1.6)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)

    if expand:
        m, ln = size * 0.22, size * 0.22
    else:
        # 还原态：**同一个「四角」形体，整体缩到中部** —— 用户看到的是
        # 「图标变小了」，比另画一套形状更好懂。
        # （试过让拐角朝内，16px 下四组线会糊成一个方框，反而更像「全屏」。）
        # `ln` 特意取小于 `(size - 2m) / 2`，让四段之间留缝、别连成闭合方框。
        m, ln = size * 0.30, size * 0.13
    x0, x1 = m, size - m
    y0, y1 = m, size - m
    for cx, cy, sx, sy in ((x0, y0, 1, 1), (x1, y0, -1, 1),
                           (x0, y1, 1, -1), (x1, y1, -1, -1)):
        # 两态共用一套画法：拐角在外、臂朝中心伸
        p.drawLine(round(cx), round(cy), round(cx + sx * ln), round(cy))
        p.drawLine(round(cx), round(cy), round(cx), round(cy + sy * ln))
    p.end()
    return pm


def fullscreen_icon(on: bool, color: str = "", size: int = 16) -> QIcon:
    """「全屏 / 还原」图标。

    `on=False` → 角朝外 = **进入全屏**；`on=True` → 角朝内 = **还原**。
    颜色默认跟主题的辅助前景色（`fg2`）。
    """
    return QIcon(_quad_pixmap(expand=not on, color=color or C["fg2"], size=size))


__all__ = ["fullscreen_icon"]
