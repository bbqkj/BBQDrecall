# -*- coding: utf-8 -*-
"""自绘标题栏。

为什么要有这个文件
------------------
用户要把「置顶」放进**真标题栏**（和系统的最小化/最大化/关闭并排）。
但 PySide6 的原生标题栏是操作系统的非客户区，**没有任何扩展点** ——
只能放弃原生标题栏、自己画一条（见 `framewindow.py` 里的原因说明）。

这个文件负责「画」和「点」，窗口行为（拖动/缩放/最大化）在 FrameWindow。

布局（照用户给的参考图）
------------------------
    [📌] [logo] sortFile   资源整理工作台   ffmpeg 就绪      ...        [📌] [—] [□] [×]
     ↑                                                                    ↑
     用户在参考图里把置顶放在**最左**    ← 右侧是窗口控制钮组

图标全部 `QPainter` 现画
------------------------
不依赖字体（`Segoe MDL2` 在精简版系统上可能缺字变方块）、
不依赖图片资源（免去打包路径问题），而且能跟着主题色走。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QRectF, QSize, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtCore import QPointF
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QPushButton, QSizePolicy,
                               QSlider, QWidget)

from .theme import (ALPHA_DEFAULT, ALPHA_MAX, ALPHA_MIN, C, FS_BODY, FS_SMALL,
                    SP_M, SP_S, cq)

TITLEBAR_H = 38          # 标题栏高度（贴齐 Windows 常见的 32~40 区间）
BTN_W = 44               # 窗口控制钮宽度（贴齐 Windows 的标准 45px 观感）
ALPHA_SLIDER_W = 88      # 透明度滑块宽度（再窄就摸不准 30~100 这 70 个档）


# ============================================================
# 自绘图标
# ============================================================
def _draw_pin(p: QPainter, r: QRectF, color: QColor, filled: bool) -> None:
    """图钉（竖直向下）。`filled=True` 画实心（= 已置顶）。

    形状照 Windows 那条「置顶」图标的观感：**上宽下窄的蘑菇形帽 + 细针**。
    第一版画成了「梯形 + 横杆」，放大看像个漏斗，不像图钉 —— 这次改成
    圆弧帽顶，一眼能认出。
    """
    w, h = r.width(), r.height()
    cx = r.center().x()
    # 针帽要够宽才认得出是「图钉」而不是「针」——第一版 0.42 太窄，
    # 放大后像个问号。0.62 接近经典图钉的比例。
    pin_w = w * 0.62
    neck = r.top() + h * 0.56  # 帽子底部 = 针的起点

    path = QPainterPath()
    # 帽：上边圆角，左右两侧略外扩后收窄到 neck
    path.moveTo(cx - pin_w / 2, r.top() + h * 0.24)
    path.quadTo(cx - pin_w / 2, r.top() + h * 0.04,
                cx, r.top() + h * 0.04)
    path.quadTo(cx + pin_w / 2, r.top() + h * 0.04,
                cx + pin_w / 2, r.top() + h * 0.24)
    path.lineTo(cx + pin_w * 0.26, neck)
    path.lineTo(cx - pin_w * 0.26, neck)
    path.closeSubpath()

    if filled:
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawPath(path)
        # 针：实心时画粗一点，强调「钉住了」
        p.drawRect(QRectF(cx - w * 0.085, neck, w * 0.17, h * 0.36))
    else:
        pen = QPen(color, max(1.0, h * 0.10))
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)
        p.drawLine(QPointF(cx, neck), QPointF(cx, r.top() + h * 0.92))


def _draw_gear(p: QPainter, r: QRectF, color: QColor) -> None:
    """齿轮（设置）。中心圆环 + 8 根短齿。

    不画"真齿轮"的复杂轮廓：标题栏里只有 15px，齿画细了糊成一团，
    画成「圆环 + 均匀短齿」反而一眼认得出是设置。
    """
    import math
    c = r.center()
    rad = min(r.width(), r.height()) / 2
    inner = rad * 0.52
    pen = QPen(color, max(1.4, rad * 0.30))
    pen.setCapStyle(Qt.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    p.drawEllipse(c, inner, inner)
    for i in range(8):
        a = math.radians(i * 45.0)
        x1 = c.x() + math.cos(a) * (inner + rad * 0.22)
        y1 = c.y() + math.sin(a) * (inner + rad * 0.22)
        x2 = c.x() + math.cos(a) * (rad * 0.98)
        y2 = c.y() + math.sin(a) * (rad * 0.98)
        p.drawLine(QPointF(x1, y1), QPointF(x2, y2))


def _draw_min(p: QPainter, r: QRectF, color: QColor) -> None:
    """最小化：一条横线。"""
    pen = QPen(color, max(1.0, r.height() * 0.09))
    p.setPen(pen)
    y = r.center().y()
    p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))


def _draw_max(p: QPainter, r: QRectF, color: QColor) -> None:
    """最大化：一个空心方框。"""
    pen = QPen(color, max(1.0, r.height() * 0.09))
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    s = min(r.width(), r.height())
    box = QRectF(0, 0, s, s)
    box.moveCenter(r.center())
    p.drawRect(box.adjusted(0.5, 0.5, -0.5, -0.5))


def _draw_restore(p: QPainter, r: QRectF, color: QColor) -> None:
    """还原：两个错位的空心方框（后框露出右上角）。"""
    pen = QPen(color, max(1.0, r.height() * 0.09))
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    s = min(r.width(), r.height()) * 0.78
    back = QRectF(0, 0, s, s)
    back.moveCenter(r.center())
    back.translate(s * 0.22, -s * 0.22)
    front = QRectF(0, 0, s, s)
    front.moveCenter(r.center())
    front.translate(-s * 0.14, s * 0.14)
    p.drawRect(back.adjusted(0.5, 0.5, -0.5, -0.5))
    p.drawRect(front.adjusted(0.5, 0.5, -0.5, -0.5))


def _draw_close(p: QPainter, r: QRectF, color: QColor) -> None:
    """关闭：一个 ×。"""
    pen = QPen(color, max(1.0, r.height() * 0.09))
    p.setPen(pen)
    p.drawLine(r.topLeft(), r.bottomRight())
    p.drawLine(r.topRight(), r.bottomLeft())


def _draw_collapse(p: QPainter, r: QRectF, color: QColor) -> None:
    """收起内容：向上的尖角（⌃），暗示「内容往上折叠进标题栏」。"""
    pen = QPen(color, max(1.5, r.height() * 0.16))
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    cx, cy = r.center().x(), r.center().y()
    w, h = r.width() * 0.42, r.height() * 0.30
    p.drawPolyline([QPointF(cx - w, cy + h * 0.5),
                    QPointF(cx, cy - h * 0.5),
                    QPointF(cx + w, cy + h * 0.5)])


def _draw_expand(p: QPainter, r: QRectF, color: QColor) -> None:
    """展开内容：向下的尖角（⌄），暗示「内容从标题栏往下展开」。"""
    pen = QPen(color, max(1.5, r.height() * 0.16))
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    cx, cy = r.center().x(), r.center().y()
    w, h = r.width() * 0.42, r.height() * 0.30
    p.drawPolyline([QPointF(cx - w, cy - h * 0.5),
                    QPointF(cx, cy + h * 0.5),
                    QPointF(cx + w, cy - h * 0.5)])


ICONS = {
    "gear": _draw_gear,
    "min": _draw_min,
    "max": _draw_max,
    "restore": _draw_restore,
    "close": _draw_close,
    "collapse": _draw_collapse,
    "expand": _draw_expand,
}


# ============================================================
# 控制钮
# ============================================================
class TitleButton(QPushButton):
    """标题栏上的一个自绘图标按钮。

    为什么不用 QPushButton + setIcon：
      · 图标要**跟随主题色**，还要在 hover / checked 时变色，
        setIcon 只能整张图替换（要预生成 N 个状态 × N 种颜色）。
      · QPainter 现画的线条比位图缩放锐利，高 DPI 下不糊。
    """

    def __init__(self, kind: str, danger: bool = False, checkable: bool = False,
                 parent=None):
        super().__init__(parent)
        self.kind = kind
        self._danger = danger          # 关闭钮：hover 时红底白字（贴齐系统观感）
        self._icon_r = QRectF()
        self.setFixedHeight(TITLEBAR_H)
        self.setFixedWidth(BTN_W if kind != "pin" else TITLEBAR_H)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)    # 别抢焦点，否则点完按钮标题栏会有虚线框
        self.setCheckable(checkable)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        # 图标区域大小（留出内边距，避免图标顶到按钮边缘）
        # 图钉给得比其他大：它的形状细长，同样边长下视觉重量最轻，
        # 不放大在标题栏里几乎看不见（第一版 15px 就是这个下场）。
        self._icon_size = (17.0 if kind == "pin" else
                           14.0 if kind == "gear" else
                           12.0 if kind in ("collapse", "expand") else 10.0)

    def set_icon_kind(self, kind: str) -> None:
        self.kind = kind
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(self.width(), TITLEBAR_H)

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = self.rect()

        # ---- 底：hover / checked 时给色块 ----
        hovered = self.underMouse()
        checked = self.isChecked()
        if hovered:
            bg = QColor(C["danger"]) if self._danger else QColor(C["hover"])
            p.fillRect(r, bg)
        elif checked:
            p.fillRect(r, cq("accent_soft"))

        # ---- 图标颜色 ----
        if hovered and self._danger:
            fg = QColor("#FFFFFF")
        elif checked:
            fg = QColor(C["accent"])
        else:
            fg = QColor(C["fg"]) if hovered else QColor(C["fg2"])

        # ---- 画图标 ----
        s = self._icon_size
        box = QRectF(0, 0, s, s)
        box.moveCenter(QRectF(r).center())
        if self.kind == "pin":
            _draw_pin(p, box, fg, filled=checked)
        else:
            ICONS[self.kind](p, box, fg)

    def enterEvent(self, ev):
        self.update()
        super().enterEvent(ev)

    def leaveEvent(self, ev):
        self.update()
        super().leaveEvent(ev)


class TitleActionButton(QPushButton):
    """标题栏上的**文字**动作按钮（「建立索引」「清空回收站」这类）。

    和 `TitleButton` 的区别：那个是固定宽度的图标钮（窗口控制），
    这个宽度随文字走、高度贴满标题栏，hover 时给一层浅底。
    """

    def __init__(self, text: str, tip: str = "", parent=None):
        super().__init__(text, parent)
        self.setObjectName("TitleAction")
        self.setFixedHeight(TITLEBAR_H)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)      # 别抢焦点，否则点完会有虚线框
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        if tip:
            self.setToolTip(tip)


class TitleLogo(QWidget):
    """标题栏左侧的小 logo。

    画一个圆角方块 + 内部三条递短的横线（呼应「整理文件/层级」的意象），
    比放个字母更像产品标识，也避免中文字体差异。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(18, 18)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(0, 0, 18, 18)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(C["accent"]))
        p.drawRoundedRect(r, 5, 5)
        # 三条横线：从长到短，暗示「排序 / 收敛」
        p.setPen(QPen(QColor("#FFFFFF"), 1.6))
        for i, frac in enumerate((0.62, 0.44, 0.26)):
            y = 5.4 + i * 3.6
            p.drawLine(QPointF(5.0, y), QPointF(5.0 + 8.0 * frac, y))


