# -*- coding: utf-8 -*-
"""功能二 · 相似资源·文件夹（三种模式共用一个页面）

业务规则见 docs/SPEC-A-功能一二.md 第三部分。

三种模式（第二十二轮定名，胶囊标签 = 括号里那个）：
  · 文件夹:全库      —— 拖 1 个夹，拿它的文件去库里找相似文件夹（列候选）
  · 文件夹:文件夹    —— 拖 2 个夹，只对这两个做逐文件定点比对
  · 文件夹自查       —— 拖 1 个夹，在这个夹**内部**做两两比对
三种模式的选项（类型/范围/缩略图/命中数/相似度/拿几个/结果数/勾选框）
各自独立缓存，切来切去不会互相污染。

界面结构：
  卡片1 查询范围（模式胶囊 + 拖拽 + 路径 + 类型/范围胶囊 + 选项）
  卡片2 比对结果（MatchTree：候选顶层行 + 明细行，第 0 列左右双缩略图）

与旧版的关键差异（都是刻意的）：
  · 旧版是 tkinter Canvas 手绘树，这里是 QTreeWidget + delegate，天然支持虚拟滚动
  · 旧版的缩略图自绘缓存改成 ThumbEngine（后台线程 + 分批 + 失败两次进黑名单）
  · 正/反两份明细后端一次给全，swap 只换数据不重新请求
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from PySide6.QtCore import QModelIndex, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDoubleSpinBox,
                               QFileDialog, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QPushButton, QSpinBox, QStyle,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)
from PySide6.QtWidgets import QStyledItemDelegate

from ..core import api as A
from ..core.const import ROW_BOX
from ..core.models import Evidence, MatchGroup, mk_ev, mk_group  # noqa: F401
from ..core.thumbs import ThumbEngine
from ..core.util import (delete_to_bin, dir_name, file_size, human_dur,
                         human_size, mid_elide, norm_path, open_path,
                         quicklook_open, quicklook_available, reveal_path,
                         short_dur, size_text)
from ..ui.menu import add_danger, add_head, add_sep, make_menu
from ..ui.theme import C, SP_M, SP_S, cq
from ..ui.widgets import (Card, DropArea, EmptyState, ScopeBar, ScrollPage,
                          SideNav, BusyGate, SPIN_MAX, SPIN_W, SPIN_W4,
                          make_dspin, make_spin, stable_combo_view,
                          Segmented, checkbox_row, attach_card_fullscreen)

# ---- 旧版类常量（行 2181-2215）----
CLICK_DELAY = 320
DBL_GAP = 0.45
MORE_STEP = 0.05
MORE_FLOOR = 0.0
MORE_MAX_PAIRS = 4000
CLOSE_DUR_TOL = 0.5
CLOSE_DUR_MIN = 0.60
DUR_PROBE_BATCH = 40
DUR_FIRST_SHOW = 150
PAGE_SIZE = 30
PAGE_FIRST = 6
PAGE_CHUNK = 3
PAGE_TICK = 12
THUMB_INFLIGHT = 180
NOPIC = "无预览"

KIND_OPTS = [("全部", None), ("图片", "image"), ("视频", "video")]

# ============================================================
# 结果明细的列序（第二十四轮把「时长」独立成一列）
#   0 对比（两张缩略图并排）· 1 状态（大小）· 2 时长对比 · 3 分数 · 4 文件名
# ⚠️ 全文件别再用裸数字取列 —— 这五列改过两次顺序了，裸数字一漏就错位。
# ============================================================
COL_CMP = 0
COL_STATE = 1
COL_DUR = 2
COL_SCORE = 3
COL_NAME = 4
NCOL = 5

# ============================================================
# 三种模式：胶囊标签 / 页内标题 / 预置选项
# ============================================================
# 标签用「范围:对象」的写法，解决用户报的「标签名歧义难以区分」：
#   相似资源·文件夹:全库 / 相似资源·文件夹:文件夹 / 相似资源·文件夹自查
# 侧栏导航名只写「相似资源·文件夹」（它是全局定位用的，不带模式后缀）。
MODE_ALL = "文件夹:全库"
MODE_PAIR = "文件夹:文件夹"
MODE_SELF = "文件夹自查"
MODES = [MODE_ALL, MODE_PAIR, MODE_SELF]

# ⚠️ 只做**兼容**：第二十四轮一度把第三档改成「文件夹·自查」，随后按用户要求
# 回滚了。但那一版跑过，`match_mode` 里可能已经存了新标签 —— 不认它的话
# `Segmented.select()` 里 `key not in self._btns` 直接 return，模式静默丢失。
MODE_ALIASES = {"文件夹·自查": MODE_SELF}


def canon_mode(label) -> str:
    """把可能过期的模式标签归一成当前常量。"""
    s = str(label or "")
    return MODE_ALIASES.get(s, s)


MODE_IDS = {MODE_ALL: "all", MODE_PAIR: "pair", MODE_SELF: "self"}
MODE_BY_ID = {v: k for k, v in MODE_IDS.items()}

TITLE_ALL = "相似资源·文件夹:全库"
TITLE_PAIR = "相似资源·文件夹:文件夹"
TITLE_SELF = "相似资源·文件夹自查"

MODE_TITLES = {MODE_ALL: TITLE_ALL, MODE_PAIR: TITLE_PAIR, MODE_SELF: TITLE_SELF}
MODE_SUBS = {
    MODE_ALL: "拿这个文件夹里的文件去库里找相似文件夹（列候选，按内容）",
    MODE_PAIR: "只比这两个文件夹的逐文件差异",
    MODE_SELF: "只比这一个文件夹**内部**的文件：谁跟谁像，一条一条列出来",
}

# 每个模式**自己的**初始选项。切到没用过的模式时用它，而不是沿用上一个
# 模式的数值 —— 那正是用户说的「选项记混」。
MODE_DEFAULT_OPTS = {
    "all": dict(kind="全部", recursive=False, thumb="中", minfiles=3,
                minscore=0.82, maxq=12, limit=30, swap=False, compact=False,
                encode=True, multiframe=False),
    "pair": dict(kind="全部", recursive=False, thumb="中", minfiles=1,
                 minscore=0.82, maxq=64, limit=30, swap=False, compact=False,
                 encode=True, multiframe=False),
    # 自查是同一个夹内部两两比，0.82 会把「同系列构图」全捞进来，
    # 默认收紧到 0.88；用户可自己调，且这个值只属于自查模式。
    "self": dict(kind="全部", recursive=False, thumb="中", minfiles=1,
                 minscore=0.88, maxq=64, limit=30, swap=False, compact=False,
                 encode=True, multiframe=False),
}

# 模式 → 拖拽区文案
MODE_DROP_TEXT = {
    MODE_ALL: ("把要查的文件夹拖到这里", "拖 1 个 = 拿去库里找相似。"),
    MODE_PAIR: ("把第一个文件夹拖到这里", "配齐两个之后只比这两个，不查库。"),
    MODE_SELF: ("把这个文件夹拖到这里", "拖 1 个 = 查它内部的文件两两相似。"),
}

# 方向键调预览的提示文案（第十五轮 / 第十六轮）。
# 分两句：没预览时告诉用户「怎么进来」，预览中告诉用户「怎么动 / 怎么退出」。
# ⚠️ 这个功能没有可见入口，文案是唯一的发现途径，别删。
NAV_HINT_IDLE = ("键盘：↑ ↓ 换对，← → 跨行游走（左列 ← 到上一行右列，"
                 "右列 → 到下一行左列），空格在当前位置用 QuickLook 预览，"
                 "Delete 把当前定位那一侧的文件移入回收站。")
NAV_HINT_PREVIEWING = ("预览中：↑ ↓ 换对，← → 跨行并切换预览对象，"
                       "再按空格（或 Esc）退出预览，Delete 删除当前定位那一侧到回收站。")


# ============================================================
# 缩略图代理：第 0 列画左右两张对比图
# ============================================================
def fit_pixmap(pm: QPixmap, box: int) -> QPixmap:
    """按原图比例居中缩放进 box×box（不裁剪、不拉伸）。

    Qt 默认 `drawPixmap(rect, pm)` 会**拉伸铺满**并裁掉超出部分 —— 这就是
    用户看到的「缩略图被裁剪」。这里显式等比缩放 + 居中。
    """
    if pm is None or pm.isNull() or box <= 0:
        return pm
    if pm.width() == box and pm.height() == box:
        return pm
    return pm.scaled(box, box, Qt.KeepAspectRatio, Qt.SmoothTransformation)


# 缩略图尺寸档位（「大图模式」）——用户要求「缩略图太小，支持切换大图模式」
# 备注：后端 /api/thumb 的 size 上限有限，档位对应的请求边长另见 `thumb_req_box()`。
THUMB_SIZES = [("小", 28), ("中", ROW_BOX), ("大", 64), ("超大", 96)]

# 每侧右上角删除按钮的边长（与旧版 `place(width=20, height=19)` 同量级）
DEL_BTN = 16


def thumb_req_box(box: int) -> int:
    """实际向后端请求的边长。

    用户报「缩略图越大图模式得越清晰，有点糊」—— 根因是**拿到的图就是 box 那么小**：
    档位切到 96px 时仍请求 96px 的源图，放大当然糊。这里按 2 倍请求（Retina 思路），
    绘制时再由 `fit_pixmap` 缩到目标框，边缘就干净了。
    """
    return int(max(box, box * 2))


class ThumbDelegate(QStyledItemDelegate):
    """第 0 列画「查询图 · 命中图」。

    ⚠️ 本 delegate 的核心语义（对齐旧版 `_build_row` + `_show_mark`）：
    **左右两侧各自是一个独立的可交互对象**，不是一个「行」：
      · 每侧各有自己的右上角红「✕」删除按钮 —— 点它删的是**这一侧**那个文件；
      · 每侧各自可单击预览 / 双击定位 / 右键出菜单（对那个文件）；
      · 已删的那一侧单独淡化 + 打叉，另一侧不受影响。

    坐标系备忘（踩过坑）：QTreeView 调 paint 时**不会**平移 painter，
    opt.rect 已经是相对 viewport 的矩形，直接用它定位，别再叠加列偏移。
    """

    def __init__(self, tree: "MatchTree"):
        super().__init__(tree)
        self.tree = tree

    # ---- 几何：两侧 cell / 中间分隔符 / 每侧删除按钮 ----
    def cells_of(self, rect: QRect, box: int) -> list[QRect]:
        """一行里左右两个缩略图格（顺序 = 当前 swap 后的视觉顺序）。

        ⚠️ 第二十三轮：列宽改成可拖之后，用户可能把「对比」列拖得比
        `2*box+gap` 还窄。这时必须**等比缩图**并把起点夹回列内 ——
        painter 不会被裁到本列，不夹的话两张图会直接糊到「状态」列上。
        命中框（`_ev_side_at`）也走这个函数，所以缩放后点击位置仍然对得上。
        """
        gap = self.tree.GAP
        avail = rect.width()
        if 2 * box + gap > avail:
            box = max(16, (avail - gap) // 2)
        total = 2 * box + gap
        x0 = rect.left() + max(0, (rect.width() - total) // 2)
        y = rect.top() + (rect.height() - box) // 2
        return [QRect(x0 + n * (box + gap), y, box, box) for n in range(2)]

    def del_rect(self, cell: QRect) -> QRect:
        """某一侧右上角的红「✕」命中框（与 paint 里画的位置必须严格一致）。"""
        s = min(DEL_BTN, max(10, cell.width() // 3))
        return QRect(cell.right() - s + 1, cell.top(), s, s)

    def paint(self, painter: QPainter, opt, index: QModelIndex):
        if index.column() != COL_CMP:
            super().paint(painter, opt, index)
            return
        if not index.parent().isValid():
            # 顶层候选行：画一张**封面**（第二十五轮用户报「没有预览图」——
            # 后端早就给了 cover_frame_id，界面一直没用，卡片行只有一个空格子）。
            # ⚠️ 没开 head_show 的组要走默认绘制：不调 super() 的话这一格连
            # 选中高亮都不画，功能二看起来会"少一块底"。
            rows = self.tree.groups
            i = index.row()
            g = rows[i] if 0 <= i < len(rows) else None
            if g is not None and getattr(g, "head_show", False):
                self._paint_head(painter, opt, index)
            else:
                super().paint(painter, opt, index)
            return
        ev = self.tree.ev_at(index)
        if ev is None:
            super().paint(painter, opt, index)
            return

        painter.save()
        r = opt.rect
        rec = self.tree.rec_of(index)
        if opt.state & QStyle.State_Selected:
            painter.fillRect(r, cq("accent_soft"))
        elif opt.state & QStyle.State_MouseOver:
            painter.fillRect(r, cq("hover"))

        box = self.tree.box
        gap = self.tree.GAP
        cells = self.cells_of(r, box)
        left_is_target = self.tree.swap
        # 每侧的文件：左侧是 target（swap 后），否则是 query。
        # side 记号与旧版一致：q = 查询文件所在的那一侧，h = 命中文件那一侧。
        sides = ("h", "q") if left_is_target else ("q", "h")
        paths = ((ev.path, ev.fid), (ev.query_path, ev.query_fid)) if left_is_target \
            else ((ev.query_path, ev.query_fid), (ev.path, ev.fid))
        # 当前「定位」在哪一侧（第十七轮）：给那一格描边 ——
        # Delete / 空格都只作用于这一侧，必须让用户看得见，否则会删错。
        nav_side = self.tree.nav_side_at(index)

        for n, cell in enumerate(cells):
            path, fid = paths[n]
            side = sides[n]
            side_dead = self.tree.side_dead_one(rec, ev, side)
            pm = self.tree.thumb_of(path, fid, box)
            if pm is None:
                # 未到货：下沉圆角占位，避免"一片空白"看起来像 bug
                painter.setPen(Qt.NoPen)
                painter.setBrush(cq("sunken"))
                painter.drawRoundedRect(cell, 3, 3)
                painter.setPen(QPen(QColor(C["line2"]), 1))
                painter.setBrush(Qt.NoBrush)
                painter.drawRoundedRect(cell.adjusted(0, 0, -1, -1), 3, 3)
            else:
                if side_dead:
                    pm = self.tree.grayed(pm)
                # 不裁剪：按原图比例居中缩放绘制（旧版是铺满，会切边）
                painter.drawPixmap(cell, fit_pixmap(pm, box))
            if side_dead:
                painter.setPen(QPen(QColor(C["delmark"]), 2))
                painter.drawLine(cell.topLeft(), cell.bottomRight())
                painter.drawLine(cell.topRight(), cell.bottomLeft())
            if nav_side and side == nav_side:
                # 定位框：画在缩略图**外面一圈**，别盖住图本身。
                # 用 accent 实线，和「已删除打叉」的红线一眼能区分。
                painter.setPen(QPen(QColor(C["accent"]), 2))
                painter.setBrush(Qt.NoBrush)
                painter.drawRoundedRect(cell.adjusted(-2, -2, 2, 2), 5, 5)

        painter.setPen(QColor(C["fg3"]))
        painter.drawText(QRect(cells[0].right() + gap // 2 - 4, cells[0].top(),
                               max(8, gap), box), Qt.AlignCenter, "·")

        # 每侧各一个红「✕」：悬停这一行时两侧一起露头（旧版 <Enter> 行为），
        # 但**各自只作用于自己那一侧**。
        if self.tree.hover_row(index) == index.row():
            for n, cell in enumerate(cells):
                side = sides[n]
                dead = self.tree.side_dead_one(rec, ev, side)
                self._paint_del(painter, self.del_rect(cell), dead)
        painter.restore()

    def _paint_head(self, painter: QPainter, opt, index: QModelIndex) -> None:
        """顶层候选行的封面：一张图居中，比明细行的小图略大。

        取图口径和明细行一致（`thumb_of` 先 fid 后本地路径），所以只要后端给过
        `cover_frame_id` 就能出图；拿不到时画一个浅色占位块 + 「无封面」，
        别让它是纯空白 —— 空白看起来就是"坏了"。
        """
        r = opt.rect
        if opt.state & QStyle.State_Selected:
            painter.fillRect(r, cq("accent_soft"))
        elif opt.state & QStyle.State_MouseOver:
            painter.fillRect(r, cq("hover"))

        rows = self.tree.groups
        i = index.row()
        g = rows[i] if 0 <= i < len(rows) else None
        if g is None or not getattr(g, "head_show", False):
            return
        box = max(24, int(self.tree.box * 1.25))
        avail = r.width()
        if box > avail - 8:
            box = max(16, avail - 8)
        cell = QRect(r.left() + max(0, (r.width() - box) // 2),
                     r.top() + max(0, (r.height() - box) // 2), box, box)

        pm = self.tree.thumb_of(getattr(g, "head_path", ""),
                                getattr(g, "head_fid", ""), box)
        painter.save()
        if pm is None:
            painter.setPen(Qt.NoPen)
            painter.setBrush(cq("sunken"))
            painter.drawRoundedRect(cell, 3, 3)
            painter.setPen(QPen(QColor(C["line2"]), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(cell.adjusted(0, 0, -1, -1), 3, 3)
            painter.setPen(QColor(C["fg3"]))
            f = painter.font()
            f.setPointSizeF(7.5)
            painter.setFont(f)
            painter.drawText(cell, Qt.AlignCenter, "无封面")
        else:
            painter.drawPixmap(cell, fit_pixmap(pm, box))
            painter.setPen(QPen(QColor(C["line2"]), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(cell.adjusted(0, 0, -1, -1), 3, 3)
        painter.restore()

    def _paint_del(self, painter: QPainter, btn: QRect, dead: bool) -> None:
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 140 if not dead else 90))
        painter.drawEllipse(btn)
        painter.setPen(QPen(QColor(C["fade"] if dead else C["danger"]), 2))
        c = btn.center()
        d = max(3, btn.width() // 4)
        painter.drawLine(c.x() - d, c.y() - d, c.x() + d, c.y() + d)
        painter.drawLine(c.x() + d, c.y() - d, c.x() - d, c.y() + d)

    def sizeHint(self, opt, index: QModelIndex) -> QSize:
        if index.column() == COL_CMP and index.parent().isValid():
            # ⚠️ 走 tree 的同源口径，**别再手写 `2*box + GAP + 22`**：
            # 这个数一变（第十八轮 22 → 34），手写的地方就会留下旧宽度，
            # 于是「列宽宽了、行的推荐宽还是窄的」这种错位。
            t = self.tree
            return QSize(t.col0_width(), t.row_height())
        return super().sizeHint(opt, index)


# ============================================================
# 结果树
# ============================================================
class MatchTree(QTreeWidget):
    """候选文件夹（顶层）→ 明细对（子行）。

    明细的两种「往下看」方式（对应旧版两条链路，UI 上分了两个按钮）：
      · 继续加载 —— 这一份数据还有行没建出来，按 PAGE_CHUNK 一撮一撮往下长；
      · 加载更多 —— 这一份已经看完了，把相似度下限降 0.05 再问一次后端（整份替换）。
    分页没走完之前「加载更多」不露头（旧版 `_paint_more` 的优先级规则）。
    """

    ROW_H = 44
    GAP = 5                        # 两张缩略图之间的水平间距
    # 第 0 列（对比）左右两侧的留白合计。
    # 22（每侧 11px）→ 34（每侧 17px）→ **64（每侧 32px）**。
    # 用户两次要求「对比列的宽再给我拉宽一些」，第一次 22 → 34 还是嫌挤
    # （两张缩略图几乎顶到左边框和「状态」列的数码上，看着像溢出），
    # 这一轮直接把每侧留白翻倍到 32px —— 加的是**列宽**，缩略图边长
    # （`box`）不动，所以图不会跟着变大，纯粹是把两边的呼吸空间做出来。
    # ⚠️ 这个数以前**散在三处**（建列 / set_box / 每行 sizeHint），改一处漏一处
    # 就会出现「列宽变了、行高没变」这种错位。现在统一走
    # `col0_width()` / `row_height()`，只此一份口径。
    COL0_PAD = 64
    ROW_PAD_V = 16                 # 缩略图上下留的空白（行高 = box + 这个数）
    ROLE_EV = Qt.UserRole          # 明细行：evidence 序号
    ROLE_MORE = Qt.UserRole + 1    # 「加载更多 / 继续加载」标记
    ROLE_OWNER = Qt.UserRole + 2   # 该标记行归属的候选序号

    open_req = Signal(str)         # 双击打开（旧版是定位，见 _on_dbl）
    reveal_req = Signal(str)       # 在资源管理器中显示
    preview_req = Signal(str)      # 单击延迟预览（QuickLook 语义）
    preview_nav = Signal(str)      # 方向键调预览：切换到某个路径（第十五轮）
    preview_toggle = Signal()      # 空格：预览 / 退出预览（第十六轮）
    preview_leave = Signal()       # Esc 退出预览态（第十五轮）
    delete_nav_req = Signal()      # Delete：删除**当前定位那一侧**的文件（第十七轮）
    menu_req = Signal(object, str, str)   # (globalPos, path, kind)
    delete_req = Signal(str)       # 删除（不弹确认）
    deletes_req = Signal(list)     # 批量删除（拖拽多选统一删除）
    more_req = Signal(int)         # 「加载更多」：把这一组的下限降一档
    page_req = Signal(int)         # 「继续加载」：这一组再多建一页行

    def __init__(self, engine: ThumbEngine, parent=None):
        super().__init__(parent)
        self.engine = engine
        self.swap = False
        self.box = ROW_BOX              # 当前缩略图边长（大图模式切换）
        self.groups = []           # list[Card2] 卡片数据
        self._dead = set()         # 已删/置灰的 norm 路径
        self._dead_ev = set()      # 已删的对（方向无关）
        self._paint_ms = 0.0
        self._hover = QModelIndex()     # 悬停行（画右上角删除按钮用）
        self._click_timer = QTimer(self)   # 单击延迟：等一等看是不是双击
        self._click_timer.setSingleShot(True)
        self._click_timer.setInterval(CLICK_DELAY)
        self._click_path = ""
        self._press_pos = None
        self._press_item = None
        # 方向键定位（第十五轮起、第十七轮改）：位置 = (明细行序号, 侧)。
        # ⚠️ 第十七轮起 `preview_nav_active` **默认就是 True** ——
        # 用户要求「还没打开预览就能用方向键定位、按空格预览」，
        # 所以不再有「必须先预览过才接管」这个门槛（旧口径见 git 历史）。
        self._nav_row = None            # None = 还没按过键，首次按键时定位到当前行
        self._nav_side = ""
        self.preview_nav_active = True
        # ⚠️ 闸门：导航自己调 `setCurrentItem` 会触发 `currentItemChanged`，
        # 得挡掉 —— 否则 `_on_current_changed` 会在 `preview_step` 中途
        # 把 `_nav_side` 冲成默认侧，「跨行 + 侧」的组合就丢了。
        self._nav_syncing = False
        # ⚠️ 必须显式给强焦点：`keyPressEvent` 只在控件**有键盘焦点**时才会到。
        # QTreeWidget 默认是 WheelFocus（点一下就给焦点），但点缩略图走的是
        # 自定义单击逻辑，为了不让「点了图却没焦点」出现，这里写死 StrongFocus。
        self.setFocusPolicy(Qt.StrongFocus)

        self.setColumnCount(NCOL)
        # 列序：**状态紧挨对比列**，时长紧随状态，然后分数，文件名放最后。
        self.setHeaderLabels(["对比", "状态", "时长", "分数",
                              "查询文件 → 命中文件"])
        self.setColumnWidth(COL_CMP, self.col0_width())
        # 状态列（第七轮）：132 → 176 —— 用户报「状态项太窄，内容显示不全」。
        # 第二十四轮 176 → 200：状态列回到「只放大小」，但时长相同的对末尾
        # 还有「· 时长相同」这个原规则标记，两侧大小不同时 176 会把它截掉。
        self.setColumnWidth(COL_STATE, 200)
        self.setColumnWidth(COL_DUR, 168)
        h = self.header()
        # 第二十三轮：四列**全部可拖**（用户报「列宽调不了」）。
        # 原来 0/1/2 是 Fixed、3 是 Stretch —— Fixed 抓不住边、Stretch 拖不动，
        # 等于四列里有三列半锁死。改成 Interactive 后每列边界都能拉。
        for _c in range(NCOL):
            h.setSectionResizeMode(_c, QHeaderView.Interactive)
        h.setStretchLastSection(False)
        self.setColumnWidth(COL_SCORE, 72)   # 分数字号调大后给足宽度（第六轮）
        self.setColumnWidth(COL_NAME, 460)   # 文件名列默认宽；窗口变宽时 resizeEvent 会补
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        h.setHighlightSections(False)
        self.setMinimumHeight(420)
        self.setAnimated(False)
        self.setIndentation(16)
        self.setRootIsDecorated(True)
        self.setUniformRowHeights(False)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        # 多选 = 拖拽框选（橡胶带）；删除 = 多选后**右键**菜单里选删除
        # （用户第五轮纠正：不是「把行拖出去＝删除」）。
        #  · DropOnly：接受**外部文件拖入**（dropEvent 仍会触发），但**不拖出自带行**
        #    —— 否则按住鼠标拖动会被 Qt 当成「拖行」，**橡胶带永远拉不出来**，
        #    这正是用户说的「不支持拖拽多选」。
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DropOnly)
        self.setDragEnabled(False)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.setMouseTracking(True)
        self.setItemDelegate(ThumbDelegate(self))

        self.itemExpanded.connect(self._on_expand)
        self.itemCollapsed.connect(lambda _i: self.viewport().update())
        self.itemClicked.connect(self._on_click)
        self.itemDoubleClicked.connect(self._on_dbl)
        self.customContextMenuRequested.connect(self._on_menu)
        # 当前行被**外部**改动（鼠标点行、程序 setCurrentItem）→ 导航位置跟上，
        # 否则会出现「点了第 5 行、按空格却预览第 2 行」（第十七轮）。
        self.currentItemChanged.connect(self._on_current_changed)
        self._click_timer.timeout.connect(self._fire_preview)
        engine.batch.connect(self._on_batch)

    # ---------------- 列宽 ----------------
    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._fill_last_col()

    def _fill_last_col(self) -> None:
        """窗口变宽时把富余宽度补给「文件名」列。

        只在**有富余**时补，绝不主动缩：用户手动拖窄过哪一列之后，
        程序不能把它抢回去。窗口变窄时不处理，出现横向滚动条即可
        （四列都能拖，用户自己调得回来）。
        """
        try:
            avail = self.viewport().width()
            if avail <= 0:
                return
            used = sum(self.columnWidth(c) for c in range(COL_NAME))
            want = avail - used - 2
            if want > self.columnWidth(COL_NAME):
                self.setColumnWidth(COL_NAME, want)
        except Exception:                                    # noqa: BLE001
            pass

    # ---------------- 大图模式 ----------------
    def col0_width(self) -> int:
        """第 0 列（对比）的宽度 = 左右两张缩略图 + 中间间距 + 两侧留白。

        ⚠️ 必须和 `self.box` **同源**：`ThumbDelegate.cells_of` 是按当前 box
        在 `opt.rect` 里居中摆两张图。列宽用了旧 box 的值，图就会横向压到
        隔壁「状态」列上（delegate 绘制时 painter **不会**被裁到本列）。
        """
        return 2 * self.box + self.GAP + self.COL0_PAD

    def row_height(self) -> int:
        """明细行高 = 缩略图边长 + 上下留白（不低于基础行高）。

        同理必须跟 `self.box` 一起变：行高留在旧值而 paint 按新 box 画，
        缩略图就会**上下溢出到相邻行**（用户报的「预览图溢出来」）。
        """
        return max(self.ROW_H, self.box + self.ROW_PAD_V)

    def set_box(self, box: int) -> None:
        """切换缩略图边长并重排（旧行 sizeHint 变了要重建）。"""
        self.box = max(24, int(box))
        self.setColumnWidth(COL_CMP, self.col0_width())
        # 卡片封面按新边长重取一次（cache 里是旧尺寸的图，放大就糊）
        heads = [thumb_key(g.head_path, g.head_fid)
                 for g in self.groups if g.head_show and (g.head_fid or g.head_path)]
        if heads:
            self.engine.request(heads, thumb_req_box(self.box))
        for i, rec in enumerate(self.groups):
            item = self.topLevelItem(i)
            # ⚠️ 判据是「这一行**已经铺过行**」，而不是 `item.isExpanded()`。
            # `_on_expand` 只是 `itemExpanded` 信号的槽 —— **程序化铺行不会
            # 让父行进入展开态**。用 isExpanded 当判据时，「行铺好了、父行却
            # 不在展开态」的情况会被跳过重建：行还是旧的 sizeHint（旧行高），
            # 而 paint 已经按新 box 画 → 缩略图上下溢出到相邻行。
            if item is not None and item.childCount() > 0:
                item.takeChildren()
                evs = self.evs_of(rec)
                n = min(rec.shown or PAGE_FIRST, len(evs))
                self._fill_rows(item, rec, 0, n)
                if n < len(evs):
                    self._queue_rest(item, rec, n)
                else:
                    self._sync_more_row(item, rec)
        # ⚠️ 改完每行 sizeHint 还得让布局**真的重算**：QTreeView 会缓存行几何，
        # 只调 setSizeHint 不会立刻生效（真机诊断里表现为「行高还是旧值」，
        # 于是新 box 的图配上旧行高 → 溢出）。这一句补上，改档位当场就对。
        self.scheduleDelayedItemsLayout()
        self.viewport().update()

    def hover_row(self, index: QModelIndex) -> int:
        """当前悬停行号（同一个父节点下），非明细行返回 -1。"""
        try:
            if not self._hover.isValid() or index.parent() != self._hover.parent():
                return -1
            return self._hover.row()
        except RuntimeError:
            return -1

    # ---------------- 数据 ----------------
    def set_groups(self, groups: list) -> None:
        self.clear()
        self.groups = groups
        # ⚠️ 换了数据集：旧位置立刻失效（那是上一批的行号）。作废后**重新指到
        # 第一行 · 默认侧**，让定位框马上有落点（`current_preview_path` 本来
        # 就会兜底到第一行，把兜底显式化更诚实）。
        # ⚠️ 但**接管开关保持 True**（第十七轮改）：新结果一出来方向键就该能
        # 定位、空格就该能预览，不需要再先预览一次。
        self.reset_nav_to_start()
        self.preview_nav_active = True
        for g in groups:
            g.shown = 0
            it = QTreeWidgetItem(self)
            it.setText(COL_NAME, mid_elide(f"{g.title}    {g.folder}", 110))
            # 状态列：默认给文件数；「相似资源·视频」用 g.sub 换成覆盖率
            it.setText(COL_STATE, g.sub or f"{g.count} 项")
            it.setText(COL_SCORE, f"{g.score * 100:.1f}%")  # 分数列
            it.setForeground(COL_NAME, QColor(C["fg"]))
            it.setForeground(COL_STATE, QColor(C["fg2"]))
            it.setForeground(COL_SCORE, QColor(C["ok"]))
            f = it.font(COL_NAME)
            f.setBold(True)
            it.setFont(COL_NAME, f)
            it.setFont(COL_SCORE, self._score_font())  # 候选行分数也同步放大
            ph = QTreeWidgetItem(it)
            ph.setText(COL_NAME, "…展开加载明细")
            ph.setForeground(COL_NAME, QColor(C["fg3"]))

        # 卡片封面：不请求的话 delegate 永远是「无封面」占位
        heads = [thumb_key(g.head_path, g.head_fid)
                 for g in groups if g.head_show and (g.head_fid or g.head_path)]
        if heads:
            self.engine.request(heads, thumb_req_box(self.box))
            head_h = int(self.box * 1.25) + 8
            for i, g in enumerate(groups):
                if g.head_show:
                    it = self.topLevelItem(i)
                    if it is not None:
                        it.setSizeHint(COL_CMP,
                                       QSize(self.col0_width(), head_h))

    def side_key(self) -> str:
        return "rev" if self.swap else "fwd"

    def rec_of(self, index: QModelIndex) -> dict | None:
        p = index.parent()
        if not p.isValid():
            return None
        i = p.row()
        return self.groups[i] if 0 <= i < len(self.groups) else None

    def ev_at(self, index: QModelIndex) -> Evidence | None:
        rec = self.rec_of(index)
        if rec is None:
            return None
        # ROLE_EV 挂在「对比」与「文件名」两列；从任意一列取都先归一
        sub = index.sibling(index.row(), COL_NAME)
        ev = sub.data(self.ROLE_EV)
        if not isinstance(ev, Evidence):
            ev = index.sibling(index.row(), COL_CMP).data(self.ROLE_EV)
        return ev if isinstance(ev, Evidence) else None

    def thumb_of(self, path: str, fid: str, box: int) -> QPixmap | None:
        eng = self.engine
        for key in (f"fid:{fid}" if fid else None, f"p:{norm_path(path)}" if path else None):
            if key:
                pm = eng.cached(key)
                if pm is not None:
                    return pm
        return None

    @staticmethod
    def _mono() -> QFont:
        f = QFont("Consolas")
        f.setPointSizeF(9.0)
        return f

    @staticmethod
    def _score_font() -> QFont:
        """分数列专用字体（用户第六轮：「分数的内容字号调比较大些」）。

        比普通行文字大一号（11pt）+ 加粗，等宽数字对齐更整齐。
        """
        f = QFont("Consolas")
        f.setPointSizeF(11.0)
        f.setBold(True)
        return f

    def grayed(self, pm: QPixmap) -> QPixmap:
        out = QPixmap(pm.size())
        out.fill(Qt.transparent)
        p = QPainter(out)
        p.setOpacity(0.35)
        p.drawPixmap(0, 0, pm)
        p.end()
        return out

    # ---------------- 侧向 / 置灰 ----------------
    def evs_of(self, rec) -> list[Evidence]:
        return rec.rev if self.swap else rec.items

    def side_dead(self, rec, ev: Evidence) -> bool:
        """这一行是否有任一侧已删（整行淡化的判定，兼容旧调用）。"""
        return (self.side_dead_one(rec, ev, "q") or
                self.side_dead_one(rec, ev, "h"))

    def side_dead_one(self, rec, ev: Evidence, side: str) -> bool:
        """**只看这一侧**是否已删/置灰。

        这是「两侧独立交互」的关键：旧版每一侧单独判断（`rec["del_q"]` / `rec["del_h"]`），
        删了左边不能把右边的叉也灰掉。判定口径与旧版 `_side_dead` 一致：
          1. 整卡按方向置灰（del_fwd / del_rev）；
          2. 这一侧那条路径本身在黑名单里。
        注意这里**不能**用 `ev_key`（那是「一对」的键）—— 一对被删会有半边还在用。
        """
        if (rec.del_rev if self.swap else rec.del_fwd):
            return True
        p = norm_path(ev.path if side == "h" else ev.query_path)
        if p and p in self._dead:
            return True
        # 兼容旧口径：整对都被标记时两侧一起灰
        return ev_key(ev) in self._dead_ev

    def mark_deleted(self, path: str) -> None:
        """外部把某个文件删了：所有引用**它那一侧**的行原地置灰（不摘数据）。

        ⚠️ 只按路径判定，不再顺手把整对塞进 `_dead_ev` ——
        那正是「删右边结果一对全灰/左边也没了」的根因。
        """
        p = norm_path(path)
        if not p:
            return
        self._dead.add(p)
        self.viewport().update()

    # ---------------- 展开 / 分页 ----------------
    def _on_expand(self, item: QTreeWidgetItem) -> None:
        t0 = time.perf_counter()
        idx = self.indexOfTopLevelItem(item)
        if idx < 0:
            return
        rec = self.groups[idx]
        evs = self.evs_of(rec)
        if rec.loaded:
            # 已展开过：重建当前已显示的那些行（swap 后回到这里）
            item.takeChildren()
            n = min(PAGE_FIRST + PAGE_CHUNK, rec.shown or len(evs))
            self._fill_rows(item, rec, 0, min(n, len(evs)))
            self._sync_more_row(item, rec)
            self._paint_ms = (time.perf_counter() - t0) * 1000
            return
        rec.loaded = True
        item.takeChildren()
        n = min(PAGE_FIRST, len(evs))
        rec.shown = n
        self._fill_rows(item, rec, 0, n)
        self._queue_rest(item, rec, n)
        self._paint_ms = (time.perf_counter() - t0) * 1000
        self.viewport().update()

    def _fill_rows(self, parent: QTreeWidgetItem, rec, start: int, end: int) -> None:
        evs = self.evs_of(rec)
        for j in range(start, end):
            if j >= len(evs):
                break
            ev = evs[j]
            row = QTreeWidgetItem(parent)
            lft, rgt = (ev.path, ev.query_path) if self.swap else (ev.query_path, ev.path)
            ln = ev.name if self.swap else ev.query
            rn = ev.query if self.swap else ev.name
            row.setText(COL_NAME, f"{mid_elide(ln, 34)}   →   {mid_elide(rn, 34)}")
            # 状态列（大小）走**原规则**：同大小只写一串，不同写「A / B」，
            # 时长相同的对再补「· 时长相同」。第二十四轮把时长本身挪到了
            # 右边的独立列，状态列不再拼时长。
            row.setText(COL_STATE, self._status_text(ev))
            row.setText(COL_DUR, self._dur_text(ev))       # 时长对比（独立列）
            row.setText(COL_SCORE, f"{ev.score * 100:.1f}%")
            col = C["ok"] if ev.score > 0.9 else (
                C["warn"] if ev.score > 0.75 else C["fg2"])
            row.setForeground(COL_NAME, QColor(C["fg"]))
            qd, td = self._dur_pair(ev)
            same_dur = bool(qd and td and abs(qd - td) <= CLOSE_DUR_TOL)
            row.setForeground(COL_STATE, QColor(C["fg3"]))
            # 时长相同 = 绿（大概率同一个视频）；不同/未知 = fg2，清晰但不刺眼
            row.setForeground(COL_DUR, QColor(C["ok"] if same_dur else C["fg2"]))
            row.setForeground(COL_SCORE, QColor(col))
            row.setFont(COL_SCORE, self._score_font())   # 分数字号调大（第六轮）
            row.setSizeHint(COL_CMP, QSize(self.col0_width(), self.row_height()))
            row.setData(COL_CMP, self.ROLE_EV, ev)
            row.setData(COL_NAME, self.ROLE_EV, ev)
            row.setData(COL_CMP, self.ROLE_OWNER,
                        self.indexOfTopLevelItem(parent))
            # 完整路径 tooltip 挂到文件名列
            dur_tip = ""
            if qd and td:
                dur_tip = (f"\n时长：{human_dur(qd)} ↔ {human_dur(td)}"
                           + ("（相同）" if same_dur else "（不同）"))
            elif qd or td:
                dur_tip = f"\n时长：{human_dur(qd or td)}（另一侧未知）"
            row.setToolTip(COL_NAME,
                           f"查询：{ev.query_path}\n命中：{ev.path}\n"
                           f"大小：{size_text(ev.query_path)}  ↔  "
                           f"{size_text(ev.path)}{dur_tip}")
            # 时长相同时状态列照旧补个绿标记（原规则，没变）
            self._mark_dur(row, ev)
            # 按 2 倍边长请求源图 —— 大图模式下放大才不糊（用户报「越大图越糊」）
            self.engine.request([thumb_key(ev.path, ev.fid),
                                 thumb_key(ev.query_path, ev.query_fid)],
                                thumb_req_box(self.box))

    def _status_text(self, ev: Evidence) -> str:
        """状态列：**只要文件大小**（用户第四轮明确要求）。

        两侧都在就给「A/B」两串；只有一侧能取到就只写那一串。
        目录名不进这一列 —— 那是第 1 列文件名已经交代过的信息。
        """
        a = size_text_raw(ev.query_path)
        b = size_text_raw(ev.path)
        if a and b and a == b:
            return a
        if a and b:
            return f"{a} / {b}"
        return a or b or "-"

    def _dur_pair(self, ev: Evidence) -> tuple[float, float]:
        """两侧时长（秒）。先看 evidence 自带的，再退回页面那份时长表。"""
        return dur_pair_of(ev)

    def _dur_text(self, ev: Evidence) -> str:
        """「时长」列（第二十四轮新增，独立一列）。

        用户要的是**时长对比**：以前只有 `_mark_dur` 在状态列末尾补一句
        「时长相同」，时长不同就什么都不写 —— 恰恰是「差一大截」这个
        最有力的排除信号看不见。

        两侧相等时只写一个数（「12m34s」），状态列那边已经有「· 时长相同」
        的绿标记了，这里再写一遍「时长相同」是重复。
        """
        qd, td = self._dur_pair(ev)
        if qd and td:
            if abs(qd - td) <= CLOSE_DUR_TOL:
                return short_dur(qd)
            return f"{short_dur(qd)} / {short_dur(td)}"
        if qd or td:
            return f"{short_dur(qd or td)} / ?"
        return ""

    def _mark_dur(self, row: QTreeWidgetItem, ev: Evidence) -> None:
        """原规则（第四轮定下的，第二十四轮恢复）：时长相同的对，
        在**状态列**末尾补一个「· 时长相同」并转绿，不覆盖文件大小。
        """
        if dur_close(ev):
            sz = self._status_text(ev)
            row.setText(COL_STATE,
                        f"{sz} · 时长相同" if sz and sz != "-" else "时长相同")
            row.setForeground(COL_STATE, QColor(C["ok"]))

    def _queue_rest(self, item: QTreeWidgetItem, rec, start: int) -> None:
        """分页：剩下的行按 PAGE_CHUNK 逐个 tick 续建。"""
        evs = self.evs_of(rec)
        if start >= len(evs):
            self._sync_more_row(item, rec)
            return

        def tick():
            try:
                if item.treeWidget() is None:
                    return
            except RuntimeError:
                return
            end = min(start + PAGE_CHUNK, len(evs))
            self._fill_rows(item, rec, start, end)
            rec.shown = end
            if end >= len(evs):
                # 整页建完：把「继续加载」换成「加载更多」（或收掉）
                self._sync_more_row(item, rec)
            else:
                self._queue_rest(item, rec, end)
            self.viewport().update()

        QTimer.singleShot(PAGE_TICK, tick)

    # ---------------- 「继续加载 / 加载更多」标记行 ----------------
    def _sync_more_row(self, item: QTreeWidgetItem, rec) -> None:
        """按当前进度刷新底部那条标记行。

        规则（照旧版 `_paint_more` 的优先级）：
          · 还有行没显示 → 只显示「继续加载（还有 N 对没显示）」；
          · 这一份看完了 → 换成「加载更多（往下看 X 以上）」；
          · 已经降到地板   → 收掉。
        """
        row = self._more_row_of(item)
        remain = rec.remain_of(self.side_key())
        floor = rec.floor
        if remain <= 0 and (floor or rec.more_busy is False and rec.dur_done and
                            rec.total_hint and rec.total_hint <= len(self.evs_of(rec))
                            and rec.thr <= MORE_FLOOR):
            # 真到底了
            if row is not None:
                item.removeChild(row)
            return
        if remain <= 0 and rec.thr <= MORE_FLOOR:
            if row is not None:
                item.removeChild(row)
            return
        if row is None:
            row = QTreeWidgetItem(item)
            row.setSizeHint(0, QSize(self.col0_width(), 26))
        row.setData(0, self.ROLE_MORE, True)
        row.setData(0, self.ROLE_OWNER, self.indexOfTopLevelItem(item))
        row.setFont(COL_NAME, self._mono())
        if rec.more_busy:
            row.setText(COL_NAME, "正在加载…")
            row.setForeground(COL_NAME, QColor(C["fg3"]))
            return
        if remain > 0:
            row.setText(COL_NAME, f"继续加载（还有 {remain} 对没显示，每次多显示 {PAGE_SIZE} 对）")
            row.setForeground(COL_NAME, QColor(C["accent"]))
            return
        nxt = rec.thr if rec.thr else (rec.thr_base or 0.0)
        nxt = max(MORE_FLOOR, round(nxt - MORE_STEP, 2))
        row.setText(COL_NAME, f"加载更多（往下看 {nxt:.2f} 以上，越往后越不像）")
        row.setForeground(COL_NAME, QColor(C["accent"]))

    def _more_row_of(self, item: QTreeWidgetItem) -> QTreeWidgetItem | None:
        for i in range(item.childCount()):
            ch = item.child(i)
            if ch.data(0, self.ROLE_MORE):
                return ch
        return None

    def page_more(self, idx: int) -> None:
        """「继续加载」：这一组再多建一页行。"""
        if idx < 0 or idx >= len(self.groups):
            return
        item = self.topLevelItem(idx)
        if item is None:
            return
        rec = self.groups[idx]
        row = self._more_row_of(item)
        if row is not None:
            item.removeChild(row)      # 先摘掉标记行，新行接在它原来的位置
        start = rec.shown
        end = min(start + PAGE_SIZE, len(self.evs_of(rec)))
        self._fill_rows(item, rec, start, end)
        rec.shown = end
        self._sync_more_row(item, rec)
        self.viewport().update()

    def load_more(self, idx: int) -> None:
        """「加载更多」：把这一组的下限降一档，交给页面发请求。"""
        if idx < 0 or idx >= len(self.groups):
            return
        rec = self.groups[idx]
        if rec.more_busy:
            return
        # 还没做「时长优先」那一趟：第一次点击就是那一步
        rec.more_busy = True
        self._sync_more_row(self.topLevelItem(idx), rec)
        self.more_req.emit(idx)

    def more_busy(self, idx: int, busy: bool) -> None:
        """页面在请求在途 / 回来时同步 busy 态（保持标记行文案一致）。"""
        if 0 <= idx < len(self.groups):
            self.groups[idx].more_busy = busy
            item = self.topLevelItem(idx)
            if item is not None and item.isExpanded():
                self._sync_more_row(item, self.groups[idx])

    # ---------------- 交互 ----------------
    def _ev_side_at(self, pos) -> tuple[Evidence | None, str, QModelIndex]:
        """把视口坐标翻译成 (evidence, side, index)。

        side ∈ {"q","h"}：命中的是**哪一侧的缩略图**（q = 查询文件那一侧）。
        这是「两侧独立交互」的唯一入口 —— 单击 / 双击 / 右键 / ✕ 全走这里，
        而不是像以前那样一律当成「这一行」处理（那正是只认右边的根因）。
        """
        idx = self.indexAt(pos)
        if (not idx.isValid() or idx.column() != COL_CMP
                or not idx.parent().isValid()):
            return None, "", idx
        ev = self.ev_at(idx)
        if ev is None:
            return None, "", idx
        r = self.visualRect(idx)
        cells = self.itemDelegate().cells_of(r, self.box)
        sides = ("h", "q") if self.swap else ("q", "h")
        for n, cell in enumerate(cells):
            if cell.contains(pos):
                return ev, sides[n], idx
        return ev, ("h" if self.swap else "q"), idx      # 落在空隙：归左（默认）侧

    def _path_of(self, ev: Evidence, side: str) -> str:
        return ev.path if side == "h" else ev.query_path

    def _kind_of(self, ev: Evidence, side: str) -> str:
        """某一侧的资源类型（Evidence 只带命中侧 kind，查询侧退回通用推断）。"""
        if side == "h":
            return ev.kind
        return ev.query_kind or ev.kind

    def is_query_side(self, path: str) -> bool:
        """这个路径在当前方向下是不是「查询文件」那一侧（供菜单写标题用）。"""
        k = norm_path(path)
        if not k:
            return False
        for rec in self.groups:
            for ev in rec.items + rec.rev:
                if norm_path(ev.query_path) == k:
                    return not self.swap
                if norm_path(ev.path) == k:
                    return self.swap
        return False

    def _on_click(self, item: QTreeWidgetItem, _col: int) -> None:
        if item.data(0, self.ROLE_MORE):
            # 点了标记行：还有没显示的就分页，否则降阈值
            owner = int(item.data(0, self.ROLE_OWNER))
            if 0 <= owner < len(self.groups):
                rec = self.groups[owner]
                if rec.remain_of(self.side_key()) > 0:
                    self.page_req.emit(owner)
                else:
                    self.load_more(owner)
            return
        ev = item.data(COL_NAME, self.ROLE_EV)
        if not isinstance(ev, Evidence):
            return
        # 哪一侧：用按下时记下的坐标判定（itemClicked 不带位置）
        pos = self._press_pos
        if pos is None:
            return
        ev2, side, idx = self._ev_side_at(pos)
        if ev2 is None:
            return
        path = self._path_of(ev2, side)
        if self.side_dead_one(self.rec_of(self.indexAt(pos)), ev2, side):
            return                       # 已删的那一侧不再触发预览
        # 单击 = 顺手把定位框挪到点中的这一格（第二十轮）。
        # 见 `_nav_to_cell`：**按 (行, 侧) 直接落位**，不做路径反查 ——
        # 同一个文件常常既出现在某行的右侧、又出现在另一行的左侧
        # （相似对天然重叠），反查会命中「先遇到的那一行」，把框挪到隔壁。
        self._nav_to_cell(idx, side)
        # 单击延迟 CLICK_DELAY：期间若来双击就取消预览（旧版 QuickLook 语义）
        self._click_path = path
        self._click_timer.start()
    def _fire_preview(self) -> None:
        if self._click_path:
            # 位置**已经在 `_on_click` 里按 (行, 侧) 精确落好了**（第二十轮）——
            # 这里不再走「拿路径反查」那一遍。原因见 `_nav_to_cell`：
            # 路径匹配对「同一个文件同时出现在多行」是有歧义的，会把定位框
            # 挪到隔壁行；而鼠标点击本来就知道点的是哪一格，没有理由反查。
            #
            # ⚠️ 「预览一发生，方向键就归我们管」这条保证仍然留在这里
            # （第十七轮的契约）。第二十轮把「落位」挪给 `_on_click` 时曾顺手
            # 删掉它，真机探针立刻报「预览后开始接管方向键」失败 ——
            # 那条链路平时由 `_nav_to_cell` 兜住，可真机测试就是用来抓这种
            # 「顺手删掉一条保证」的，不能只靠上游碰巧设过。
            self.preview_nav_active = True
            # ⚠️ **必须主动把键盘焦点抢到树上来**（真机探针抓出来的）。
            # 页面外层是一个 QScrollArea（`ScrollPage`），鼠标点视口之后
            # 焦点会被那个滚动区拿走 —— 于是方向键去滚页面，预览一动不动。
            # 这一步是把焦点从滚动区拉回树上，不然整个功能静默失效。
            self.setFocus(Qt.MouseFocusReason)
            self.preview_req.emit(self._click_path)
            self._click_path = ""

    def _sync_nav_to(self, path: str) -> None:
        """把导航位置对齐到某个路径 —— **按路径反查**（只此一处，且尽量少用）。

        ⚠️ 这个口径天然有歧义，第二十轮起鼠标路径都不再走它：
        一张命中图常常同时是好几行（甚至别的行的查询侧）的成员，反查会命中
        **先遇到的那一行/那一侧**，于是「点的是第 3 行右边、框却跳到第 1 行左边」。
        知道 (行, 侧) 的地方（单击 / 右键 / 双击）一律改走 `_nav_to_cell`；
        这里只留给「手上只有一条路径」的场合（`begin_preview_nav`）。

        同一对资源里两侧的路径可能都指向同一个文件（极少见），
        那就保留现在的侧不动。
        """
        k = norm_path(path)
        if not k:
            return
        rows = self._nav_rows()
        old_row, old_side = self._nav_row, self._nav_side
        for n, it in enumerate(rows):
            ev = it.data(COL_NAME, self.ROLE_EV)
            if not isinstance(ev, Evidence):
                continue
            if norm_path(ev.query_path) == k:
                self._nav_row, self._nav_side = n, "q"
                self.preview_nav_active = True
                self._repaint_nav(old_row, old_side)
                return
            if norm_path(ev.path) == k:
                self._nav_row, self._nav_side = n, "h"
                self.preview_nav_active = True
                self._repaint_nav(old_row, old_side)
                return
        # 没在明细里找到（例如从右键菜单预览了别的路径）：作废位置，下次重定位
        self.preview_nav_active = True
        self.reset_preview_nav()
        self._repaint_nav(old_row, old_side)

    def _nav_to_cell(self, index, side: str) -> None:
        """把定位框挪到 `index` 这一行的 `side` 那一侧（第二十轮）。

        与 `_sync_nav_to(path)` 的分工：那个是「手上只有一条路径、劳驾反查」，
        这个是「鼠标本来就知道点的是哪一格，直接落位」。

        ⚠️ 为什么必须存在（用户报「对比列右键点缩略图，定位框没有转移到
        对应的左侧或右侧」）：右键菜单只管弹菜单，从来不动 `_nav_row` /
        `_nav_side`；而菜单里的删除/预览是**按侧**作用于右键那一个文件的，
        `Delete` 键却作用于**定位框那一侧**。两者不同步时，「右键看一眼、
        再按 Delete」删掉的就是另一格 —— 这是会真丢文件的错位，不是观感问题。

        `index` 是 `_ev_side_at` 已经算好的那一格（第 0 列的明细行），
        所以这里不重做命中判定，只负责记位置 + 叫重绘。
        """
        if index is None or not index.isValid():
            return
        it = self.itemFromIndex(index)
        if it is None:
            return
        rows = self._nav_rows()
        if it not in rows:
            return                      # 顶层候选行 / 「加载更多」标记行：没有可定位的格
        old_row, old_side = self._nav_row, self._nav_side
        self._nav_row = rows.index(it)
        self._nav_side = side or self._default_side()
        self.preview_nav_active = True
        # 定位框是 delegate 现画的，不跟 setCurrentItem 走 → 必须自己叫重绘
        # （跨行时 Qt 会因选中态变化重绘，行内横移则一次都不会画）。
        self._repaint_nav(old_row, old_side)

    # ---------------- 方向键调预览（第十五轮 / 第十六轮） ----------------
    # 用户需求（第十五轮）：「点击 QuickLook 预览后，上下左右方向键能调整
    #   QuickLook 预览资源」。
    # 用户需求（第十六轮）：「空格为预览，再次空格退出预览；左列点左键是
    #   上一行的右列，右列点右键是下一行的左列」（原来到边界是不动的）。
    #
    # 键位（经确认）：
    #   ↑/↓  同样的一侧，换到上一行 / 下一行
    #   ←/→  **跨行游走**（第十六轮改）：把「左列→右列→左列…」看成一维序列
    #         · 查询侧（左列）按 ←  →  上一行的命中侧（右列）
    #         · 命中侧（右列）按 →  →  下一行的查询侧（左列）
    #         同一行内部的左右互跳仍然保留（查询侧按 → = 本行命中侧）
    #   Space 预览；预览中再按 Space 退出预览
    #   Esc   退出预览导航（方向键还给列表）
    #
    # ⚠️ 为什么左右键要走「两侧」而不是「上一列/下一列」：
    # 这一版的表格是「候选文件夹 → 明细对」的树，一行 = **一对**相似资源
    # （左边查询文件、右边命中文件），两个缩略图**各自可独立预览**（第 629 行
    # `_ev_side_at` 就是为此而生的）。所以「左右」在这张表里的自然含义是
    # 「在这两个图之间横跳」，不是「在列之间走」—— 列 1/2/3 是状态/分数/文件名，
    # 对预览毫无意义。
    #
    # ⚠️ 为什么不再「仅预览后接管」（第十七轮）：
    # 旧口径是「没预览过就把方向键让给列表」。用户反馈想「还没打开预览就能
    # 先定位、再按空格预览」，所以门槛去掉了 —— 方向键随时能定位，
    # 只是**没在预览时只移动定位、不启动 QuickLook**（由页面的
    # `_on_nav_moved` 判断 `_preview_path` 决定），空格才真去预览。
    # 代价（有意）：空格不再切换选中项、←→ 不再折叠展开。

    def preview_step(self, dy: int, dx: int) -> str:
        """按方向键推进「当前预览位置」，返回该预览的路径（无可动时返回 ""）。

        纯计算，**不发请求** —— 由页面决定要不要真去调 QuickLook
        （这样测试可以只验位置推进，不启动外部进程）。

        位置用 `(行号, 侧)` 表示：
          · 行号 = 扁平化后的**明细行**序号（顶层候选行和「加载更多」标记行都跳过，
            它们没有可预览的两个缩略图）
          · 侧 = "q"（查询文件）或 "h"（命中文件），与 `_path_of` 的口径一致

        横向（`dx`）的走法（第十六轮）：
          把每一行看成 [左列 q][右列 h]，整体串成一维链
          `q0 h0 q1 h1 q2 h2 …`，← 就是沿这条链后退一格、→ 前进一格。
          于是「左列按 ←」自然落到上一行的右列，「右列按 →」落到下一行的左列。
          到两头就停住（不回绕）—— 回绕会让「按错了还越跑越远」。
        """
        rows = self._nav_rows()
        if not rows:
            return ""
        # 记下改动前的位置 —— 定位框是画在 delegate 里的（见 `nav_side_at`），
        # 改完位置必须自己叫重绘，否则行内横移时框不动（见 `_repaint_nav`）。
        old_row, old_side = self._nav_row, self._nav_side
        # 首次按键（还没定位过）：落点 = 当前选中行，没有选中就用第一行
        if self._nav_row is None:
            cur = self.currentItem()
            self._nav_row = rows.index(cur) if cur in rows else 0
            self._nav_side = self._default_side()
        else:
            if dy:
                # 纵向：同样的一侧换行。到顶/到底时位置不动，但仍要保证
                # 那一行是可见的（用户连按到底时不该出现"定位框在屏幕外"）。
                self._nav_row = max(0, min(len(rows) - 1, self._nav_row + dy))
                if self._nav_row != old_row:
                    self.scrollToRowVisible(rows[self._nav_row])
            elif dx:
                self._walk_h(rows, dx)

        item = rows[self._nav_row]
        ev = item.data(COL_NAME, self.ROLE_EV)
        if not isinstance(ev, Evidence):
            return ""
        # 当前侧没文件就退回另一侧，避免推出一个空预览
        side = self._nav_side
        if not self._side_path(item, side):
            side = "h" if side == "q" else "q"
            self._nav_side = side
        path = self._side_path(item, side)

        # 同步选中行，让用户看得见「现在定位的是哪一行」。
        # ⚠️ 打闸门：这次 `setCurrentItem` 是**导航自己**干的，
        # 不能让 `_on_current_changed` 反手把 `_nav_side` 冲成默认侧
        # （那会让「→ 跨到下一行**查询侧**」这种组合失效）。
        self._nav_syncing = True
        try:
            self.setCurrentItem(item)
            self.scrollToRowVisible(item)
        finally:
            self._nav_syncing = False
        # ⚠️ 必须自己叫重绘（第十七轮修的 bug）：
        # 行内横移时 `item` 没变，`setCurrentItem` 是 no-op ——
        # Qt 既不发 `currentItemChanged` 也不会重绘那一行，于是
        # 「跨行时定位框跟着走、行内左右按了框不动」。
        self._repaint_nav(old_row, old_side)
        return path

    def scrollToRowVisible(self, item) -> None:
        """把明细行滚进视野 —— 连同它的**父卡片**一起。

        为什么要单独一个方法：`scrollToItem(item)` 只保证 item 本身可见。
        明细行在展开的父项下面，如果父卡片整体在视口上方（用户在比较第 5 张卡
        的第 3 行），Qt 有时只把子项拖进来，卡片标题就滚没了，看着像"跳行了"。
        这里先把父项 EnsureVisible，再 EnsureVisible 子项 —— 两步都很便宜。
        """
        if item is None:
            return
        p = item.parent()
        if p is not None:
            self.scrollToItem(p, QAbstractItemView.EnsureVisible)
        self.scrollToItem(item, QAbstractItemView.EnsureVisible)

    def _walk_h(self, rows: list, dx: int) -> None:
        """横向走一格（第十六轮）：把 [q][h] 串成一维链，← 退一步 / → 进一步。

        ⚠️ 两个必须处理的细节：
        1. **目标格可能是空的**（反向明细里 `query_path` 常为空）。落到空格上
           就继续沿同方向走，直到踩到有文件的格，或者走到头。
           只走一步的话，用户会发现「按了没反应」—— 其实位置动了，只是那格没文件。
        2. **到两头就停住，不回绕。** 回绕看着聪明，实际会让用户误以为
           「按一下怎么跑那么远」，尤其连按的时候。
        """
        n = len(rows)
        r, s = self._nav_row, self._nav_side
        for _ in range(2 * n + 2):          # 最多绕一圈多点，防死循环
            if dx > 0:
                if s == "q":                # 本行内：q → h
                    s = "h"
                else:                       # 出本行：h → 下一行 q
                    if r + 1 >= n:
                        return              # 到底了，停住
                    r, s = r + 1, "q"
            else:
                if s == "h":                # 本行内：h → q
                    s = "q"
                else:                       # 出本行：q → 上一行 h
                    if r - 1 < 0:
                        return              # 到顶了，停住
                    r, s = r - 1, "h"
            if self._side_path(rows[r], s):
                self._nav_row, self._nav_side = r, s
                return
        return

    def _nav_rows(self) -> list:
        """可预览的明细行（扁平顺序）：跳过顶层候选行与「加载更多」标记行。"""
        out = []
        for i in range(self.topLevelItemCount()):
            top = self.topLevelItem(i)
            for j in range(top.childCount()):
                ch = top.child(j)
                if ch.data(0, self.ROLE_MORE):
                    continue
                if isinstance(ch.data(COL_NAME, self.ROLE_EV), Evidence):
                    out.append(ch)
        return out

    def _default_side(self) -> str:
        """刚接管时的默认侧：和 `_ev_side_at` 的「落在空隙归左」保持一致。"""
        return "h" if self.swap else "q"

    def _side_path(self, item: QTreeWidgetItem, side: str) -> str:
        ev = item.data(COL_NAME, self.ROLE_EV)
        if not isinstance(ev, Evidence):
            return ""
        return self._path_of(ev, side)

    def _on_current_changed(self, cur, _prev) -> None:
        """当前行被**外部**改动时，把导航位置跟过去（第十七轮）。

        为什么需要：导航位置现在是「记住」的（`current_preview_path` 会写回）。
        如果用户不去按方向键，而是**直接用鼠标点了第 5 行**，位置还停在第 2 行，
        接着按空格就会预览第 2 行 —— 「点这行却预览那行」，很难受。

        所以这里让「行」跟随选中行；**侧不变**（保持「同一侧换行」的手感），
        没定过侧就用默认侧。

        ⚠️ 必须挡掉导航自己 `setCurrentItem` 引发的那次回调（`_nav_syncing`），
        以及「选中了顶层候选行 / 「加载更多」标记行」的情况（它们不在 `_nav_rows` 里）。
        """
        if self._nav_syncing or cur is None:
            return
        rows = self._nav_rows()
        if cur not in rows:
            return
        old_row, old_side = self._nav_row, self._nav_side
        self._nav_row = rows.index(cur)
        if not self._nav_side:
            self._nav_side = self._default_side()
        # 位置动了 → 定位框要跟过来（选中态重绘只覆盖行背景，框是 delegate 画的）
        self._repaint_nav(old_row, old_side)

    def nav_side_at(self, index) -> str:
        """当前定位落在这一行吗？是则返回定位的侧（`"q"`/`"h"`），否则 `""`。

        给 delegate 画「定位框」用（第十七轮）。为什么要画：Delete 是**按侧**
        生效的（只删定位的那一侧那一个文件），如果只有整行高亮、看不出是哪一侧，
        用户就可能删错。所以定位的那一格要有明确的描边。

        成本：每次 paint 调一次，`_nav_rows()` 是 O(明细行数)（分页后 ≤ 几十行），
        可接受；不值得为它引入缓存。
        """
        if not self.preview_nav_active or self._nav_row is None:
            return ""
        rows = self._nav_rows()
        if not (0 <= self._nav_row < len(rows)):
            return ""
        it = self.itemFromIndex(index)
        if it is None or it is not rows[self._nav_row]:
            return ""
        return self._nav_side or self._default_side()

    def _repaint_nav(self, old_row, old_side) -> None:
        """导航位置变了 → 重绘受影响的行（旧位置行 + 新位置行）。

        为什么必须手动叫：定位框**不是选中态**，是 delegate 里现画的
        （`ThumbDelegate.paint` → `nav_side_at`）。所以它不会跟着
        `setCurrentItem` 自动重绘：

          · **跨行**时 item 变了，Qt 因为选中态变化会重绘那两行 → 看着正常；
          · **行内横移**（`q ⇄ h`）时 item **没变**，`setCurrentItem` 是
            no-op，一次重绘都没有 → 框停在原来的格子上（用户报的 bug）。

        只重绘涉及的两行（不是整屏刷），连按时不会闪。
        """
        if (old_row, old_side) == (self._nav_row, self._nav_side):
            return
        rows = self._nav_rows()
        vp = self.viewport().rect()
        touched = False
        for r in (old_row, self._nav_row):
            if r is None or not (0 <= r < len(rows)):
                continue
            rect = self.visualItemRect(rows[r])
            if not rect.isValid():
                continue        # 行被折叠 / 还没布局出来，没有可重绘的区域
            # 定位框描在缩略图外侧（`cell.adjusted(-2, -2, 2, 2)`、线宽 2），
            # 四周多给几个像素，免得框的外沿被裁掉留下残影。
            self.viewport().update(rect.adjusted(-4, -4, 4, 4).intersected(vp))
            touched = True
        if not touched:
            # 拿不到行矩形（折叠 / 未布局）：退回整屏刷，宁可多刷也不能漏。
            self.viewport().update()

    def reset_nav_to_start(self) -> None:
        """作废位置并重新指到「第一行 · 默认侧」（第十七轮）。

        与 `reset_preview_nav` 的区别：那个是「作废、等下次按键再定位」，
        这个是「作废并立刻给一个落点」—— 用在「换了结果 / 勾了对调」之后，
        让定位框**马上**有个可见的落点，而不是空着等用户按键
        （`current_preview_path` 本来就会兜底到第一行，让兜底可见更诚实）。
        """
        self.reset_preview_nav()
        self._nav_row = 0
        self._nav_side = self._default_side()
        self.viewport().update()

    def reset_preview_nav(self) -> None:
        """作废导航位置（退出预览 / 换了数据集时调）。"""
        self._nav_row = None
        self._nav_side = ""

    def keyPressEvent(self, ev) -> None:
        """方向键定位 / 空格预览 / Delete 删除（第十七轮起**默认就接管**）。

        键位：
          · `↑` / `↓`  同侧换行
          · `←` / `→`  跨行游走（一维链，见 `preview_step`）
          · `空格`     预览 / 再按一次退出预览
          · `Delete`   把**当前定位那一侧**的文件移入回收站，然后往下挪一格
          · `Esc`      退出预览（若有；不关 QuickLook 窗口以外的任何东西）

        ⚠️ **口径之变（第十七轮）**：第十五、十六轮是「必须先预览过才接管」，
        没预览时空格/方向键都放行给列表。用户要求「还没打开预览就能定位方向、
        按空格预览」，所以这个门槛去掉了 —— `preview_nav_active` 默认为 True。

        代价要说清楚（有意为之，不是漏了）：
          · `空格` 不再切换选中项（多选请用鼠标框选）
          · `←` / `→` 不再折叠/展开候选行（点行首三角即可）
          · `↑` / `↓` 仍会移动当前行（`preview_step` 里 `setCurrentItem`），
            所以「选一行再右键」这条老路还在。
        若哪天要临时把键盘还给列表，把 `preview_nav_active` 置 False 即可。
        """
        if not self.preview_nav_active:
            # 临时交还键盘（目前没有默认入口，留给后续/测试用）
            return super().keyPressEvent(ev)
        key = ev.key()
        if key == Qt.Key_Escape:
            # Esc：退出预览（关不掉 QuickLook 窗口时的唯一办法是重发路径，
            # 那条逻辑在页面的 `_on_preview_leave` 里）。
            self.preview_leave.emit()
            ev.accept()
            return
        if key == Qt.Key_Space:
            # 空格：预览 / 再按一次退出预览（第十六轮）
            self.preview_toggle.emit()
            ev.accept()
            return
        if key == Qt.Key_Delete:
            # Delete：删除当前定位那一侧的文件（第十七轮）
            self.delete_nav_req.emit()
            ev.accept()
            return
        dy = dx = 0
        if key == Qt.Key_Up:
            dy = -1
        elif key == Qt.Key_Down:
            dy = 1
        elif key == Qt.Key_Left:
            dx = -1
        elif key == Qt.Key_Right:
            dx = 1
        else:
            return super().keyPressEvent(ev)
        # ⚠️ 一个可预览的明细行都没有（卡片全折叠着 / 只有顶层候选行）：
        # 必须把方向键**交还给列表**。否则事件被我们 accept 掉、又没有任何
        # 可导航目标 —— 表现就是「在卡片列表里按上下没反应、也不滚动」。
        if not self._nav_rows():
            return super().keyPressEvent(ev)
        path = self.preview_step(dy, dx)
        if path:
            # ⚠️ 这里**只报告「定位动了」**，不再等于「去预览」——
            # 页面会看「当前是否正在预览」决定是切换预览对象还是只更新状态栏
            # （第十七轮：未预览时方向键只定位，空格才预览）。
            self.preview_nav.emit(path)
        ev.accept()

    def current_preview_path(self) -> str:
        """当前导航位置对应的路径；还没定位过时给出「当前选中行 / 第一行的默认侧」。

        空格预览、Delete 删除都用它 —— 用户可能**从没按过方向键**就直接按空格，
        这时得有个合理的落点（当前选中行 / 第一行），而不是空。

        ⚠️ 顺手把这次解析出的位置**记回去**（第十七轮）：这样「空格 / Delete
        实际作用的那一格」与 `_nav_row` / `_nav_side` 永远一致 ——
        状态栏显示的侧、以及删完之后要挪的那一格，才不会跟真实对象对不上。
        """
        rows = self._nav_rows()
        if not rows:
            return ""
        r = self._nav_row
        if r is None:
            cur = self.currentItem()
            r = rows.index(cur) if cur in rows else 0
            s = self._default_side()
        else:
            s = self._nav_side or self._default_side()
        r = max(0, min(len(rows) - 1, r))       # 行数变少时夹住
        item = rows[r]
        if not self._side_path(item, s):
            s = "h" if s == "q" else "q"        # 这一侧没文件就退回另一侧
        old_row, old_side = self._nav_row, self._nav_side
        self._nav_row, self._nav_side = r, s    # 记回去，保证口径一致
        # 兜底可能把侧翻过来（这一侧没文件）→ 定位框得跟着翻
        self._repaint_nav(old_row, old_side)
        return self._side_path(item, s)

    def current_nav_side(self) -> str:
        """当前定位的侧（`"q"` / `"h"`）；还没定位过就按「当前选中行 · 默认侧」算。

        和 `current_preview_path()` 用同一套兜底口径，保证状态栏显示的侧
        跟按下空格/Delete 实际作用的侧**一致**（不一致会让人删错文件）。
        """
        s = self._nav_side
        if not s:
            s = self._default_side()
        # 这一侧没文件就退回另一侧 —— 与 preview_step 的兜底一致
        rows = self._nav_rows()
        r = self._nav_row
        if rows:
            r = 0 if r is None else max(0, min(len(rows) - 1, r))
            if not self._side_path(rows[r], s):
                s = "h" if s == "q" else "q"
        return s

    def begin_preview_nav(self, path: str = "") -> None:
        """进入预览导航态（空格预览成功、或单击预览时调）。"""
        if path:
            self._sync_nav_to(path)
        self.preview_nav_active = True

    def _on_dbl(self, item: QTreeWidgetItem, _col: int) -> None:
        """双击**某一侧** = 在资源管理器中定位那个文件（旧版 `_on_row_dbl` 语义）。

        单击缩略图才是 QuickLook 预览 —— 见 `_on_click` / `_fire_preview`。
        """
        self._click_timer.stop()
        self._click_path = ""
        if item.data(0, self.ROLE_MORE):
            return
        ev = item.data(COL_NAME, self.ROLE_EV)
        if not isinstance(ev, Evidence):
            return
        pos = self._press_pos
        ev2, side, _idx = self._ev_side_at(pos) if pos is not None else (ev, "h", None)
        if ev2 is None:
            return
        self.reveal_req.emit(self._path_of(ev2, side))

    def _on_menu(self, pos) -> None:
        item = self.itemAt(pos)
        if item is None:
            return
        ev = item.data(COL_NAME, self.ROLE_EV)
        if not isinstance(ev, Evidence):
            return
        # 右键要点（用户第五轮「多选后右键选择删除」）：
        # **不要**无条件 setCurrentItem —— 那会把已拉出的多选清掉，
        # 于是「多选后右键」永远只剩一行，批量删除入口就没了。
        # 只有点在这一批之外的行时，才把选择权交给这一行。
        if not item.isSelected():
            self.setCurrentItem(item)
        ev2, side, idx = self._ev_side_at(pos)
        if ev2 is None:
            return
        # 右键也要把定位框挪到点中的那一格（第二十轮）—— 见 `_nav_to_cell`：
        # 菜单里的删除是**按侧**作用于右键的那一个文件，`Delete` 键作用于
        # **定位框那一侧**，两者不同步就会出现「右键看了 A，按 Delete 删了 B」。
        # 注意这一步**不碰选择**（下面那批多选要原样保留，删除入口靠它）。
        self._nav_to_cell(idx, side)
        self.menu_req.emit(self.viewport().mapToGlobal(pos),
                           self._path_of(ev2, side), self._kind_of(ev2, side))

    def _on_batch(self, _gen, _items) -> None:
        self.viewport().update()

    # ---------------- 鼠标：悬停 / 删除按钮 / 拖拽多选 ----------------
    def mouseMoveEvent(self, ev):
        idx = self.indexAt(ev.position().toPoint())
        if idx != self._hover:
            self._hover = idx
            self.viewport().update()
        super().mouseMoveEvent(ev)

    def leaveEvent(self, ev):
        if self._hover.isValid():
            self._hover = QModelIndex()
            self.viewport().update()
        super().leaveEvent(ev)

    def del_btn_rect(self, index: QModelIndex, side: str) -> QRect:
        """某一侧右上角 ✕ 的命中框（与 delegate 里画的位置严格一致）。"""
        r = self.visualRect(index)
        cells = self.itemDelegate().cells_of(r, self.box)
        n = 0 if side == ("h" if self.swap else "q") else 1
        return self.itemDelegate().del_rect(cells[n])

    def mousePressEvent(self, ev):
        pos = ev.position().toPoint()
        self._press_pos = pos
        # 先记按下项（双击事件里 itemDoubleClicked 的 item 可能已被重建）
        self._press_item = self.itemAt(pos)
        if ev.button() == Qt.LeftButton:
            item = self.itemAt(pos)
            if item is not None and not item.data(0, self.ROLE_MORE):
                evobj, side, idx = self._ev_side_at(pos)
                if evobj is not None and idx.isValid() and idx == self._hover:
                    if self.del_btn_rect(idx, side).contains(pos):
                        rec = self.rec_of(idx)
                        if self.side_dead_one(rec, evobj, side):
                            return          # 这一侧已删：✕ 不响应
                        self.delete_req.emit(self._path_of(evobj, side))
                        return
        super().mousePressEvent(ev)

    def dropEvent(self, ev):
        """外部文件拖进来 → 批量删除。

        ⚠️ 用户第五轮纠正了语义：「还是不支持拖拽多选统一删除【实现错误 是右键保留
        多选后右键选择删除】」—— 也就是**多选入口靠拖拽框选（橡胶带）**，
        **删除入口靠右键菜单**，而不是「把行拖出去＝删除」。
        所以这里只处理**外部拖入**的 URL；内部拖拽的 batch-delete 不再触发
        （内部拖拽仍然允许，但如果拖回自己身上不当删除用）。
        删除一律走 delete_to_bin（回收站），「回收站里找不着」不会再发生。
        """
        paths = []
        if ev.source() is not self:
            md = ev.mimeData()
            if md.hasUrls():
                for u in md.urls():
                    p = u.toLocalFile()
                    if p:
                        paths.append(p)
        if paths:
            self.deletes_req.emit(paths)
            ev.acceptProposedAction()
            return
        ev.ignore()

    def startDrag(self, actions) -> None:
        """内部拖拽：载荷 = 选中行的文件路径（URL）。

        Qt 默认拖的是「行索引」，外部（回收站/资源管理器）不认；这里塞成 URL
        列表，拖到回收站或别的程序都能直接用。
        """
        paths = self.selected_paths()
        if not paths:
            return
        from PySide6.QtCore import QMimeData, QUrl
        from PySide6.QtGui import QDrag
        md = QMimeData()
        md.setUrls([QUrl.fromLocalFile(p) for p in paths])
        drag = QDrag(self)
        drag.setMimeData(md)
        drag.exec(Qt.MoveAction)

    def selected_paths(self) -> list:
        """当前选中的所有明细行的文件路径（去重）。"""
        out, seen = [], set()
        for it in self.selectedItems():
            if it.data(0, self.ROLE_MORE):
                continue
            ev = it.data(COL_NAME, self.ROLE_EV)
            if isinstance(ev, Evidence):
                for p in (ev.query_path, ev.path):
                    k = norm_path(p)
                    if p and k not in seen:
                        seen.add(k)
                        out.append(p)
        return out

    def selected_evs(self) -> list:
        """当前选中的所有明细行的 Evidence。"""
        out = []
        for it in self.selectedItems():
            if it.data(0, self.ROLE_MORE):
                continue
            ev = it.data(COL_NAME, self.ROLE_EV)
            if isinstance(ev, Evidence):
                out.append(ev)
        return out

    def selected_sides(self) -> tuple[list, list]:
        """当前多选集合**分侧**展开：返回 (左列路径列表, 右列路径列表)。

        用户第六轮明确：「多选后右键选择删除 得支持统一删除左边 和 统一删除右边」。
        左/右以**当前显示顺序**为准（`swap=False` 时左=查询文件、右=命中文件；
        点过「交换」后互换），这样菜单里的「左边/右边」与用户眼睛看到的一致。
        各自去重、保持选中顺序。
        """
        left, right = [], []
        seen_l, seen_r = set(), set()
        for ev in self.selected_evs():
            lp = ev.path if self.swap else ev.query_path
            rp = ev.query_path if self.swap else ev.path
            kl = norm_path(lp)
            kr = norm_path(rp)
            if lp and kl not in seen_l:
                seen_l.add(kl)
                left.append(lp)
            if rp and kr not in seen_r:
                seen_r.add(kr)
                right.append(rp)
        return left, right

    def dragEnterEvent(self, ev):
        if ev.mimeData().hasUrls() or ev.source() is self:
            ev.acceptProposedAction()
            return
        super().dragEnterEvent(ev)

    def dragMoveEvent(self, ev):
        if ev.mimeData().hasUrls() or ev.source() is self:
            ev.acceptProposedAction()
            return
        super().dragMoveEvent(ev)

    def prefetch(self, idx: int, limit: int = THUMB_INFLIGHT) -> None:
        """给某一组的明细行排缩略图帧（展开前预热，旧版 _prefetch_thumbs）。"""
        if idx < 0 or idx >= len(self.groups):
            return
        rec = self.groups[idx]
        keys = []
        for ev in self.evs_of(rec)[:60]:
            keys.append(thumb_key(ev.path, ev.fid))
            keys.append(thumb_key(ev.query_path, ev.query_fid))
        # 按 2 倍边长请求，放大到大图模式才不糊（见 thumb_req_box）
        if keys:
            self.engine.request(keys[:limit], thumb_req_box(self.box))


# ============================================================
# 小工具
# ============================================================
def ev_key(ev: Evidence) -> tuple:
    """一对 evidence 的稳定键：两路径排序后成对 —— 与方向无关。"""
    a, b = norm_path(ev.query_path), norm_path(ev.path)
    return (a, b) if a <= b else (b, a)


def thumb_key(path: str, fid: str) -> str:
    return f"fid:{fid}" if fid else f"p:{norm_path(path)}"


# 时长表由页面注入（这里放模块级引用，供 delegate/行构建用）
_META_DUR: dict = {}


def dur_pair_of(ev: Evidence) -> tuple[float, float]:
    """一条 evidence 两侧的时长（秒）。0 = 未知。

    优先用后端 `_pair_dict` 自带的 `query_dur` / `dur`，没有再退回页面那份
    时长表（`/api/folder_match_more` 的 `durs` 会灌进 `_META_DUR`）。
    两条来源都要，是因为「加载更多」只翻一页，老那批行只有时长表里有值。
    """
    qd = float(getattr(ev, "query_dur", 0.0) or 0.0)
    td = float(getattr(ev, "dur", 0.0) or 0.0)
    if not qd:
        qd = float(_META_DUR.get(norm_path(ev.query_path)) or 0.0)
    if not td:
        td = float(_META_DUR.get(norm_path(ev.path)) or 0.0)
    return qd, td


def dur_close(ev: Evidence) -> bool:
    qd, td = dur_pair_of(ev)
    if not qd or not td:
        return False
    return abs(qd - td) <= CLOSE_DUR_TOL


def undupe_evs(evs: list) -> list:
    """去掉「左右对调」的镜像行：(a,b) 与 (b,a) 是同一对，只留先出现的那条。

    后端（第二十三轮起）在 `exclude_self` 时已经做过同样的去重，这里再兜一遍：
      ① 老后端没重启时仍然会回镜像行；
      ② 「加载更多」降阈值后重新取一页，同一对可能从两个方向各回来一次。
    """
    seen = set()
    out = []
    for e in evs:
        a, b = norm_path(e.query_path), norm_path(e.path)
        k = (a, b) if a <= b else (b, a)
        if k in seen:
            continue
        seen.add(k)
        out.append(e)
    return out


# ============================================================
# 页面
# ============================================================
class MatchPage(ScrollPage):
    """功能二页面。"""

    def __init__(self, ctx, parent=None):
        super().__init__(TITLE_ALL, MODE_SUBS[MODE_ALL])
        self.ctx = ctx
        self.folder = None
        self.kind = None
        self.recursive = False
        self.min_score = 0.82
        self.max_q = 12
        self.min_files = 3
        self.limit = 30
        self.encode_missing = True
        # 视频多帧比对（备用方案，默认关）：每个文件用索引里的多帧向量、
        # 分数改成「时间对齐后的逐帧余弦均值」。不开就是原来的单帧代表向量，
        # 一个字节都不变。
        self.multi_frame = False
        self._busy = False
        # ---- 三种模式（第二十二轮）----
        # 拖 2 个 = 只比这两个；拖 1 个 = 看当前模式：
        #   全库 → 查库；文件夹:文件夹 → 等第二个；自查 → 夹内两两比。
        self.pair: tuple[str, str] | None = None
        self.want_pair = False
        self.want_self = False
        # 模式 + 每模式独立选项缓存（key = "all"/"pair"/"self"）
        self._mode_label = MODE_ALL
        self._mode_id = MODE_IDS[MODE_ALL]
        self._opts: dict[str, dict] = {}
        # 正在「灌配置/灌缓存」时为真：此时各回调不要写日志、不要重复落盘
        self._opts_applying = False
        # 当前正在 QuickLook 里预览的路径（空串 = 没在预览）。
        # 空格「退出预览」要靠它：QuickLook 只支持「对同一文件再调一次 = 关掉」，
        # 所以必须记着上次预览了谁（第十六轮）。
        self._preview_path = ""
        self._engine = ThumbEngine(self._load_thumb, parent=self)
        self._meta = _META_DUR
        self._build()
        # 双夹相关控件的初始态：对手夹槽位与按钮行都收起，标题为单夹语义。
        # 必须在 _build() 之后 —— seg_mode / row_pair 都是那时才建的。
        self._sync_pair_ui()
        self._sync_mode_ui()

    # ---------------- 缩略图 loader（工作线程内跑）----------------
    def _load_thumb(self, key: str, box: int) -> QPixmap | None:
        from PySide6.QtGui import QImage
        kind, _, val = key.partition(":")
        if kind == "fid" and val:
            base = self._api()
            try:
                raw = A.api_bytes(f"{base}/api/thumb/{val}?size={box}", 20)
            except Exception:
                return None
            img = QImage()
            if not img.loadFromData(raw):
                return None
            if img.width() > box or img.height() > box:
                img = img.scaled(box, box, Qt.KeepAspectRatio,
                                 Qt.SmoothTransformation)
            return QPixmap.fromImage(img)
        # 本地路径兜底
        try:
            from PIL import Image
            im = Image.open(val)
            im.thumbnail((box, box))
            im = im.convert("RGBA")
            data = im.tobytes("raw", "RGBA")
            img = QImage(data, im.width, im.height, QImage.Format_RGBA8888)
            return QPixmap.fromImage(img.copy())
        except Exception:
            return None

    def _api(self) -> str:
        return self.ctx.api_url()

    # ---------------- 构建 ----------------
    def _build(self):
        ctx = self.ctx

        # ---- 卡片1：查询范围 ----
        self.c_head = Card("查询范围")

        # ---- 模式切换（第十一轮加，第二十二轮扩成三个）----
        # 用户反馈「双夹只是摆设，没有入口」：原来拖一个文件夹就立刻
        # start()，用户根本没有机会拖第二个（拖拽是一次性动作 —— 松手
        # 就跑完了，要等第二次拖只能看到结果已经出来）。
        # 解法不是改掉「拖一个就跑」的手感，而是加一个显式的模式开关。
        self.seg_mode = Segmented(MODES, MODE_ALL)
        self.seg_mode.changed.connect(self._on_mode)
        self.seg_mode.tip_item(
            MODE_ALL,
            "拖入 1 个文件夹 → 拿它的文件去库里找相似文件夹（候选列表）。")
        self.seg_mode.tip_item(
            MODE_PAIR,
            "拖入 2 个文件夹 → 只对这两个做逐文件比对，不查库、不列候选。\n"
            "可以分两次拖：第一个进查询源，第二个进对手夹，配齐即自动开始。")
        self.seg_mode.tip_item(
            MODE_SELF,
            "拖入 1 个文件夹 → 只在这个文件夹**内部**做两两比对：\n"
            "每个文件列出它在同一个夹里最像的那个（不查库、不跨夹）。")
        self.c_head.body().addWidget(self.seg_mode)

        self.drop = DropArea("把要查的文件夹拖到这里",
                             "拖 1 个 = 拿去库里找相似。",
                             accept_dirs=True)
        self.drop.dropped.connect(self._on_drop)
        self.drop.setToolTip("拖入一个文件夹 → 拿它的文件去匹配库里的其它文件。")
        self.c_head.body().addWidget(self.drop)

        row = QHBoxLayout()
        row.setSpacing(SP_S)
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("待查文件夹…")
        self.path_edit.setReadOnly(True)
        self.path_edit.setToolTip("当前选定的待查文件夹（只读）")
        row.addWidget(self.path_edit, 1)
        self.btn_pick = QPushButton("选择文件夹")
        self.btn_pick.setCursor(Qt.PointingHandCursor)
        self.btn_pick.setToolTip("选一个文件夹作为待查范围")
        self.btn_pick.clicked.connect(self._pick)
        row.addWidget(self.btn_pick)
        self.c_head.body().addLayout(row)

        # ---- 对手夹槽位（「两个文件夹」模式下出现）----
        # 第二个文件夹可以一次拖两个，也可以分两次拖：这里常驻一个可拖入
        # 的槽位，用户把 B 拖到 `peer_drop` 或上面那个大拖拽区都行。
        self.row_pair = QWidget()
        prow2 = QHBoxLayout()
        prow2.setSpacing(SP_S)
        prow2.setContentsMargins(0, SP_S, 0, 0)
        lpair = QLabel("对手夹")
        lpair.setObjectName("FieldLabel")
        prow2.addWidget(lpair)
        self.peer_drop = DropArea("把第二个文件夹拖到这里", "",
                                  accept_dirs=True)
        self.peer_drop.setMinimumHeight(56)
        self.peer_drop.dropped.connect(self._on_peer_drop)
        self.peer_drop.setToolTip("把**第二个**文件夹拖到这里，"
                                  "与上面那个一起做定点比对。")
        prow2.addWidget(self.peer_drop, 1)
        # ⚠️ 必须 setLayout —— 少了这行 `prow2` 只是个没人管的局部对象，
        # `row_pair` 会保持高度 0：状态上 isHidden()==False 看着"显示了"，
        # 但布局不给它分配空间，界面上就是**完全看不见**（踩过，别省）。
        self.row_pair.setLayout(prow2)
        self.c_head.body().addWidget(self.row_pair)

        row3 = QHBoxLayout()
        row3.setSpacing(SP_S)
        self.peer_edit = QLineEdit()
        self.peer_edit.setPlaceholderText("第二个文件夹…")
        self.peer_edit.setReadOnly(True)
        self.peer_edit.setToolTip("定点比对的另一方（只读）")
        row3.addWidget(self.peer_edit, 1)
        self.btn_swap_ab = QPushButton("交换 A/B")
        self.btn_swap_ab.setCursor(Qt.PointingHandCursor)
        self.btn_swap_ab.setToolTip("对调查询源与对手：当前是 A→B，点了变成 B→A。\n"
                                    "（与下面的「对调比较方向」不同：那个只换左右缩略图，"
                                    "不改查询方向。）")
        self.btn_swap_ab.clicked.connect(self._swap_pair)
        row3.addWidget(self.btn_swap_ab)
        self.btn_pair_off = QPushButton("退回全库")
        self.btn_pair_off.setCursor(Qt.PointingHandCursor)
        self.btn_pair_off.setToolTip("退回「文件夹:全库」：拿 A 去库里找相似文件夹")
        self.btn_pair_off.clicked.connect(self._exit_pair)
        row3.addWidget(self.btn_pair_off)
        self.row_pair_btns = QWidget()
        self.row_pair_btns.setLayout(row3)
        self.c_head.body().addWidget(self.row_pair_btns)

        # 查询集 / 目录 / 去除集（与网页端同一套范围语义；空 = 全库）
        self.scope = ScopeBar(ctx, key="scope_match")
        self.c_head.body().addWidget(self.scope)
        self.scope.bind_prefs()

        # 双夹模式下的失效提示：ScopeBar 被禁用后视觉上几乎看不出差别
        # （暗色主题下禁用态只是文字变灰），用户会以为它还能用。
        # 加一行明确说明，比让用户自己发现「怎么点了没反应」好。
        self.lbl_scope_off = QLabel("定点比对已锁定范围：只用下面这两个文件夹，"
                                    "查询集 / 目录 / 去除集暂不生效")
        self.lbl_scope_off.setObjectName("CardHint")
        self.lbl_scope_off.setWordWrap(True)
        self.lbl_scope_off.hide()
        self.c_head.body().addWidget(self.lbl_scope_off)

        self.add(self.c_head)

        # ---- 卡片2：比对选项 ----
        self.c_opt = Card("比对选项")
        srow = QHBoxLayout()
        srow.setSpacing(SP_M)
        l1 = QLabel("类型")
        l1.setObjectName("FieldLabel")
        srow.addWidget(l1)
        self.seg_kind = Segmented([k for k, _ in KIND_OPTS],
                                  self._last_kind_label())
        self.seg_kind.changed.connect(self._on_kind)
        self.seg_kind.tip("只比这一类文件。「全部」会把图片和视频一起比。")
        srow.addWidget(self.seg_kind)

        l2 = QLabel("范围")
        l2.setObjectName("FieldLabel")
        srow.addWidget(l2)
        self.seg_scope = Segmented(["仅当前目录", "含子文件夹"])
        self.seg_scope.changed.connect(self._on_scope)
        self.seg_scope.tip("库里检索的范围：只看选定目录这一层，还是连子目录一起。")
        srow.addWidget(self.seg_scope)

        # 「相似度」档位胶囊已移除（用户第五轮：「多一个相似度选项移除」）——
        # 与第二行的「最低相似度」可填数值重复，两处同值反而让人困惑。
        # 现在相似度只剩第二行那一个可填控件，`_thr_label/_on_thr` 仅保留
        # 给 prefs 兼容与档位回填用，不再有 UI 入口。

        l4 = QLabel("缩略图")
        l4.setObjectName("FieldLabel")
        srow.addWidget(l4)
        self.seg_size = Segmented([k for k, _ in THUMB_SIZES], "中")
        self.seg_size.changed.connect(self._on_size)
        self.seg_size.tip("明细行对比缩略图的大小（大图模式），看不清时调大。")
        srow.addWidget(self.seg_size)
        srow.addStretch(1)
        # 包一层容器：简约模式要整行收掉它（裸 QHBoxLayout 拿不到 setVisible）
        self.row_opts = QWidget()
        self.row_opts.setLayout(srow)
        self.c_opt.body().addWidget(self.row_opts)

        # ---- 第二行：比对条件（旧版 6215-6250 的完整搬运）----
        # 用户报「比对条件还是没有搬运：相似度不是选择项、命中数也没搬运，还有很多」
        # → 这几个数值控件必须**可填**，不能只是几个固定档位。
        prow = QHBoxLayout()
        prow.setSpacing(SP_M)

        # 存引用：双夹/自查要把它一起置灰并注明「仅全库」——
        # 暗色主题下禁用态的数字几乎看不出变灰，光禁控件用户是察觉不到的。
        self.lbl_minfiles = self._lbl("至少被几个文件命中")
        prow.addWidget(self.lbl_minfiles)
        # 第十二轮：不再设业务上限（原来 999），宽度按 3 位数收窄（原来 92）
        self.sp_minfiles = make_spin(self.min_files, 1, SPIN_MAX, SPIN_W)
        self.sp_minfiles.setToolTip("一个候选文件夹至少要在这个数目的文件上被命中，"
                                    "才算相似组。文件夹很大时可以调大（比如 5000）。")
        self.sp_minfiles.valueChanged.connect(self._on_minfiles)
        prow.addWidget(self.sp_minfiles)

        prow.addWidget(self._lbl("最低相似度"))
        # ⚠️ 这个**保留** 0.50~1.00 —— 相似度本来就是 0~1 的比例，
        # 是语义约束而不是人为限额，放开成 0~100 没有意义（100% 只会
        # 精确匹配才有，那不叫相似）。
        self.sp_minscore = make_dspin(self.min_score, 0.50, 1.0, 2, SPIN_W)
        self.sp_minscore.setToolTip("相似度下限，可直接填数值（0.50~1.00）。")
        self.sp_minscore.valueChanged.connect(self._on_minscore)
        prow.addWidget(self.sp_minscore)

        prow.addWidget(self._lbl("拿几个文件去比"))
        # 第十二轮：上限 64 → 放开（用户原话「拿几个文件去比」不够用）。
        # 一次多拿点文件比对更全，代价只是慢一点，由用户自己权衡。
        self.sp_maxq = make_spin(self.max_q, 1, SPIN_MAX, SPIN_W4)
        self.sp_maxq.setToolTip("从查询文件夹里挑最多这么多个文件去库里比对"
                                "（越多越慢越全，没有上限）。")
        self.sp_maxq.valueChanged.connect(self._on_maxq)
        prow.addWidget(self.sp_maxq)

        prow.addWidget(self._lbl("结果数"))
        self.sp_limit = make_spin(self.limit, 1, SPIN_MAX, SPIN_W4)
        self.sp_limit.setToolTip("最多列出这么多个候选文件夹（没有上限）。")
        self.sp_limit.valueChanged.connect(self._on_limit)
        prow.addWidget(self.sp_limit)
        prow.addStretch(1)
        prow.addWidget(self._lbl("服务：" + self.ctx.api_url(), pad=(6, 0)))

        self.row_cond = QWidget()
        self.row_cond.setLayout(prow)
        self.c_opt.body().addWidget(self.row_cond)

        self.boxes_w, self.boxes = checkbox_row([
            ("recursive", "连子文件夹一起比对"),
            ("encode", "没建索引的文件也现场编码"),
            ("multiframe", "视频多帧比对"),
            ("swap", "对调比较方向"),
            ("compact", "紧凑模式"),
        ])
        self.boxes["recursive"].setToolTip("连子目录一起纳入检索范围（与上面「范围」胶囊同一个开关）。")
        self.boxes["encode"].setToolTip("库里还没建索引的文件也现场编码后再比（慢一点但更全）。")
        self.boxes["multiframe"].setToolTip(
            "备用方案（默认不勾）。不勾 = 每个文件只用 1 个代表向量比；"
            "勾上 = 每个文件取索引里的多帧、按「时间对齐后的逐帧余弦均值」给分，"
            "代表帧落在片头/黑场也不会整条判错。\n"
            "仅在「文件夹:文件夹」「文件夹自查」生效（全库检索不支持）；"
            "多帧分数整体比单帧低一档，阈值建议 0.80~0.86。")
        self.boxes["swap"].setToolTip(
            "把左右两张图对调：默认「查询图 · 命中图」，勾上变成「命中图 · 查询图」。")
        self.boxes["compact"].setToolTip(
            "收掉查询范围卡与选项行，只留必要的按钮 —— 取消勾选即可切回完整界面。")
        self.boxes["recursive"].toggled.connect(self._on_recursive_chk)
        self.boxes["encode"].toggled.connect(self._on_encode_chk)
        self.boxes["multiframe"].toggled.connect(self._on_multiframe)
        self.boxes["swap"].toggled.connect(self._on_swap)
        self.boxes["compact"].toggled.connect(self._on_compact)
        self.c_opt.body().addWidget(self.boxes_w)

        brow = QHBoxLayout()
        brow.setSpacing(SP_S)
        self.btn_run = QPushButton("开始比对")
        self.btn_run.setObjectName("Primary")
        self.btn_run.setCursor(Qt.PointingHandCursor)
        self.btn_run.setToolTip("按当前模式开始：全库=拿去库里找相似；"
                                "文件夹:文件夹=只比这两个；自查=比夹内两两")
        self.btn_run.clicked.connect(self.start)
        brow.addWidget(self.btn_run)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.setToolTip("中止正在进行的比对")
        self.btn_stop.clicked.connect(self._on_stop)
        brow.addWidget(self.btn_stop)
        self.hint = QLabel("还没有选择文件夹")
        self.hint.setObjectName("CardHint")
        brow.addWidget(self.hint)
        brow.addStretch(1)
        # 按钮行也包一层（简约模式下保留按钮，只收掉选项行）
        self.row_btns = QWidget()
        self.row_btns.setLayout(brow)
        self.c_opt.body().addWidget(self.row_btns)
        self.add(self.c_opt)

        # ---- 卡片3：结果 ----
        self.c_res = Card("比对结果", "每行左右两张对比缩略图 · 明细分页加载")
        self.empty = EmptyState("比对结果会显示在这里",
                                "选好文件夹后点「开始比对」。")
        self.c_res.body().addWidget(self.empty)

        self.tree = MatchTree(self._engine)
        self.tree.hide()
        self.tree.open_req.connect(self._open)
        self.tree.reveal_req.connect(self._reveal)
        self.tree.preview_req.connect(self._preview_now)
        # 方向键「定位」（第十五轮起；第十七轮改为**只报告定位动了**，
        # 由 `_on_nav_moved` 决定是切换预览还是只更新状态栏）
        self.tree.preview_nav.connect(self._on_nav_moved)
        self.tree.preview_leave.connect(self._on_preview_leave)
        # 空格预览 / 退出预览（第十六轮）
        self.tree.preview_toggle.connect(self._on_preview_toggle)
        # Delete 删除当前定位那一侧（第十七轮）
        self.tree.delete_nav_req.connect(self._on_delete_at_nav)
        self.tree.delete_req.connect(self._delete_now)
        self.tree.deletes_req.connect(self._delete_many)
        self.tree.menu_req.connect(self._popup_menu)
        self.tree.more_req.connect(self._load_more)
        self.tree.page_req.connect(self.tree.page_more)
        self.c_res.body().addWidget(self.tree)

        # 方向键调预览的用法说明（第十五轮）。
        # ⚠️ 为什么必须写出来：这个功能**没有任何可见的入口** ——
        # 它只在「已经点开 QuickLook 预览」之后才生效，用户不可能自己猜到
        # 左右键是在两张图之间切。所以至少要有一行文字告诉他。
        # 文案随接管状态切换，让用户知道「现在按方向键会动预览」。
        self.lbl_nav = QLabel("")
        self.lbl_nav.setObjectName("CardHint")
        self.lbl_nav.setWordWrap(True)
        self.lbl_nav.setText(NAV_HINT_IDLE)
        self.c_res.body().addWidget(self.lbl_nav)

        # 结果区右上角的全屏图标（第十八轮）：点一下 → 这张卡占满整个标签页，
        # 上面的「查询范围 / 比对选项」全部收起。全屏时剩余高度判给 `tree`
        # （`grow`），让明细行尽量多显示几行。
        self.btn_fs = attach_card_fullscreen(self, self.c_res, self.tree)

        self.add(self.c_res)

        # 勾选框的初始态必须与状态字段对齐 —— 否则 UI 是未勾、状态却是 True，
        # 之后 setChecked(True/False) 与状态相同就不发 toggled，状态永远改不动
        # （用户报「比对条件还是没有搬运」的一部分就是这么丢的）。
        # 必须放在 signals 接好、tree 建好之后，setChecked 触发的回调才是安全的。
        self.boxes["recursive"].setChecked(bool(self.recursive))
        self.boxes["encode"].setChecked(bool(self.encode_missing))
        self.boxes["multiframe"].setChecked(bool(self.multi_frame))
        self.boxes["swap"].setChecked(bool(self.tree.swap))

        # prefs
        ctx.prefs.bind("match_dir",
                       lambda: str(self.folder or ""),
                       lambda v: self.path_edit.setText(str(v)))
        ctx.prefs.bind("match_swap",
                       lambda: self.boxes["swap"].isChecked(),
                       self.boxes["swap"].setChecked)
        ctx.prefs.bind("match_compact",
                       lambda: self.boxes["compact"].isChecked(),
                       self.boxes["compact"].setChecked)
        ctx.prefs.bind("match_kind",
                       lambda: self.seg_kind.value(),
                       lambda v: self.seg_kind.select(str(v), emit=False))
        ctx.prefs.bind("match_scope",
                       lambda: self.seg_scope.value(),
                       lambda v: self.seg_scope.select(str(v), emit=False))
        ctx.prefs.bind("match_thr",
                       lambda: self._thr_label(),
                       lambda v: self._on_minscore(float(v)))
        ctx.prefs.bind("match_thumb",
                       lambda: self.seg_size.value(),
                       self._restore_size)
        ctx.prefs.bind("match_minfiles", lambda: int(self.min_files),
                       lambda v: self.sp_minfiles.setValue(int(v)))
        ctx.prefs.bind("match_minscore", lambda: float(self.min_score),
                       lambda v: self.sp_minscore.setValue(float(v)))
        ctx.prefs.bind("match_maxq", lambda: int(self.max_q),
                       lambda v: self.sp_maxq.setValue(int(v)))
        ctx.prefs.bind("match_limit", lambda: int(self.limit),
                       lambda v: self.sp_limit.setValue(int(v)))
        ctx.prefs.bind("match_recursive", lambda: bool(self.recursive),
                       self.boxes["recursive"].setChecked)
        ctx.prefs.bind("match_encode", lambda: bool(self.encode_missing),
                       self.boxes["encode"].setChecked)
        # 多帧开关也记住（它是「备用方案」，用户勾过下次还想要）
        ctx.prefs.bind("match_multiframe", lambda: bool(self.multi_frame),
                       self.boxes["multiframe"].setChecked)
        # ---- 模式 + 每模式独立选项（第二十二轮）----
        # ⚠️ 顺序有意义：load() 按注册顺序调 setter。上面那批旧键先灌（它们是
        # 「最后一次用的那套值」，作为「文件夹:全库」的初值），再灌 match_mode
        # 切到上次的模式，最后 match_opts 把每个模式自己的那份盖回去。
        ctx.prefs.bind("match_mode",
                       lambda: self._mode_label,
                       self._restore_mode)
        ctx.prefs.bind("match_opts",
                       lambda: self._opts_json(),
                       self._load_opts_json)
        ctx.prefs.watch(self.boxes["swap"].toggled,
                        self.boxes["compact"].toggled,
                        self.boxes["recursive"].toggled,
                        self.boxes["encode"].toggled,
                        self.seg_kind.changed, self.seg_scope.changed,
                        self.seg_size.changed,
                        self.sp_minfiles.valueChanged,
                        self.sp_minscore.valueChanged,
                        self.sp_maxq.valueChanged,
                        self.sp_limit.valueChanged)

    # ============================================================
    # 每模式独立选项缓存
    # ============================================================
    # 用户第二十二轮：「每个标签里面的选项得独立缓存，不能记混」。
    # 为什么不能只靠 prefs 的那几个 match_* 键：那些键是**全局一份**，
    # 在「文件夹:全库」里把相似度调到 0.84，切到「文件夹自查」也变成 0.84 ——
    # 而自查的合适阈值本来就不一样（同夹内部噪声多）。所以：
    #   · 内存里 `self._opts[mode_id]` 存每个模式那一套；
    #   · 切模式时 **先存后取**：把当前界面的值写回旧模式，再把新模式灌进来；
    #   · 落盘成**一个键** match_opts = {"all": {...}, "pair": {...}, "self": {...}}，
    #     而不是每模式十几个键 —— 键一多，漏一个就是「记混」。
    OPT_KEYS = ("kind", "recursive", "thumb", "minfiles", "minscore",
                "maxq", "limit", "swap", "compact", "encode", "multiframe")

    def _snapshot_opts(self) -> dict:
        """把界面当前这套选项抓成 dict（键见 OPT_KEYS）。"""
        return {
            "kind": self.seg_kind.value(),
            "recursive": bool(self.recursive),
            "thumb": self.seg_size.value(),
            "minfiles": int(self.min_files),
            "minscore": float(self.min_score),
            "maxq": int(self.max_q),
            "limit": int(self.limit),
            "swap": bool(self.boxes["swap"].isChecked()),
            "compact": bool(self.boxes["compact"].isChecked()),
            "encode": bool(self.encode_missing),
            "multiframe": bool(self.multi_frame),
        }

    def _apply_opts(self, d: dict) -> None:
        """把一套选项灌进界面/状态。

        `_opts_applying` 期间各回调只改状态、不写日志、不落盘 —— 否则切模式
        会在日志里刷出十几行「最低相似度 0.88」之类的噪音，看着像用户自己点的。
        """
        self._opts_applying = True
        try:
            kind_label = str(d.get("kind") or "全部")
            if kind_label not in [k for k, _ in KIND_OPTS]:
                kind_label = "全部"
            for lab, val in KIND_OPTS:
                if lab == kind_label:
                    self.kind = val
                    break
            self.seg_kind.select(kind_label, emit=False)

            self.recursive = bool(d.get("recursive"))
            self.seg_scope.select("含子文件夹" if self.recursive else "仅当前目录",
                                  emit=False)
            cb = self.boxes.get("recursive")
            if cb is not None:
                cb.blockSignals(True)
                cb.setChecked(self.recursive)
                cb.blockSignals(False)

            self.min_files = int(d.get("minfiles") or 1)
            self.sp_minfiles.setValue(self.min_files)
            self.min_score = round(float(d.get("minscore") or 0.82), 2)
            self.sp_minscore.setValue(self.min_score)
            self.max_q = int(d.get("maxq") or 12)
            self.sp_maxq.setValue(self.max_q)
            self.limit = int(d.get("limit") or 30)
            self.sp_limit.setValue(self.limit)

            self._restore_size(str(d.get("thumb") or "中"))

            for key in ("swap", "compact", "multiframe"):
                cbx = self.boxes.get(key)
                if cbx is not None:
                    cbx.setChecked(bool(d.get(key)))
            cbx = self.boxes.get("encode")
            if cbx is not None:
                cbx.setChecked(bool(d.get("encode", True)))
        finally:
            self._opts_applying = False

    def _opts_for(self, mode_id: str) -> dict:
        """某个模式的选项：有缓存用缓存，没有就用它的**出厂预置**。

        注意不是「沿用当前界面」—— 那正是记混的来源。
        """
        d = self._opts.get(mode_id)
        if isinstance(d, dict):
            return d
        return dict(MODE_DEFAULT_OPTS.get(mode_id) or MODE_DEFAULT_OPTS["all"])

    def _stash_opts(self) -> None:
        """把当前界面的选项写回当前模式的缓存（切走 / 落盘前调）。"""
        self._opts[self._mode_id] = self._snapshot_opts()

    def _opts_json(self) -> dict:
        """落盘用：当前模式取实时值，其余模式用缓存。"""
        out = {k: dict(v) for k, v in self._opts.items() if isinstance(v, dict)}
        out[self._mode_id] = self._snapshot_opts()
        return out

    def _load_opts_json(self, raw) -> None:
        """从配置灌回来：每个模式一份；当前模式的立刻生效。"""
        if not isinstance(raw, dict):
            return
        for mid, d in raw.items():
            if mid in MODE_BY_ID and isinstance(d, dict):
                merged = dict(MODE_DEFAULT_OPTS.get(mid) or {})
                merged.update({k: d[k] for k in self.OPT_KEYS if k in d})
                self._opts[mid] = merged
        self._apply_opts(self._opts_for(self._mode_id))

    def _restore_mode(self, label) -> None:
        """从配置恢复上次用的模式（只切模式与界面显隐，不动作）。"""
        label = canon_mode(label)
        if label not in MODE_IDS:
            return
        self._mode_label = label
        self._mode_id = MODE_IDS[label]
        self.want_pair = (label == MODE_PAIR)
        self.want_self = (label == MODE_SELF)
        try:
            self.seg_mode.select(label, emit=False)
        except Exception:
            pass
        self._sync_pair_ui()
        self._sync_mode_ui()

    # ---------------- 选项回调 ----------------
    def _lbl(self, t: str, pad: tuple = (10, 3)) -> QLabel:
        """行内小标签（与旧版 `_lbl(row, t, pad)` 同款）。"""
        lb = QLabel(t)
        lb.setObjectName("FieldLabel")
        lb.setContentsMargins(pad[0], 0, pad[1], 0)
        return lb

    def _on_minfiles(self, v: int) -> None:
        if int(v) != self.min_files and not self._opts_applying:
            self.ctx.log(f"至少被 {int(v)} 个文件命中才算相似组")
        self.min_files = int(v)
        self.ctx.prefs.touch()

    def _on_minscore(self, v: float) -> None:
        v = round(float(v), 2)
        if abs(v - self.min_score) > 1e-9 and not self._opts_applying:
            self.ctx.log(f"最低相似度：{v:.2f}"
                         + ("（更严格）" if v > self.min_score else "（更宽松）"))
        self.min_score = v
        self.ctx.prefs.touch()

    def _on_maxq(self, v: int) -> None:
        if int(v) != self.max_q and not self._opts_applying:
            self.ctx.log(f"拿 {int(v)} 个文件去比")
        self.max_q = int(v)
        self.ctx.prefs.touch()

    def _on_limit(self, v: int) -> None:
        self.limit = int(v)
        self.ctx.prefs.touch()

    def _on_recursive_chk(self, on: bool) -> None:
        """勾选框与「范围」胶囊是同一个开关，互相同步。"""
        new = bool(on)
        self.seg_scope.select("含子文件夹" if new else "仅当前目录", emit=False)
        if new != self.recursive and not self._opts_applying:
            self.ctx.log("检索范围：" + ("含子文件夹" if new else "仅当前目录"))
        self.recursive = new
        self.ctx.prefs.touch()

    def _on_encode_chk(self, on: bool) -> None:
        if bool(on) != self.encode_missing and not self._opts_applying:
            self.ctx.log("没建索引的文件：" + ("也现场编码" if on else "跳过"))
        self.encode_missing = bool(on)
        self.ctx.prefs.touch()

    def _on_multiframe(self, on: bool) -> None:
        """「视频多帧比对」勾选框（备用方案，默认关）。

        ⚠️ 勾上后**不自动重跑**：多帧分数和单帧分数不是一个尺度（实测同一批
        文件，单帧 0.92 的对多帧只有 0.84），混在一张表里比没有意义。所以只
        提示「重新点开始比对」，让用户自己决定什么时候重跑。
        """
        self.multi_frame = bool(on)
        if not self._opts_applying:
            if on:
                self.ctx.log("视频多帧比对：开 —— 每个文件取多帧、按时间对齐打分")
                # ⚠️ 这里**不自动改阈值**：prefs 恢复时 setChecked 也会走到这里，
                #    自动改会把用户存好的 0.88 在启动时悄悄变成 0.84。只提示。
                if float(self.min_score) > 0.86:
                    self.ctx.log(f"提醒：当前阈值 {float(self.min_score):.2f} 对多帧偏高"
                                 "（多帧分数整体比单帧低一档，实测同一对单帧 0.92 ≈ 多帧 0.84），"
                                 "建议调到 0.80~0.86，否则可能一条都出不来。")
                if not (self.want_pair or self.want_self):
                    self.ctx.log("当前是「文件夹:全库」—— 这个模式不支持多帧"
                                 "（全库是 ANN 召回，多帧会重新饱和），比对时会忽略这个勾选。"
                                 "请切到「文件夹:文件夹」或「文件夹自查」。")
            else:
                self.ctx.log("视频多帧比对：关 —— 回到单帧代表向量")
        self.ctx.prefs.touch()

    def _last_kind_label(self) -> str:
        for label, val in KIND_OPTS:
            if val == self.kind:
                return label
        return KIND_OPTS[0][0]

    def _thr_label(self) -> str:
        """把 self.min_score 映射回档位标签（值可能来自 prefs，非默认档）。"""
        opts = ["0.75", "0.82", "0.88", "0.92"]
        best = min(opts, key=lambda s: abs(float(s) - float(self.min_score)))
        return best

    def _on_size(self, label: str) -> None:
        """缩略图尺寸档位（大图模式）。"""
        for lab, side in THUMB_SIZES:
            if lab == label:
                if side != self.tree.box and not self._opts_applying:
                    self.ctx.log(f"缩略图档位：{lab}（边长 {side}px）"
                                 + ("，已开启大图模式" if side >= 64 else ""))
                self.tree.set_box(side)
                self.ctx.prefs.touch()
                return

    def _restore_size(self, v) -> None:
        """从 prefs 恢复尺寸档：既改控件也真的应用（select(emit=False) 不触发回调）。"""
        lab = str(v)
        self.seg_size.select(lab, emit=False)
        for l, side in THUMB_SIZES:
            if l == lab:
                self.tree.set_box(side)
                return

    def _size_label(self) -> str:
        lab = "中"
        for l, side in THUMB_SIZES:
            if side == self.tree.box:
                lab = l
        return lab

    def _on_kind(self, label: str) -> None:
        for lab, val in KIND_OPTS:
            if lab == label:
                if val != self.kind and not self._opts_applying:
                    self.ctx.log(f"比对类型：{label}"
                                 + ("（不限类型）" if val is None else ""))
                self.kind = val
                return

    def _on_scope(self, label: str) -> None:
        new = (label == "含子文件夹")
        if new != self.recursive and not self._opts_applying:
            self.ctx.log("检索范围：" + ("含子文件夹" if new else "仅当前目录"))
        self.recursive = new
        cb = self.boxes.get("recursive")
        if cb is not None:
            cb.blockSignals(True)
            cb.setChecked(new)
            cb.blockSignals(False)

    def _on_thr(self, label: str) -> None:
        """兼容旧入口：档位胶囊已移除（用户第五轮），仅把字符串档位转成数值。"""
        try:
            v = float(label)
        except ValueError:
            return
        self._on_minscore(v)

    def _on_swap(self, on: bool) -> None:
        self.tree.swap = on
        # ⚠️ 对调把「左/右哪一侧是查询文件」整个翻过来了（`_default_side` /
        # `_ev_side_at` 都按 swap 取反）。导航里记的 `_nav_side` 是**旧口径**的
        # 侧名，留着就会「刚还在 A，一勾对调跳到 B」。
        # 作废位置、下次按键按新口径重定位。
        # ⚠️ 接管权**不关**（第十七轮）：导航常驻，对调只是换个起点。
        self.tree.reset_nav_to_start()
        self._sync_nav_hint()
        # 只换数据重画，不重新请求
        self._rebuild_expanded()
        self.ctx.prefs.touch()

    def _on_compact(self, on: bool) -> None:
        """简约模式：把「查询范围」整个收掉，只留「比对选项」里的选项行。

        ⚠️ 关键：**不能把装着「紧凑模式」勾选框的卡片整个隐藏** ——
        那样勾选框会跟着消失，用户找不到任何入口切回来（实测踩过这个坑）。
        所以策略是：收掉查询范围卡，比对选项卡只收「除选项行以外的内容」，
        而承载勾选框的那一行（`self.boxes_w`）永远可见 —— 它就是回来的路。
        """
        self.c_head.setVisible(not on)          # 查询范围卡：简约时整体收掉
        self.c_opt.setVisible(True)             # 比对选项卡：永远留着（里面有勾选框）
        self.row_opts.setVisible(not on)        # 类型/范围/相似度/缩略图 行
        self.row_cond.setVisible(not on)        # 比对条件数值行
        self.hint.setVisible(not on)            # 提示文字
        self.boxes_w.setVisible(True)           # 勾选框行：回来的路，永远可见
        self.row_btns.setVisible(True)          # 开始/停止按钮：永远可用
        if self._opts_applying:
            return                              # 灌配置/切模式时不刷这条日志
        if on:
            self.ctx.log("简约模式已开启 —— 取消勾选「紧凑模式」即可切回")
        else:
            self.ctx.log("简约模式已关闭")

    def _rebuild_expanded(self) -> None:
        """swap 后重建所有已展开卡片的明细行。"""
        for i, rec in enumerate(self.tree.groups):
            item = self.tree.topLevelItem(i)
            if item is None or not item.isExpanded():
                continue
            item.takeChildren()
            evs = self.tree.evs_of(rec)
            n = min(rec.shown or PAGE_FIRST, len(evs))
            rec.shown = n
            self.tree._fill_rows(item, rec, 0, n)
            if n < len(evs):
                self.tree._queue_rest(item, rec, n)
            else:
                self.tree._sync_more_row(item, rec)
        self.tree.viewport().update()

    # ---------------- 选择文件夹 ----------------
    def _pick(self):
        title = {MODE_SELF: "选择要自查的文件夹",
                 MODE_PAIR: "选择第一个文件夹"}.get(self._mode_label,
                                                "选择要查找的文件夹")
        p = QFileDialog.getExistingDirectory(self, title)
        if p:
            self._set_folder(p)
            self.start()

    def _set_folder(self, p: str):
        from pathlib import Path
        # 走这条路的都是「只有一个夹」的语义（选择文件夹 / 功能五跳转设查询源）。
        # 若正处于定点模式，必须把 pair 清掉，否则 pair 与 folder
        # 指向不同的目录，`start()` 会按旧对手重跑，用户看着像没反应。
        if self.pair:
            self.pair = None
        self.want_pair = False
        self.want_self = False
        # 模式切回「文件夹:全库」时**不动**选项缓存：用户选的相似度等设置
        # 属于「文件夹:全库」这个标签，跳回来自动还是那一套。
        self._stash_opts()
        self._mode_label = MODE_ALL
        self._mode_id = MODE_IDS[MODE_ALL]
        try:
            self.seg_mode.select(MODE_ALL, emit=False)
        except Exception:
            pass
        self.peer_edit.clear()
        self._sync_pair_ui()
        self._sync_mode_ui()
        self.folder = Path(p)
        self.path_edit.setText(str(self.folder))
        self.hint.setText(f"待查：{self.folder.name}")
        self.ctx.status(f"已选择：{self.folder.name}")

    def _on_drop(self, paths: list[str]):
        """拖进来的路径分派。

        ⚠️ **为什么要看 `want_pair`**（第十一轮修的「双夹没入口」）：
        原来这里无条件 `self.start()`，拖一个文件夹松手就立刻查库跑起来 ——
        而拖拽是一次性动作，用户想比两个文件夹时必须再拖一次，
        那时结果早出来了，双夹模式永远等不到第二个文件夹（= 摆设）。
        现在的分派：
          · 文件夹:文件夹：拖一个 → 只填 A 并等对手夹；拖两个 → 直接配齐开跑
          · 文件夹自查：拖一个 → 立刻夹内自查（多余的那个夹按「只查第一个」处理）
          · 文件夹:全库：拖一个 → 立刻查库（**保留原有手感**）
          · 除自查外拖两个 → 立刻配齐开跑（不必先切开关）
        """
        from pathlib import Path
        dirs: list[str] = []
        for p in paths:
            pp = Path(p)
            # 文件按所在目录算 —— 用户拖两个文件进来，多半想比它们各自所在的夹
            d = pp if pp.is_dir() else (pp.parent if pp.is_file() else None)
            if d is not None:
                dirs.append(str(d))
        if not dirs:
            self.ctx.log("拖入的路径不是文件夹")
            return

        # 去重但保留顺序：同一个夹拖两次不算两个
        uniq: list[str] = []
        for d in dirs:
            if d not in uniq:
                uniq.append(d)

        # 自查模式只认一个夹：拖进来几个都只查第一个（并说清为什么）
        if self.want_self:
            if len(uniq) >= 2:
                self.ctx.log(f"自查只查一个文件夹，已取第一个："
                             f"{Path(uniq[0]).name}")
            self.start_self(uniq[0])
            return

        # 一次拖两个 —— 直接配齐（用户既然一次给了两个，用不着问）
        if len(uniq) >= 2:
            self.start_pair(uniq[0], uniq[1])
            return

        # 只拖了一个：双夹模式下先占 A，等对手夹（不启动查库）
        if self.want_pair:
            self._set_a_for_pair(uniq[0])
            return
        self._set_folder(uniq[0])
        self.start()

    def _on_peer_drop(self, paths: list[str]):
        """拖入对手夹槽位：填 B，配齐后立刻开跑。"""
        from pathlib import Path
        dirs: list[str] = []
        for p in paths:
            pp = Path(p)
            d = pp if pp.is_dir() else (pp.parent if pp.is_file() else None)
            if d is not None:
                dirs.append(str(d))
        if not dirs:
            self.ctx.log("拖入的路径不是文件夹")
            return
        b = dirs[0]
        a = str(self.folder or "")
        if not a:
            # A 还空着：这个就是 A，等下一个当对手
            self._set_a_for_pair(b)
            return
        self.start_pair(a, b)

    def _set_a_for_pair(self, a: str):
        """双夹模式下先落 A，等 B。**不启动任何请求**。"""
        from pathlib import Path
        pa = Path(a)
        if not pa.is_dir():
            self.ctx.log("文件夹不在了，换一个")
            return
        if self.pair:
            # 已在定点模式：把新的当 B，直接开跑（等于原地换对手）
            b = self.pair[1]
            self.start_pair(a, b)
            return
        self.folder = pa
        self.path_edit.setText(a)
        self.peer_edit.clear()
        self.peer_drop.set_text("把第二个文件夹拖到这里")
        self.peer_drop.set_hint("")
        self.ctx.status("已放入第一个 · 拖第二个到「对手夹」即开始比对")
        self.ctx.log(f"第一个文件夹已就位：{pa.name} —— "
                     f"再拖一个到「对手夹」就只比这两个；"
                     f"或点上面的「文件夹:全库」切回库里检索")

    # ---------------- 三种模式切换 ----------------
    def _on_mode(self, label: str):
        """顶部「文件夹:全库 / 文件夹:文件夹 / 文件夹·自查」开关。

        这是三种模式的**唯一入口**。切模式时按「先存后取」处理选项：
          1. 把当前界面那套选项写回**旧模式**的缓存（`_stash_opts`）
          2. 换模式、同步显隐
          3. 把**新模式的**缓存灌进界面（没用过就用它的出厂预置）
        不这么做就会出现用户报的「选项记混」：在自查里把相似度调到 0.88，
        切回全库还留在 0.88。
        """
        label = canon_mode(label)
        if label not in MODE_IDS:
            return
        if label == self._mode_label:
            return
        self._stash_opts()

        self._mode_label = label
        self._mode_id = MODE_IDS[label]
        self.want_pair = (label == MODE_PAIR)
        self.want_self = (label == MODE_SELF)
        if not self.want_pair:
            self.pair = None          # 离开定点模式就别留着旧搭档

        self._apply_opts(self._opts_for(self._mode_id))
        self._sync_pair_ui()
        self._sync_mode_ui()

        if self.want_pair:
            self.ctx.status("文件夹:文件夹 · 拖两个夹，只比这两个")
            self.ctx.log("已切到「文件夹:文件夹」：拖一个进上面，"
                         "再拖一个进「对手夹」，就只比这两个")
        elif self.want_self:
            self.ctx.status("文件夹自查 · 拖一个夹，查夹内两两相似")
            self.ctx.log("已切到「文件夹自查」：拖一个文件夹进来，"
                         "只在这个夹内部两两比对（不查库、不跨夹）")
        else:
            self.ctx.status("文件夹:全库 · 拿去库里找相似")
        self.ctx.prefs.touch()

    def _run_label(self) -> str:
        """主按钮文案（自查时叫「开始自查」，别的模式叫「开始比对」）。"""
        return "开始自查" if self.want_self else "开始比对"

    def _sync_mode_ui(self):
        """同步拖拽区文案 + 主按钮文案，让当前模式一眼可见。"""
        text, hint = MODE_DROP_TEXT.get(self._mode_label, MODE_DROP_TEXT[MODE_ALL])
        self.drop.set_text(text)
        self.drop.set_hint(hint)
        if not self._busy:
            try:
                self.btn_run.setText(self._run_label())
            except Exception:
                pass
        if self.want_self:
            self.drop.setToolTip("拖入一个文件夹 → 只比它内部的文件两两相似。")
        elif self.want_pair:
            self.drop.setToolTip("拖入两个文件夹（可分开拖）→ 只比这两个。")
        else:
            self.drop.setToolTip("拖入一个文件夹 → 拿它的文件去匹配库里的其它文件。")

    def start_pair(self, a: str, b: str):
        """只比 a 与 b 这两个文件夹：不查库、不列候选，直接出逐文件明细。

        走的是功能五「跳转到找相似资源」同一条路 —— 造一张 `MatchGroup`
        然后 `load_more(0)`，后端按 `dir=a, target_dir=b` 出明细。
        首屏的 `/api/folder_match` 在这里**不调**：那接口是「拿 a 去库里
        找相似夹」，与定点比对是两件事。
        """
        from pathlib import Path
        pa, pb = Path(a), Path(b)
        if not pa.is_dir() or not pb.is_dir():
            self.ctx.log("两个文件夹必须都存在")
            return
        try:
            same = pa.resolve() == pb.resolve()
        except Exception:
            same = str(pa).lower() == str(pb).lower()
        if same:
            self.ctx.log("两个是同一个文件夹，换一个再来")
            return

        self.pair = (str(pa), str(pb))
        self.folder = pa
        self.path_edit.setText(str(pa))
        self.peer_edit.setText(str(pb))
        # 已经配齐 = 用户要的就是定点模式，把开关也拨过去，
        # 否则界面显示「文件夹:全库」但结果是对定点对比，对不上。
        # 走「先存后取」，这样双夹这一档的选项（相似度/拿几个…）不会被
        # 全库那一档的数值覆盖。
        if self._mode_label != MODE_PAIR:
            self._stash_opts()
            self._mode_label = MODE_PAIR
            self._mode_id = MODE_IDS[MODE_PAIR]
            self._apply_opts(self._opts_for(self._mode_id))
        self.want_pair = True
        self.want_self = False
        try:
            self.seg_mode.select(MODE_PAIR, emit=False)
        except Exception:
            pass
        self._sync_pair_ui()
        self._sync_mode_ui()
        self.hint.setText(f"{pa.name} ⇄ {pb.name}")
        self.ctx.status(f"文件夹:文件夹 · {pa.name} ⇄ {pb.name}")

        # 卡片标题方向跟着 pair 走；A/B 交换时只需重建这一张卡
        self._build_pair_card()
        # 双夹模式下交换按钮比「对调比较方向」更常用，默认给正反两面都准备：
        # 首屏按「源→目标」这一侧出，与普通比对一致。
        self.tree.topLevelItem(0).setExpanded(True)
        self.tree.load_more(0)

    def _build_pair_card(self):
        """把定点比对这一对渲染成唯一一张卡，并立刻展开触发加载。"""
        if not self.pair:
            return
        a, b = self.pair
        # q_max 走「拿几个文件去比」的设定，但双夹是精确比对、
        # 用户明确只要这一对，所以给得比库检索宽松（上限 2000）。
        qmax = max(64, min(2000, int(self.max_q) * 4))
        g = MatchGroup(
            gid=str(b), folder=str(b), title=f"{Path(b).name}  ←  {Path(a).name}",
            score=0.0, total=0, q_max=qmax,
            thr=float(self.min_score), thr_base=float(self.min_score),
            # 不跑「时长优先」那一趟：双夹是用户主动指定的一对，
            # 让他第一眼就看到内容比对，时长筛选反而挡路。
            dur_done=True, dur_skipped=True,
        )
        self.empty.hide()
        self.tree.show()
        self.tree.set_groups([g])

    def _swap_pair(self):
        """对调双夹的 A/B：换查询源 + 换卡片标题 + 重出明细。"""
        if not self.pair:
            return
        a, b = self.pair
        self.pair = (b, a)
        self.folder = Path(b)
        self.path_edit.setText(b)
        self.peer_edit.setText(a)
        self.ctx.status(f"文件夹:文件夹（已对调）：{Path(b).name} ⇄ {Path(a).name}")
        self._build_pair_card()
        self.tree.topLevelItem(0).setExpanded(True)
        self.tree.load_more(0)

    # ---------------- 文件夹自查（第二十二轮新增）----------------
    def start_self(self, folder: str):
        """只查这一个文件夹**内部**的两两相似。

        为什么不做成「新开一页」：明细行、缩略图、分页、删除、方向键全在
        `MatchTree` 上，新开一页等于把这 2000 行复制一遍。自查与「两个文件夹」
        在**后端是同一条链路** —— `/api/folder_match_more` 只要 `dir` 与
        `target_dir` 指向同一个目录，就是把夹角内两两比一遍的余弦矩阵。
        唯一的差别：必须传 `exclude_self=true`，否则对角线全是 1.00，
        每个文件都会跟「它自己」配成一对（后端已支持，见 caps.
        folder_match_self）。
        """
        from pathlib import Path as _P
        pf = _P(folder)
        if not pf.is_dir():
            self.ctx.log("文件夹不存在了，换一个")
            return

        # 走模式切换的统一入口（会把「自查」这档的选项灌进来）
        if self._mode_label != MODE_SELF:
            self._on_mode(MODE_SELF)
        else:
            # ⚠️ 已经在这一档了：界面上的选项就是用户**刚设的**（比如刚勾上
            # 「连子文件夹」）。这里只能把当前值存回缓存，**不能**再拿缓存灌界面 ——
            # 那会把刚改的值冲回上次保存的旧值，表现就是「勾了一查就失效」。
            self._stash_opts()

        self.pair = None                  # 自查没有 A/B 对手
        self.want_pair = False
        self.want_self = True
        self.folder = pf
        self.path_edit.setText(str(pf))
        self.peer_edit.clear()
        self._sync_pair_ui()
        self._sync_mode_ui()
        self.hint.setText(f"自查：{pf.name}")
        self.ctx.status(f"文件夹自查：{pf.name}")
        self.ctx.log(f"文件夹自查开始：{pf} —— 只比这个夹内部的文件"
                     f"（相似度 ≥ {self.min_score:.2f}）")
        self._build_self_card()
        self.tree.topLevelItem(0).setExpanded(True)
        self.tree.load_more(0)

    def _build_self_card(self):
        """自查结果也渲染成唯一一张卡（folder 与 title 都指向这个夹本身）。"""
        if not self.folder:
            return
        f = str(self.folder)
        # 自查要拿**夹里的所有文件**当查询，不能只抽 12 个代表 ——
        # 所以 q_max 跟着「拿几个文件去比」放大（上限 5000，够覆盖一个夹）。
        qmax = max(200, min(5000, int(self.max_q) * 4))
        name = Path(f).name or f
        g = MatchGroup(
            gid=f"self:{f}", folder=f, title=f"{name} · 夹内自查",
            score=0.0, total=0, q_max=qmax,
            thr=float(self.min_score), thr_base=float(self.min_score),
            dur_done=True, dur_skipped=True,
        )
        self.empty.hide()
        self.tree.show()
        self.tree.set_groups([g])

    def _exit_pair(self):
        """退回「文件夹:全库」：范围选择器重新生效，之前选的查询源还在。"""
        self._stash_opts()               # 双夹这一档的选项先存下
        self.pair = None
        self.want_pair = False
        self.want_self = False
        self._mode_label = MODE_ALL
        self._mode_id = MODE_IDS[MODE_ALL]
        try:
            self.seg_mode.select(MODE_ALL, emit=False)
        except Exception:
            pass
        self._apply_opts(self._opts_for(self._mode_id))
        self._sync_pair_ui()
        self._sync_mode_ui()
        self.ctx.log("已退出「文件夹:文件夹」，回到「文件夹:全库」"
                     "（拿查询源去库里找相似）")
        self.ctx.status("文件夹:全库")

    def _sync_pair_ui(self):
        """模式相关控件的显隐 + 页面标题。

        两层语义要分清（第十一轮）：
          · `want_pair` — 用户选了「文件夹:文件夹」→ 对手夹**槽位**要露出来
            （哪怕 B 还没拖），否则用户没有地方放第二个文件夹。
          · `pair`      — 已经配齐 A/B → ScopeBar 才置灰。

        标题跟着模式走（侧栏导航名不动 —— 它是全局定位用的）：
          文件夹:全库   → 相似资源·文件夹:全库
          文件夹:文件夹 → 相似资源·文件夹:文件夹
          文件夹自查    → 相似资源·文件夹自查
        """
        two = bool(self.want_pair)
        self.row_pair.setVisible(two)
        self.row_pair_btns.setVisible(bool(self.pair))
        self.set_title(MODE_TITLES.get(self._mode_label, TITLE_ALL),
                       MODE_SUBS.get(self._mode_label, MODE_SUBS[MODE_ALL]))

        # 只有「文件夹:全库」才查库，才用得上 查询集/目录/去除集。
        # 定点（两个夹）与自查都把范围锁死，ScopeBar 置灰并给一句说明。
        locked = bool(self.pair) or self.want_self
        self.scope.setEnabled(not locked)
        self.lbl_scope_off.setVisible(locked)
        if self.want_self:
            self.lbl_scope_off.setText(
                "自查已锁定范围：只查这一个文件夹内部，"
                "查询集 / 目录 / 去除集暂不生效")
        else:
            self.lbl_scope_off.setText(
                "定点比对已锁定范围：只用下面这两个文件夹，"
                "查询集 / 目录 / 去除集暂不生效")

        # 「至少被几个文件命中」只有「文件夹:全库」用得上（aggregate 按文件夹投票）；
        # 双夹/自查走 dir_pairs，是逐对精确比对，没有"几个文件"这个概念。
        # 不禁用的话用户改了以为生效 —— 这正是「这些选项是不是都不生效」的一部分。
        self.sp_minfiles.setEnabled(not locked)
        if locked:
            self.lbl_minfiles.setText("至少被几个文件命中（仅全库）")
            self.lbl_minfiles.setStyleSheet("color:#6E6E6E;")
        else:
            self.lbl_minfiles.setText("至少被几个文件命中")
            self.lbl_minfiles.setStyleSheet("")
        self.sp_minfiles.setToolTip(
            "一个候选文件夹至少要在这个数目的文件上被命中，才算相似组。\n"
            "只在「文件夹:全库」生效；双夹 / 自查是逐对比对，用不到这个数。"
            if not locked else
            "当前模式下用不到这个数（双夹 / 自查是逐对比对，不是按文件夹投票）")
        # 「最多列出 N 个」的含义随模式变：全库是候选**文件夹**数，
        # 双夹/自查是列出的**对数**（候选夹只有一个）。
        self.sp_limit.setToolTip(
            "最多列出这么多个候选文件夹（没有上限）。"
            if not locked else
            "最多列出这么多**对**结果（双夹 / 自查的候选夹只有一个，"
            "所以这里是行数上限）。")
        # 双夹 / 自查都会把「最多查几个文件」放大（要覆盖整夹），tooltip 里写清
        if self.want_self:
            self.sp_maxq.setToolTip(
                "从查询文件夹里挑最多这么多个文件去比对。\n"
                "自查会放大（×4，至少 200）—— 夹内两两比对要覆盖全夹，"
                "只抽十几个会漏掉大半。")
        elif self.want_pair:
            self.sp_maxq.setToolTip(
                "从查询文件夹里挑最多这么多个文件去比对。\n"
                "双夹会放大（×4，至少 64）—— 只比两个夹，多抽几个不吃亏。")
        else:
            self.sp_maxq.setToolTip(
                "从查询文件夹里挑最多这么多个文件去库里比对"
                "（越大越全、越慢；0 = 全部）。")

        if self.pair:
            self.scope.setToolTip("定点比对：范围已锁定为这两个文件夹，"
                                  "下面的查询范围暂不生效。")
            self.peer_drop.set_text("已配对：拖一个可换对手")
        elif self.want_self:
            self.scope.setToolTip("文件夹自查：范围就是这个夹，"
                                  "下面的查询范围暂不生效。")
        else:
            self.scope.setToolTip("")
            self.peer_drop.set_text("把第二个文件夹拖到这里")
            self.peer_drop.set_hint("")

    # ---------------- 开始比对 ----------------
    def start(self):
        # 双夹模式下「开始比对」= 重新拉这一对，**不能**回落到库检索
        # （那是完全不同的语义：库检索会列出候选文件夹）。
        if self.pair:
            a, b = self.pair
            self.start_pair(a, b)
            return
        # 双夹模式但还没配齐（只拖了 A）：点按钮不查库，只提示还差一个
        if self.want_pair:
            if self.folder:
                self.ctx.log(f"已放入：{Path(self.folder).name} —— "
                             f"还差第二个，把它拖到「对手夹」框里即可开始")
            else:
                self.ctx.log("请先拖入第一个文件夹")
            return
        # 自查模式：「开始比对」= 拿当前这个夹重跑一遍夹内自查
        if self.want_self:
            if self.folder:
                self.start_self(str(self.folder))
            else:
                self.ctx.log("请先拖入要自查的文件夹")
            return
        if self._busy:
            self.ctx.log("已有比对在进行中")
            return
        if not self.folder:
            self.ctx.log("请先选择要查找的文件夹")
            return
        ctx = self.ctx
        self._busy = True
        self.btn_run.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_run.setText("比对中…")
        ctx.busy.set(True)
        ctx.status("正在比对…")
        self._engine.clear()

        body = {
            "dir": str(self.folder),
            "recursive": self.recursive,
            "encode_missing": bool(self.encode_missing),
            "min_score": self.min_score,
            "max_q": self.max_q,
            "min_files": self.min_files,
            "limit": self.limit,
            "topk": 60,
            "kind": self.kind,
            "video": self.kind != "image",
            "evidence_per_dir": max(8, min(200, self.max_q or 8)),
        }
        # 查询范围（空项不注入 —— 与旧版 6747 行一致）
        body.update(self.scope.scope_args())
        t0 = time.perf_counter()

        def task():
            try:
                res = A.api_folder_match(ctx.api_url(), body)
            except Exception as e:
                ctx.log(f"比对失败：{e}")
                ctx.ui.post(self._finish_fail)
                return
            dt = (time.perf_counter() - t0) * 1000
            ctx.ui.post(lambda: self._arrived(res, dt))

        threading.Thread(target=task, daemon=True).start()

    def _finish_fail(self):
        self._busy = False
        self.btn_run.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.btn_run.setText(self._run_label())
        self.ctx.busy.set(False)
        self.ctx.status("失败")

    def _on_stop(self):
        self._engine.shutdown()
        self._finish_fail()
        self.ctx.log("已停止（后端请求可能仍在跑）")

    def _arrived(self, res: dict, dt: float):
        ctx = self.ctx
        self._busy = False
        self.btn_run.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.btn_run.setText(self._run_label())
        ctx.busy.set(False)

        self._absorb_durs(res)
        cands = res.get("candidates") or []
        groups = []
        for c in cands:
            g = mk_group(c)
            if g.thr_base is None:
                g.thr_base = self.min_score
            if not g.thr:
                g.thr = self.min_score
            g.shown = 0
            g.floor = False
            g.truncated = bool(res.get("truncated"))
            g.total_hint = int(res.get("total") or 0)
            self._rerank(g)
            groups.append(g)

        ctx.log(f"比对完成：{len(groups)} 个候选 · "
                f"{res.get('queried', 0)} 查询 / {res.get('hits_considered', 0)} 命中 · "
                f"{dt:.0f} ms")
        if not groups:
            self.tree.hide()
            self.empty.show()
            self.ctx.status("没有结果")
            self.ctx.log("没有找到相似组：试试降低相似度，或勾选「含子文件夹」")
            return

        self.empty.hide()
        self.tree.show()
        self.tree.set_groups(groups)
        # 新结果：上次预览的那个文件已经不在列表里了，「空格退出预览」的记账
        # 必须一起清掉 —— 否则再按空格会去关一个跟当前结果无关的文件。
        self._preview_path = ""
        self._sync_nav_hint()      # 新结果：不在预览态，提示回到「怎么操作」
        # 首屏缩略图：每组的头图 + 第一对
        keys = []
        for g in groups[:40]:
            if g.head_path:
                keys.append(thumb_key(g.head_path, g.head_fid))
            for ev in (g.items[:1] + g.rev[:1]):
                keys.append(thumb_key(ev.path, ev.fid))
                keys.append(thumb_key(ev.query_path, ev.query_fid))
        self._engine.request(keys, thumb_req_box(self.tree.box))
        ctx.status(f"找到 {len(groups)} 组")

    # ---------------- 时长 ----------------
    def _absorb_durs(self, res: dict) -> None:
        """后端白送的时长直接落本地表（不覆盖已有值）。"""
        durs = res.get("durs") or {}
        if not isinstance(durs, dict):
            return
        for path, sec in durs.items():
            try:
                d = float(sec)
            except (TypeError, ValueError):
                continue
            if d <= 0:
                continue
            p = norm_path(path)
            if not self._meta.get(p):
                self._meta[p] = d

    def _rerank(self, rec: Card2) -> None:
        """时长相同的对排前，同档内相似度降序。两条明细各自稳定排序。"""
        for lst in (rec.items, rec.rev):
            lst.sort(key=lambda e: (0 if dur_close(e) else 1, -e.score))
        rec.dur_same = sum(1 for e in rec.items if dur_close(e))

    # ---------------- 打开 / 预览 / 删除 ----------------
    def _open(self, path: str):
        try:
            open_path(path)
        except Exception as e:
            self.ctx.log(f"打开失败：{e}")

    def _reveal(self, path: str):
        try:
            reveal_path(path)
        except Exception as e:
            self.ctx.log(f"定位失败：{e}")

    def _on_nav_moved(self, path: str):
        """方向键移动了定位（第十七轮）。

        这里有**两条分支**，是本轮的核心：
        · **正在预览**（`_preview_path` 非空）→ 顺手把预览对象换成新位置
          （保留第十五轮「方向键调 QuickLook 预览资源」的行为）。
        · **还没预览** → **只更新状态栏**，绝不启动 QuickLook。
          用户明确要求「还没打开预览就可以定位方向」，如果每次移动都拉起
          QuickLook，那就不叫「定位」了，而是「每移一格弹一次预览窗」。
        """
        if self._preview_path:
            self._preview_now(path)
            return
        side_cn = "查询文件" if self.tree.current_nav_side() == "q" else "命中文件"
        self.ctx.status(f"已定位：{side_cn} · {dir_name(path)}  ·  {size_text(path)}"
                        "　（空格预览 / Delete 删除）")
        self._sync_nav_hint()

    def _on_delete_at_nav(self):
        """`Delete` 键：把当前定位那一侧的文件移入回收站，然后往下挪一格（第十七轮）。

        口径（经确认）：**只删当前定位的那一侧那一个文件** —— 和缩略图右上角
        的 ✕ 按钮一致，不是「整对都删」。删除一律走回收站，可还原。

        删完**自动往下挪一格（同一侧）**，方便连续删：
        连按 Delete 就是「把这一列里不要的一个个清掉」，不用每删一个再按一次 ↓。
        挪格用 `preview_step(1, 0)`，它自带「目标格为空就退回另一侧」的兜底。
        """
        path = self.tree.current_preview_path()
        if not path:
            self.ctx.log("没有可删除的资源（先比对出结果）")
            return
        if self._delete_now(path):
            self.tree.preview_step(1, 0)        # 往下挪一格，方便连删
        self._sync_nav_hint()

    def _preview_now(self, path: str):
        """单击缩略图 / 方向键 → QuickLook 预览（旧版语义：再点一次同一个 = 关掉）。"""
        quicklook_open(path, self.ctx.log)
        # 记下「现在预览的是谁」——空格退出预览时要靠它（第十六轮）。
        # QuickLook 的语义是「对同一个文件再调一次 = 关掉」，
        # 所以退出的实现就是把上次那个路径再发一次。
        self._preview_path = path
        self.ctx.status(f"{dir_name(path)}  ·  {size_text(path)}")
        self._sync_nav_hint()

    def _on_preview_toggle(self):
        """空格：没在预览就预览；正在预览就退出预览（第十六轮）。

        ⚠️ 「退出预览」的实现是**把上次那个路径再发一次** ——
        这是 QuickLook 唯一支持的关闭方式（同文件再来一次 = 关闭，
        不同文件 = 换预览对象，见 util.quicklook_open 的注释）。
        所以必须记着上次预览了哪个路径，否则退不掉。

        注（第十七轮）：退出预览**不再交还方向键** —— 导航现在是常驻的，
        退出后方向键继续用来定位（只挪位置、不开预览），空格再按可重新预览。
        """
        if self._preview_path:
            # 正在预览 → 关掉
            path = self._preview_path
            self._preview_path = ""
            quicklook_open(path, self.ctx.log)
            self.ctx.status("已退出预览（方向键仍可定位，空格再次预览）")
            self._sync_nav_hint()
            return
        # 没在预览 → 用当前定位位置预览（还没定位过就用当前行 / 第一行的默认侧）
        path = self.tree.current_preview_path()
        if not path:
            self.ctx.log("没有可预览的资源（先比对出结果）")
            return
        self._preview_now(path)

    def _on_preview_leave(self):
        """`Esc`：退出预览（第十七轮起不再「交还方向键」）。

        ⚠️ 这里去关 QuickLook 用的是**重发路径**那招（同文件再来一次 = 关闭）——
        原因：QuickLook 只接受「一个文件路径」当参数，命令行没有「请关掉」这种
        调用方式（见 util.quicklook_open 的注释）。所以必须记着上次预览了谁，
        这正是 `_preview_path` 的用途。

        没在预览时按 `Esc` 就是空操作 —— 导航本身不再需要「退出」。
        """
        if self._preview_path:
            path = self._preview_path
            self._preview_path = ""
            quicklook_open(path, self.ctx.log)
            self.ctx.status("已退出预览")
        else:
            self.ctx.status("当前没有在预览")
        self._sync_nav_hint()

    def _sync_nav_hint(self):
        """提示文案跟着「是否正在预览」切换（第十七轮改口径）。

        ⚠️ 判断依据从 `tree.preview_nav_active` 换成了 `self._preview_path`：
        导航现在是**常驻**的（`preview_nav_active` 恒为 True），
        能变的只有「有没有真的开着 QuickLook 预览」。
        """
        lbl = getattr(self, "lbl_nav", None)
        if lbl is None:
            return
        lbl.setText(NAV_HINT_PREVIEWING if self._preview_path else NAV_HINT_IDLE)

    def _delete_now(self, path: str) -> bool:
        """点某一侧的 ✕ / Delete 键 → 只删**那一侧**的文件进回收站（不弹确认，可还原）。

        用户报「点击删除会把右边的直接删了，回收站都找不着」—— 前半句就是
        「只认右边」的老毛病（现在按侧分），后半句是删除实现没走回收站。
        这里用 `delete_to_bin`，它有 send2trash → 回收站 / 回退永久删 的两级兜底。

        返回值（第十七轮）：**真的删掉了**才 True。Delete 键要靠它决定要不要
        往下挪一格 —— 没删成（文件已不在 / 是文件夹）就不该动光标，
        否则「没删掉却跳走了」会让人以为删成功了。
        """
        if not path:
            return False
        p = Path(path)
        if not p.exists():
            self.ctx.log(f"文件已经不在了：{dir_name(path)}")
            return False
        if p.is_dir():
            self.ctx.log("这是文件夹，不删（避免误删整夹）")
            return False
        if delete_to_bin(path, self.ctx.log):
            self.tree.mark_deleted(path)
            self.ctx.status(f"已移入回收站：{dir_name(path)}")
            return True
        return False

    def _delete_many(self, paths: list):
        """批量删除（多选后右键 → 删除选中的 N 个）——逐条走回收站，失败继续。"""
        paths = [p for p in (paths or []) if p]
        if not paths:
            return
        ok_n = 0
        for p in paths:
            if delete_to_bin(p, self.ctx.log):
                ok_n += 1
                self.tree.mark_deleted(p)
        self.ctx.log(f"批量删除完成：成功 {ok_n} / 共 {len(paths)}")
        self.ctx.status(f"已移入回收站 {ok_n} 个文件")

    # ============================================================
    # 加载更多（降阈值 / 时长优先）—— 旧版 App.match_load_more 的等价物
    # ============================================================
    def _load_more(self, idx: int) -> None:
        """「加载更多」被点了：第一次先做「时长优先」，之后逐级降阈值。"""
        if idx < 0 or idx >= len(self.tree.groups):
            return
        rec = self.tree.groups[idx]
        if not rec.dur_done:
            # 第一次：只捞「时长相同」的对（用户定的规则）
            self._send_more(idx, 0.0, dur_only=True)
            return
        nxt = self._next_thr(rec)
        rec.thr = nxt
        self.tree.more_busy(idx, True)
        self._send_more(idx, nxt, dur_only=False)

    def _next_thr(self, rec) -> float:
        """这一侧下一次该降到多少 = 当前下限 - MORE_STEP（不低于地板）。"""
        cur = rec.thr if rec.thr else (rec.thr_base or self.min_score)
        return max(MORE_FLOOR, round(float(cur) - MORE_STEP, 2))

    def _send_more(self, idx: int, thr: float, dur_only: bool) -> None:
        """发 /api/folder_match_more（旧版 5 参数原样透传语义）。"""
        ctx = self.ctx
        rec = self.tree.groups[idx]
        target_dir = rec.folder or ""
        if not target_dir or not self.folder:
            ctx.log("加载更多失败：目录失效，请重新比对一次。")
            self.tree.more_busy(idx, False)
            rec.dur_done = False
            return

        side = self.tree.side_key()
        # 自查：dir 与 target_dir 是同一个夹，必须让后端屏蔽「文件跟自己对上」
        # 那一格；并且只取正向一份（反向是把同一批对镜像列一遍，纯重复）。
        alone = bool(self.want_self)
        body = {
            "dir": str(self.folder),
            "target_dir": str(target_dir),
            "recursive": bool(self.recursive),
            "min_score": float(thr),
            "max_pairs": MORE_MAX_PAIRS,
            "per_file_best": not dur_only,
            "prefer": "auto",
            "max_q": int(rec.q_max or self.max_q),
            "kind": self.kind,
            "video": self.kind != "image",
            "side": "fwd" if (alone or side == "fwd") else "rev",
            "encode_missing": bool(self.encode_missing),
            # 视频多帧比对（备用方案）：勾了才传。这个接口是「夹 vs 夹」的局部
            # 两两比对，多帧的成本是「文件对数 × 帧数²」，几十个文件毫秒级。
            # 只给「文件夹:文件夹」「文件夹自查」用：
            #   · 「时长优先」那一趟只看时长，多帧白算一遍 → 不传；
            #   · 「文件夹:全库」的首屏是单帧分，展开却换成多帧分的话，同一个夹的
            #     分数前后对不上（两种口径混在一张表里没法读）→ 全库这条线一律不传。
            "multi_frame": (bool(self.multi_frame) and not dur_only
                            and bool(self.want_pair or self.want_self)),
            # 「最多列出 N 个」在双夹/自查里是**对数**上限（候选文件夹只有 1 个）。
            # 之前没传，所以这个框在这两档下改了没反应（第二十六轮）。
            "limit": int(self.limit or 0),
        }
        if alone:
            body["exclude_self"] = True
        # 查询范围只在「文件夹:全库」下生效：双夹/自查时 ScopeBar 是置灰的，
        # 界面上写着"暂不生效"，这里就**别传** —— 否则界面上说的是假的。
        if not (alone or self.pair):
            body.update(self.scope.scope_args())
        if dur_only:
            body["dur_only"] = True
            body["dur_tol"] = CLOSE_DUR_TOL
            ctx.log(f"【加载更多】先找时长相同的对：{dir_name(target_dir)}"
                    f"（容差 {CLOSE_DUR_TOL:.1f}s，不做相似度二次筛选）")
        n_q = int(rec.q_max or self.max_q)
        if alone:
            ctx.log(f"【加载更多】{dir_name(target_dir)} 夹内自查 · "
                    f"拿 {n_q} 个文件两两比、列出相似度 {thr:.2f} 以上的")
        else:
            ctx.log(f"【加载更多】{dir_name(target_dir)} · "
                    f"{'目标→源' if side == 'rev' else '源→目标'} · "
                    f"拿 {n_q} 个文件比、列出相似度 {thr:.2f} 以上的每一对")

        rec.more_busy = True if dur_only else rec.more_busy
        if dur_only:
            rec.dur_busy = True
            self.tree.more_busy(idx, True)

        def task():
            try:
                res = A.api_folder_match_more(ctx.api_url(), body)
            except Exception as e:
                msg = str(e)
                if "404" in msg:
                    msg += "（这个后端还是旧版本，重启一次后端后 /api/folder_match_more 才可用）"
                ctx.log(f"加载更多失败：{msg}")
                ctx.ui.post(lambda: self._more_fail(idx, dur_only))
                return
            ctx.ui.post(lambda: self._more_arrived(idx, res, side, dur_only))

        threading.Thread(target=task, daemon=True).start()

    def _more_fail(self, idx: int, dur_only: bool) -> None:
        """失败：按钮还原，别卡在 busy（dur_only 那次不算「做过」，可以再点）。"""
        if not (0 <= idx < len(self.tree.groups)):
            return
        rec = self.tree.groups[idx]
        rec.more_busy = False
        rec.dur_busy = False
        if dur_only:
            rec.dur_done = False
        self.tree.more_busy(idx, False)

    def _more_arrived(self, idx: int, res: dict, side: str,
                      dur_only: bool) -> None:
        """加载更多结果回来：用降阈值后的那一份**替换**当前明细。"""
        if not (0 <= idx < len(self.tree.groups)):
            return
        rec = self.tree.groups[idx]
        rec.more_busy = False
        rec.dur_busy = False
        res = res or {}
        self._absorb_durs(res)

        key = "rev" if side == "rev" else "items"
        evs = [mk_ev(e) for e in (res.get("evidence_rev" if side == "rev"
                                              else "evidence") or [])]
        if self.want_self:
            # 兜底：旧后端不认 exclude_self 时，回来的每一行都是「文件跟自己」。
            # 这里再滤一遍，并且把「后端太旧」说清楚 —— 否则用户看到的是
            # 满屏 100% 的自我配对，会以为功能坏了。
            before = len(evs)
            evs = [e for e in evs
                   if norm_path(e.query_path) != norm_path(e.path)]
            if before and not evs:
                ctx0 = self.ctx
                ctx0.log("自查没有拿到有效配对：这个后端不认 exclude_self"
                         "（旧版本会把每个文件跟它自己配上）。"
                         "重启一次 Drecall 后刷新重试。")
            # 去重：同一对的「左右对调」只留一条（后端已做，这里兜老后端）
            uniq = undupe_evs(evs)
            if len(uniq) < len(evs):
                self.ctx.log(f"自查去重：合并 {len(evs) - len(uniq)} 条"
                             f"「左右对调」的重复（{len(evs)} → {len(uniq)}）")
            evs = uniq
        setattr(rec, key, evs)
        rec.dur_showing = bool(dur_only)
        rec.loaded = True
        rec.shown = 0
        rec.floor = False
        if res.get("min_score") is not None:
            try:
                rec.thr = float(res["min_score"])
            except (TypeError, ValueError):
                pass
        rec.floor = rec.thr is not None and rec.thr <= MORE_FLOOR
        if dur_only:
            rec.dur_done = True
            rec.thr_base = rec.thr_base if rec.thr_base is not None \
                else (rec.thr or self.min_score)
            rec.dur_missing = len(res.get("dur_missing") or [])
        else:
            tot = res.get("total_rev" if side == "rev" else "total")
            if res.get("limited"):
                # 行数被「最多列出 N 个」截断了：别再提示"还有更多"——
                # 上限是用户自己设的，反复点「继续加载」也只会拿到同样多的行。
                rec.total_hint = len(evs)
                self.ctx.log(f"按「最多结果数」只显示前 {len(evs)} 行"
                             f"（本来有 {int(tot or 0)} 行）；调大那个数可以看全")
            else:
                rec.total_hint = int(tot or 0)
            rec.truncated = bool(res.get("truncated_rev" if side == "rev"
                                        else "truncated"))

        self._rerank(rec)
        ctx = self.ctx
        ctx.log(f"【加载更多】回来 {len(evs)} 行"
                + ("（时长优先那一趟）" if dur_only else f"（下限 {rec.thr:.2f}）"))
        # 多帧模式下一条都没有：多半是阈值还停在单帧那一档（多帧分数整体低一档）。
        # 不说清楚的话，用户会以为「勾了多帧反而什么都找不到」。
        if (not dur_only and not evs and bool(self.multi_frame)
                and rec.thr is not None and float(rec.thr) > 0.86):
            ctx.log(f"多帧口径下没有超过 {float(rec.thr):.2f} 的对："
                    "多帧分数整体比单帧低一档，把相似度调到 0.80~0.86 再试"
                    "（实测同一对单帧 0.92 ≈ 多帧 0.84）。")

        # 整段替换：重建这一组的明细行（只建第一页，其余交给分页）
        item = self.tree.topLevelItem(idx)
        if item is None:
            return
        was_expanded = item.isExpanded()
        item.takeChildren()
        # 顶层行的「N 项」（状态列）跟着更新
        item.setText(COL_STATE, f"{len(evs)} 项")
        if not was_expanded:
            ph = QTreeWidgetItem(item)
            ph.setText(COL_NAME, "…展开加载明细")
            ph.setForeground(COL_NAME, QColor(C["fg3"]))
            return
        n = min(PAGE_FIRST, len(evs))
        rec.shown = n
        self.tree._fill_rows(item, rec, 0, n)
        self.tree._queue_rest(item, rec, n)
        self.tree.viewport().update()

    def _popup_menu(self, gpos, path: str, kind: str):
        """右键菜单（对齐旧版 `match_file_menu`：表头/QuickLook/打开/定位/复制路径/复制目录/删除）。

        用 `ui.menu` 工厂，避免 Windows 原生菜单无视 QSS 导致「浅底浅字」看不清。
        旧版会区分文件/目录：目录不给 QuickLook 与删除。

        ⚠️ 菜单作用对象是**被点的那一侧那个文件**（`path` 由 MatchTree 按侧解析后传进来），
        不再一律指向命中文件 —— 这是「右键也只作用于右边」的修复点。
        """
        from pathlib import Path as _P
        is_dir = _P(path).is_dir() if path else False
        side_cn = "查询文件" if norm_path(path) and self.tree.is_query_side(path) \
            else "命中文件"
        m = make_menu(self)
        add_head(m, f"{'📁 ' if is_dir else '📄 '}{side_cn}：{dir_name(path) or str(path)}")
        add_sep(m)

        ql = None
        if not is_dir:
            ql = m.addAction("QuickLook 预览")
            ql.setEnabled(quicklook_available())
        a_open = m.addAction("打开" + ("文件夹" if is_dir else ""))
        a_rev = m.addAction("在资源管理器中定位")
        add_sep(m)
        a_cp = m.addAction("复制路径")
        a_cpd = m.addAction("复制所在目录")
        add_sep(m)
        # 多选后右键 → **分侧**批量删除（用户第六轮：「多选后右键选择删除
        # 得支持统一删除左边 和 统一删除右边」）。左/右按当前显示顺序解析，
        # 各自去重；只对非空的一侧给菜单项。
        left, right = self.tree.selected_sides()
        a_del_l = a_del_r = a_delm = None
        if len(left) + len(right) > 1:
            if left:
                a_del_l = add_danger(
                    m, f"统一删除左边（{len(left)} 个）到回收站",
                    lambda: self._delete_many(left))
            if right:
                a_del_r = add_danger(
                    m, f"统一删除右边（{len(right)} 个）到回收站",
                    lambda: self._delete_many(right))
            if a_del_l is None and a_del_r is None:
                # 理论不可达（selected_sides 与 selected_paths 同源），兜底
                sel_all = self.tree.selected_paths()
                a_delm = add_danger(
                    m, f"删除选中的 {len(sel_all)} 个文件到回收站",
                    lambda: self._delete_many(sel_all))
            add_sep(m)
        if not is_dir:
            a_del = add_danger(m, "删除到回收站", lambda: self._delete_now(path))

        act = m.exec(gpos)
        if act is None:
            return
        from PySide6.QtWidgets import QApplication
        if ql is not None and act == ql:
            self._preview_now(path)
        elif act == a_open:
            self._open(path)
        elif act == a_rev:
            self._reveal(path)
        elif act == a_cp:
            QApplication.clipboard().setText(path)
            self.ctx.log(f"已复制：{dir_name(path)}")
        elif act == a_cpd:
            d = str(path) if is_dir else str(_P(path).parent)
            QApplication.clipboard().setText(d)
            self.ctx.log(f"已复制目录：{d}")
        elif a_del_l is not None and act == a_del_l:
            self._delete_many(left)
        elif a_del_r is not None and act == a_del_r:
            self._delete_many(right)
        elif a_delm is not None and act == a_delm:
            self._delete_many(self.tree.selected_paths())
        elif a_del is not None and act == a_del:
            self._delete_now(path)

    # ---- 首次显示时懒加载查询范围列表 ----
    def showEvent(self, ev):
        super().showEvent(ev)
        try:
            self.scope.load()
        except Exception:
            pass

    # ---- 崩溃复位（CrashLog.add_resetter）----
    def reset_busy(self):
        """后台线程炸了之后把忙状态解开，别让按钮永久灰着。"""
        try:
            self._busy = False
            self.btn_run.setEnabled(True)
            self.btn_stop.setEnabled(False)
            self.btn_run.setText("开始比对")
            for i, rec in enumerate(self.tree.groups):
                rec.more_busy = False
                rec.dur_busy = False
                self.tree.more_busy(i, False)
            self.ctx.busy.set(False)
        except Exception:
            pass


def _safe_size(path: str) -> int:
    return file_size(path)


def size_text_raw(path: str) -> str:
    """可比对的大小串（用于判断两侧是否同大小）；取不到返回空串。"""
    n = file_size(path)
    return human_size(n) if n else ""
