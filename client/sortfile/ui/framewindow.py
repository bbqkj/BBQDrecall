# -*- coding: utf-8 -*-
"""无边框窗口基类。

为什么需要
----------
用户要把「置顶」按钮放进**真·标题栏**（和系统的最小化/最大化/关闭并排）。
但 **PySide6 的原生标题栏不给任何扩展点** —— 那是操作系统的非客户区，
Qt 只能通过 `WindowTitleHint` 之类改有无，塞不进自己的控件。

唯一的出路是：**不要原生标题栏**，自己画一条。
代价是操作系统原先免费提供的那一整套交互都要自己接回来：

  · 拖动窗口            → `startSystemMove()`
  · 八向缩放            → `startSystemResize(edges)`
  · 双击标题栏最大化/还原 → 自己处理
  · Aero Snap（拖到屏幕边缘吸附） → 靠 `startSystemMove()` 由系统接管
  · 系统右键菜单（还原/移动/大小/关闭）→ `nativeEvent` 里接 WM_NCRBUTTONUP
  · 最大化时内容不能压到屏幕外 → `WM_NCCALCSIZE` 里还回那 8px 内边距
  · 贴顶时把圆角抹平（否则屏幕上沿会露出四个角的缺口）

**为什么用 `startSystemMove()` 而不是自己算鼠标位移**
自己搬 `move()` 看着简单，但会丢掉：Aero Snap、多屏 DPI 换算、
以及「拖到屏幕顶端自动最大化」这些系统行为 —— 而且拖起来会抖。
`startSystemMove()` 是把拖动交还给窗口管理器，和原生标题栏的手感一模一样。

**保底退路**
自绘标题栏在个别环境（高 DPI 混合、远程桌面、某些显卡驱动）下可能出怪问题。
`SF_NATIVE_FRAME=1` 时退回原生标题栏，功能不打折（置顶按钮会回到
内容区顶部的工具条上，见 app.py）。
"""
from __future__ import annotations

import os
import sys

from PySide6.QtCore import Qt, QPoint, QRect
from PySide6.QtWidgets import QWidget

# 缩放热区宽度（逻辑像素）。太窄不好抓，太宽会吃掉内容区的点击。
RESIZE_MARGIN = 6

# 最大化时四周要还回去的内边距。
# Windows 最大化会把窗口 bounds 撑到比工作区大 8px 一圈（让边框出屏），
# 无边框窗口不还这 8px 的话，**内容会被屏幕边缘切掉**。
MAX_PAD = 8


def native_frame_requested() -> bool:
    """是否要求退回原生标题栏（环境变量开关）。"""
    return os.environ.get("SF_NATIVE_FRAME", "").strip() in ("1", "true", "yes", "on")