class TitleBar(QWidget):
    """自绘标题栏。

    左侧：置顶图钉（用户要求放最左） + logo + 应用名 + 副标题 + 状态标签
    右侧：最小化 / 最大化(还原) / 关闭
    中间：可拖动的空白（拖动交给 FrameWindow.startSystemMove）

    对外信号 / 方法：
      · `topmost_toggled(bool)`  —— 置顶按钮被点
      · `set_status(text)`        —— 更新右侧状态标签（如「ffmpeg 就绪」）
      · `bind_window(win)`        —— 由 FrameWindow 调用，双向回指
      · `sync_topmost(bool)`      —— 外部改置顶后同步按钮（不触发信号）
      · `sync_max_state(bool)`    —— 同步最大化/还原图标
    """

    topmost_toggled = Signal(bool)
    settings_clicked = Signal()          # 点齿轮：打开「标题栏设置」
    alpha_changed = Signal(int)          # 拖透明度滑块（30~100）
    collapse_clicked = Signal()          # 点收起/展开：由 MainWindow 改状态

    def __init__(self, app_name: str = "sortFile",
                 subtitle: str = "资源整理工作台", parent=None):
        super().__init__(parent)
        self.setObjectName("TitleBar")
        self.setFixedHeight(TITLEBAR_H)
        self._win = None
        self._drag_armed = False

        lay = QHBoxLayout(self)
        # 左右边距都给上：图钉**不要**贴死窗口左边缘（第一版贴死了，
        # 截图里看着像粘在边框上）；右侧也要留，否则关闭钮的 hover 色块
        # 会顶到窗口圆角外，和边框糊在一起。
        lay.setContentsMargins(SP_S, 0, SP_S, 0)
        lay.setSpacing(0)

        # ---- 置顶（最左，贴齐参考图）----
        self.btn_pin = TitleButton("pin", checkable=True)
        self.btn_pin.setToolTip("把窗口固定在最上层（状态会记住）")
        self.btn_pin.toggled.connect(self._on_pin)
        lay.addWidget(self.btn_pin)

        # logo：圆角方块 + 三条递短横线（代替窗口图标）
        self.lbl_logo = TitleLogo()
        lay.addSpacing(SP_M)
        lay.addWidget(self.lbl_logo)
        lay.addSpacing(SP_S)

        self.lbl_name = QLabel(app_name)
        self.lbl_name.setObjectName("TitleAppName")
        lay.addWidget(self.lbl_name)

        if subtitle:
            lay.addSpacing(SP_M)
            self.lbl_sub = QLabel(subtitle)
            self.lbl_sub.setObjectName("TitleSub")
            lay.addWidget(self.lbl_sub)
        else:
            self.lbl_sub = None

        # 状态标签（参考图里的绿色「ffmpeg 就绪」）
        self.lbl_status = QLabel("")
        self.lbl_status.setObjectName("TitleStatus")
        self.lbl_status.setVisible(False)
        lay.addSpacing(SP_M)
        lay.addWidget(self.lbl_status)

        lay.addStretch(1)          # 中间整块空白 = 可拖动区

        # ---- 自定义动作按钮（右侧、窗口控制钮左边）----
        # 顺序：…动作… [齿轮] [—] [□] [×]
        # 放在右侧的原因：左侧是品牌 + 状态，插进去会把「sortFile 资源整理工作台」
        # 挤得没地方；右侧本来就是操作区。
        self._actions: dict[str, TitleActionButton] = {}
        self._action_order: list[str] = []

        self.btn_gear = TitleButton("gear")
        self.btn_gear.setToolTip("设置：标题栏显示哪些快捷按钮 / 恢复默认窗口大小")
        self.btn_gear.clicked.connect(self.settings_clicked.emit)

        # ---- 窗口透明度滑块（第三十四轮）----
        # 放在右侧按钮组的**最左边**：右手边本来就是一排「和窗口有关」的操作，
        # 塞到左边会把「sortFile 资源整理工作台」挤得没地方。
        # 注意顺序：先 add 滑块，动作按钮（add_action）之后插在齿轮位置，
        # 于是排成 [stretch][滑块][动作…][齿轮][—][□][×]。
        self.sld_alpha = QSlider(Qt.Horizontal)
        self.sld_alpha.setObjectName("AlphaSlider")
        self.sld_alpha.setRange(ALPHA_MIN, ALPHA_MAX)
        self.sld_alpha.setValue(ALPHA_DEFAULT)
        self.sld_alpha.setSingleStep(5)
        self.sld_alpha.setPageStep(10)
        self.sld_alpha.setFixedWidth(ALPHA_SLIDER_W)
        self.sld_alpha.setCursor(Qt.PointingHandCursor)
        self.sld_alpha.setToolTip("窗口透明度 100%")
        self.sld_alpha.valueChanged.connect(self._on_alpha)
        lay.addWidget(self.sld_alpha)
        lay.addSpacing(SP_S)

        # ---- 窗口控制钮 ----
        lay.addWidget(self.btn_gear)

        # 收起 / 展开（第三十五轮）：放在齿轮右边、最小化左边。
        # 这是「和窗口形态有关」的一组，和最小化/最大化挨着最顺手；
        # 也避开 add_action() 插在齿轮左边的那段逻辑，不会被挤乱。
        self.btn_collapse = TitleButton("collapse")
        self.btn_collapse.setToolTip("收起内容，只留标题栏（再点一次展开）")
        self.btn_collapse.clicked.connect(self.collapse_clicked.emit)
        lay.addWidget(self.btn_collapse)

        self.btn_min = TitleButton("min")
        self.btn_min.setToolTip("最小化")
        self.btn_min.clicked.connect(self._on_min)
        lay.addWidget(self.btn_min)

        self.btn_max = TitleButton("max")
        self.btn_max.setToolTip("最大化")
        self.btn_max.clicked.connect(self._on_max)
        lay.addWidget(self.btn_max)

        self.btn_close = TitleButton("close", danger=True)
        self.btn_close.setToolTip("关闭")
        self.btn_close.clicked.connect(self._on_close)
        lay.addWidget(self.btn_close)

    # ---------------- 自定义动作按钮 ----------------
    def add_action(self, key: str, text: str, tip: str = "", slot=None) -> None:
        """注册一个动作按钮（默认隐藏，由 `set_actions` 决定显不显示）。"""
        if key in self._actions:
            return
        b = TitleActionButton(text, tip)
        if slot is not None:
            b.clicked.connect(lambda _c=False: slot())
        # 插在齿轮**左边**：动作按钮按注册顺序从右往左排会反，所以先 add 到
        # 齿轮的位置再让它保持顺序 —— 用 insertWidget 显式指定索引最稳。
        idx = self.layout().indexOf(self.btn_gear)
        self.layout().insertWidget(idx, b)
        self._actions[key] = b
        self._action_order.append(key)
        b.setVisible(False)

    def add_action_map(self, items) -> None:
        """一次注册多个动作：[(key, 文本, 提示, 槽函数), ...]。"""
        for key, text, tip, slot in items:
            self.add_action(key, text, tip, slot)

    def set_actions(self, keys) -> None:
        """只显示给定的这些动作（其余隐藏）。顺序 = 注册顺序。"""
        want = [k for k in self._action_order if k in set(keys or ())]
        for k, b in self._actions.items():
            b.setVisible(k in want)

    def action_button(self, key: str):
        return self._actions.get(key)

    # ---------------- 与窗口接起来 ----------------
    def bind_window(self, win) -> None:
        self._win = win

    # ---------------- 按钮动作 ----------------
    def _on_min(self) -> None:
        if self._win is not None:
            self._win.showMinimized()

    def _on_max(self) -> None:
        if self._win is not None:
            self._win.toggle_max_restore()

    def _on_close(self) -> None:
        if self._win is not None:
            self._win.close()

    def _on_pin(self, on: bool) -> None:
        """只转发信号，**不自己改窗口 flag**。

        为什么不在标题栏里直接 `setWindowFlag`：
        置顶状态同时被 prefs 绑定、被 MainWindow.set_topmost 管理，
        标题栏自己再改一遍会变成三处互写。这里只负责「用户点了」，
        真正的状态变更统一走 MainWindow（唯一入口）。
        """
        self.topmost_toggled.emit(bool(on))

    # ---------------- 外部同步（唯一真相是窗口）----------------
    def sync_topmost(self, on: bool) -> None:
        """外部（prefs / 代码）改了置顶后，把按钮对齐过去。

        ⚠️ `blockSignals` 必须断 —— 否则 按钮 ← 同步 → toggled →
        再同步 会打乒乓（这个回环在第十二轮已经踩过一次）。
        """
        self.btn_pin.blockSignals(True)
        self.btn_pin.setChecked(bool(on))
        self.btn_pin.blockSignals(False)
        self.btn_pin.setToolTip("已置顶：窗口固定在最上层（点击取消）"
                                if on else
                                "把窗口固定在最上层（状态会记住）")
        self.btn_pin.update()

    def sync_max_state(self, maximized: bool) -> None:
        self.btn_max.set_icon_kind("restore" if maximized else "max")
        self.btn_max.setToolTip("向下还原" if maximized else "最大化")

    def sync_collapse(self, collapsed: bool) -> None:
        """外部（MainWindow）改了收起状态后把图标和提示对齐 —— 不触发信号。

        和置顶一样：**唯一真相在 MainWindow**，标题栏只负责显示。
        按钮不做 checkable：checked 会在标题栏留一块常亮蓝底，收起状态下很扎眼。
        """
        kind = "expand" if collapsed else "collapse"
        if self.btn_collapse.kind != kind:
            self.btn_collapse.set_icon_kind(kind)
        self.btn_collapse.setToolTip(
            "展开内容（恢复收起前的窗口大小）" if collapsed else
            "收起内容，只留标题栏（再点一次展开）")

    def set_status(self, text: str) -> None:
        """右上状态标签。空串则隐藏。"""
        text = (text or "").strip()
        self.lbl_status.setText(text)
        self.lbl_status.setVisible(bool(text))

    # ---------------- 窗口透明度（第三十四轮）----------------
    def alpha(self) -> int:
        """滑块当前位置 = 窗口背景透明度百分比。"""
        return int(self.sld_alpha.value())

    def _on_alpha(self, v: int) -> None:
        self._sync_alpha_tip(int(v))
        self.alpha_changed.emit(int(v))

    def set_alpha(self, pct: int, emit: bool = False) -> None:
        """外部（prefs 恢复 / 代码）改透明度后把滑块对齐。

        ⚠️ 默认 `emit=False`：prefs 的 bind 也会走到这里，
        再 emit 一次就成了「滑块→窗口→prefs→滑块」的回环。
        """
        v = max(ALPHA_MIN, min(ALPHA_MAX, int(pct)))
        self.sld_alpha.blockSignals(True)
        self.sld_alpha.setValue(v)
        self.sld_alpha.blockSignals(False)
        self._sync_alpha_tip(v)

    def _sync_alpha_tip(self, pct: int) -> None:
        self.sld_alpha.setToolTip(
            "窗口透明度 100%（向左拖动变淡；文字、图标、图片始终保持清晰）"
            if pct >= 100 else
            f"窗口透明度 {pct}%（向右拖动恢复；文字、图标、图片始终保持清晰）")

    # ---------------- 拖动 / 双击最大化 ----------------
    def _on_drag_zone(self, pos) -> bool:
        """坐标是否落在「可拖动区」（中间的空白，不是按钮上）。"""
        w = self.childAt(pos)
        return w is None

    def mousePressEvent(self, ev):
        if ev.button() != Qt.LeftButton:
            return super().mousePressEvent(ev)
        # 点在按钮上时不拖（childAt 能拿到按钮）
        if self.childAt(ev.position().toPoint()) is not None:
            return super().mousePressEvent(ev)
        self._drag_armed = True
        if self._win is not None:
            self._win.begin_system_move()
            self._drag_armed = False

    def mouseDoubleClickEvent(self, ev):
        if ev.button() != Qt.LeftButton:
            return super().mouseDoubleClickEvent(ev)
        if self.childAt(ev.position().toPoint()) is not None:
            return super().mouseDoubleClickEvent(ev)
        if self._win is not None:
            self._win.toggle_max_restore()

    def set_tooltip_window_title(self, title: str) -> None:
        """鼠标悬停时提示完整窗口标题（原生标题栏的常见行为）。"""
        self.setToolTip(title)