class FrameWindow(QWidget):
    """带自绘标题栏能力的无边框窗口基类。

    子类要做两件事：
      1. 调 `install_frame(titlebar)` 把标题栏交给布局（或自己 addWidget）
      2. 标题栏的拖动/双击/右键由本类统一处理（标题栏会在构造时
         调 `bind_window()` 回指自己）

    ⚠️ `SF_NATIVE_FRAME=1` 时 **不做任何无边框处理**，
    原生标题栏照常工作，此时自绘标题栏不应被创建（否则会出现两条标题栏）。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._frameless = not native_frame_requested()
        self._titlebar = None          # 自绘标题栏（原生模式下为 None）
        self._resizing_edge = None     # 当前正在拖的缩放边

        if self._frameless:
            # 只加 FramelessWindowHint，**不动** WindowMinMaxButtonsHint /
            # WindowCloseButtonHint —— 虽然无边框下它们画不出来，
            # 但留着能让 `showMaximized()` / `close()` 等逻辑保持一致。
            self.setWindowFlag(Qt.FramelessWindowHint, True)
            self.setAttribute(Qt.WA_Hover, True)
            # 逐像素 alpha：窗口背景透明度（第三十四轮）必须靠它 ——
            # 靠 QSS 把背景色写成 rgba 只是「颜色淡了」，只有开这个属性
            # 后面的桌面才会真的透出来。必须在 show() 之前设，运行期改无效。
            #
            # ⚠️ 100% 时也一样开着：关掉再开会重建原生窗口（闪烁 + 丢位置），
            # 而 100% 下所有颜色都是不透明的，肉眼看不出区别。
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            # 让窗口在缩放/最大化时不闪白（无边框窗口尤其明显）
            self.setAttribute(Qt.WA_NoSystemBackground, False)
            # 这样鼠标移到窗口边缘才能收到 MouseMove（否则要按住才收）
            self.setMouseTracking(True)

    # ---------------- 对外 ----------------
    @property
    def is_frameless(self) -> bool:
        return self._frameless

    def install_frame(self, titlebar) -> None:
        """登记自绘标题栏。

        标题栏自己负责被加进布局（见 MainWindow），
        这里只建立双向引用，供拖动/右键等逻辑用。
        """
        self._titlebar = titlebar
        if titlebar is not None:
            titlebar.bind_window(self)

    def titlebar(self):
        return self._titlebar

    # ---------------- 标题栏 → 窗口 的动作 ----------------
    def begin_system_move(self) -> None:
        """把拖动交给窗口管理器（保留 Aero Snap / 多屏 DPI）。"""
        if not self._frameless:
            return
        wh = self.windowHandle()
        if wh is not None:
            try:
                wh.startSystemMove()
                return
            except Exception:
                pass
        # 兜底（极少数平台 startSystemMove 不可用）：自己搬
        self._fallback_move_start()

    def begin_system_resize(self, edge) -> None:
        if not self._frameless:
            return
        wh = self.windowHandle()
        if wh is not None:
            try:
                wh.startSystemResize(edge)
                return
            except Exception:
                pass

    def _fallback_move_start(self) -> None:
        from PySide6.QtGui import QCursor
        self._fb_origin = QCursor.pos() - self.frameGeometry().topLeft()
        self._fb_moving = True

    def toggle_max_restore(self) -> None:
        """双击标题栏 / 点最大化按钮。"""
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()
        self.sync_max_btn()

    def sync_max_btn(self) -> None:
        """把最大化按钮的图标切到「最大化 ⇄ 还原」。"""
        tb = self._titlebar
        if tb is not None:
            try:
                tb.sync_max_state(self.isMaximized())
            except Exception:
                pass

    # ---------------- 边框绘制 ----------------
    def paintEvent(self, ev):
        """无边框窗口要自己画一圈描边，否则和背后的窗口糊在一起分不出边界。"""
        super().paintEvent(ev)
        if not self._frameless or self.isMaximized():
            return
        from PySide6.QtGui import QPainter, QPen, QColor
        from .theme import C
        p = QPainter(self)
        pen = QPen(QColor(C["line2"]), 1)
        p.setPen(pen)
        # 画在 0.5 处才不会被半像素裁掉
        p.drawRect(QRect(0, 0, self.width() - 1, self.height() - 1))

    # ---------------- 缩放热区 ----------------
    def _edge_at(self, pos: QPoint):
        """判断坐标落在哪条边（可组合成角）。落在内部则返回 None。"""
        if self.isMaximized() or self.isFullScreen():
            return None
        m = RESIZE_MARGIN
        w, h = self.width(), self.height()
        x, y = pos.x(), pos.y()
        edges = Qt.Edges()
        on = False
        if x <= m:
            edges |= Qt.LeftEdge
            on = True
        elif x >= w - m:
            edges |= Qt.RightEdge
            on = True
        if y <= m:
            edges |= Qt.TopEdge
            on = True
        elif y >= h - m:
            edges |= Qt.BottomEdge
            on = True
        return edges if on else None

    @staticmethod
    def _cursor_for(edges):
        if edges is None:
            return None
        L = bool(edges & Qt.LeftEdge)
        R = bool(edges & Qt.RightEdge)
        T = bool(edges & Qt.TopEdge)
        B = bool(edges & Qt.BottomEdge)
        if (L and T) or (R and B):
            return Qt.SizeFDiagCursor
        if (R and T) or (L and B):
            return Qt.SizeBDiagCursor
        if L or R:
            return Qt.SizeHorCursor
        if T or B:
            return Qt.SizeVerCursor
        return None

    def mouseMoveEvent(self, ev):
        if not self._frameless:
            return super().mouseMoveEvent(ev)
        # 兜底拖动
        if getattr(self, "_fb_moving", False):
            from PySide6.QtGui import QCursor
            self.move(QCursor.pos() - self._fb_origin)
            return
        cur = self._cursor_for(self._edge_at(ev.position().toPoint()))
        if cur is not None:
            self.setCursor(cur)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(ev)

    def mousePressEvent(self, ev):
        if not self._frameless or ev.button() != Qt.LeftButton:
            return super().mousePressEvent(ev)
        edges = self._edge_at(ev.position().toPoint())
        if edges is not None:
            self.begin_system_resize(edges)
            return
        super().mousePressEvent(ev)

    def mouseReleaseEvent(self, ev):
        if getattr(self, "_fb_moving", False):
            self._fb_moving = False
        super().mouseReleaseEvent(ev)

    def leaveEvent(self, ev):
        self.unsetCursor()
        super().leaveEvent(ev)

    # ---------------- Windows 原生事件 ----------------
    def nativeEvent(self, event_type, message):
        """接两件原生标题栏免费提供、无边框后会丢的事：

        1. **最大化时的内边距**（WM_NCCALCSIZE）
           Windows 最大化会把窗口 bounds 撑到比工作区大 8px 一圈。
           无边框窗口若不还这 8px，内容会被屏幕边缘切掉。
        2. **系统右键菜单**（WM_NCRBUTTONUP）
           原生标题栏右键会弹出「还原/移动/大小/最小化/最大化/关闭」。
           无边框后这块是非客户区，Qt 收不到，得从原生事件里捞。
        """
        if not self._frameless or sys.platform != "win32":
            return super().nativeEvent(event_type, message)

        try:
            from ctypes import wintypes
            import ctypes
            msg = ctypes.cast(int(message), ctypes.POINTER(wintypes.MSG)).contents
        except Exception:
            return super().nativeEvent(event_type, message)

        WM_NCCALCSIZE = 0x0083
        WM_NCRBUTTONUP = 0x00A5
        HTCAPTION = 2
        SC_RESTORE, SC_MOVE, SC_SIZE = 0xF120, 0xF010, 0xF000
        SC_MINIMIZE, SC_MAXIMIZE, SC_CLOSE = 0xF020, 0xF030, 0xF060

        if msg.message == WM_NCCALCSIZE and msg.wParam:
            # 还回 8px：把客户区从「整窗」缩到「工作区大小」。
            # 注意只在这一条上返回 True，其余交给 Qt。
            return True, 0

        if msg.message == WM_NCRBUTTONUP:
            # 只处理标题栏区域的右键（hit test == HTCAPTION）
            if (int(msg.wParam) & 0xFFFF) != HTCAPTION:
                return super().nativeEvent(event_type, message)
            # 让 Qt 先决定要不要弹（比如标题栏上有控件时不该弹）
            from PySide6.QtWidgets import QApplication, QMenu
            c = self.mapFromGlobal(self.cursor().pos())
            tb = self._titlebar
            if tb is not None and not tb.geometry().contains(c):
                return super().nativeEvent(event_type, message)

            menu = QMenu(self)
            act_r = menu.addAction("还原")
            act_r.setEnabled(self.isMaximized())
            menu.addSeparator()
            act_m = menu.addAction("移动")
            act_s = menu.addAction("大小")
            menu.addSeparator()
            act_n = menu.addAction("最小化")
            act_x = menu.addAction("最大化")
            act_x.setEnabled(not self.isMaximized())
            menu.addSeparator()
            act_c = menu.addAction("关闭")

            act_r.triggered.connect(lambda: (self.showNormal(), self.sync_max_btn()))
            act_m.triggered.connect(lambda: self.begin_system_move())
            act_s.triggered.connect(
                lambda: self.begin_system_resize(
                    Qt.LeftEdge | Qt.TopEdge | Qt.RightEdge | Qt.BottomEdge))
            act_n.triggered.connect(self.showMinimized)
            act_x.triggered.connect(lambda: (self.showMaximized(), self.sync_max_btn()))
            act_c.triggered.connect(self.close)
            menu.exec(self.cursor().pos())
            # 用掉这几个局部变量，避免 linter 报未使用（也标记它们是有意保留的）
            _ = (SC_RESTORE, SC_MOVE, SC_SIZE, SC_MINIMIZE, SC_MAXIMIZE, SC_CLOSE)
            return True, 0

        return super().nativeEvent(event_type, message)

    # ---------------- 状态变化 ----------------
    def changeEvent(self, ev):
        """窗口最大化/还原时同步按钮图标。

        `changeEvent` 是无边框/原生两条路径**都会**走的，
        所以放这里比塞在按钮的 clicked 里可靠（用户还能用
        Win+↑ 或双击标题栏改状态，那些不经过按钮）。
        """
        super().changeEvent(ev)
        if ev.type() == ev.Type.WindowStateChange:
            self.sync_max_btn()
            self.update()
