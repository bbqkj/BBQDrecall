# -*- coding: utf-8 -*-
"""功能三 · 内容搜索

业务规则见 docs/SPEC-B-功能三至六.md 第二部分。

旧版是 tkinter Canvas 手绘虚拟滚动网格（自己算可视区、复用卡片）。
新版用 QListView(IconMode) + 自定义 delegate —— Qt 自带虚拟滚动，
只需在 delegate.paint 里画卡片，省掉整套手工可视区管理。

链路：
  文字/图片 → /api/search → HitGrid 铺卡片
  二次筛选（类型/来源/排除/分数/关键词）只筛**本次已返回**的结果，不重查库
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from PySide6.QtCore import (QAbstractListModel, QModelIndex, QRect, QSize, Qt,
                            QTimer, Signal)
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QHBoxLayout,
                               QLabel, QLineEdit, QListView, QPushButton,
                               QSlider, QSpinBox, QStyle,
                               QStyledItemDelegate, QVBoxLayout, QWidget)

from ..core import api as A
from ..core.const import THUMB_BOX
from ..core.models import Hit
from ..core.thumbs import ThumbEngine
from ..core.util import (dir_name, mid_elide, norm_path, open_path,
                         quicklook_available, quicklook_open, reveal_path,
                         under_dir)
from ..ui.menu import add_head, add_sep, make_menu
from ..ui.theme import C, SP_M, SP_S, cq
from ..ui.widgets import (Card, DropArea, EmptyState, ScopeBar, ScrollPage,
                          Segmented, SPIN_MAX, SPIN_W, SPIN_W4,
                          checkbox_row, make_spin, stable_combo_view,
                          attach_card_fullscreen)

# ---- 旧版类常量（HitGrid）----
CARD_W = 206
HIT_H = 300      # 普通卡：大图 + 3 行文字（第七轮补回相似度/类型）+ 按钮行
GRP_H = 372      # 分组卡更高：大图（方图）之下再留一条**独立的轮播条**（不叠在大图上）
THUMB_SIDE = CARD_W - 24

FILTER_DEBOUNCE_MS = 180
CLICK_DELAY = 320      # 单击延迟：等一等看是不是双击（QuickLook 语义）


def kind_label(kind: str) -> str:
    """命中侧类型的中文短标签（第七轮：卡片第 3 行补回「文件类型」）。"""
    return {"image": "图片", "video": "视频"}.get((kind or "").lower(), "其他")


# ============================================================
# 列表模型
# ============================================================
class HitModel(QAbstractListModel):
    """扁平条目列表：每项是 {"type":"hit"|"group", ...}。"""

    ROLE_ITEM = Qt.UserRole

    def __init__(self, engine: ThumbEngine, parent=None):
        super().__init__(parent)
        self.engine = engine
        self.items: list[dict] = []

    def set_items(self, items: list[dict]) -> None:
        self.beginResetModel()
        self.items = items
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.items)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self.items)):
            return None
        if role == self.ROLE_ITEM:
            return self.items[index.row()]
        return None

    def set_sel(self, row: int, sel: int) -> bool:
        """改分组卡当前选中的小图（`sel`）。

        ⚠️ **必须走这里，不能改 `index.data(ROLE_ITEM)`** —— PySide6 把 dict
        从 `data()` 返回时会**复制**一份（实测 `idx.data(ROLE_ITEM) is items[row]`
        为 False），改副本对模型毫无影响，下一次重绘又读回旧值。这正是
        「点小预览图不切换」反复出现的根因。
        """
        if not (0 <= row < len(self.items)):
            return False
        it = self.items[row]
        if it.get("type") != "group":
            return False
        g = it["group"]
        if not (0 <= sel < len(g.get("hits", []))):
            return False
        g["sel"] = sel
        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx, [self.ROLE_ITEM])
        return True

    def item_at(self, row: int) -> dict | None:
        if 0 <= row < len(self.items):
            return self.items[row]
        return None


def hit_thumb(h: Hit) -> str:
    return f"fid:{h.fid}" if h.fid else f"p:{norm_path(h.path)}"


class HitGrid(QListView):
    """图标网格视图。

    只多两个状态位：
      · `fill_mode` —— 缩略图「铺满裁剪」还是「完整不裁剪」（用户报缩略图被裁剪）；
      · `last_pos` —— **最近一次鼠标按下的视口坐标**。
        `clicked` 信号不带位置，而 `QCursor.pos()` 拿的是全局真光标 ——
        在「点击小预览图切换大图」这类**必须精确命中某一小格**的场景里，
        用真光标判定是不可靠的（全屏/多屏缩放/程序化点击都会错位）。
        所以在这里自己记一份按下坐标，页面按它做命中判定。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.fill_mode = False      # False = 不裁剪（默认），True = 铺满裁剪
        self.last_pos = None        # QPoint | None，视口坐标

    def mousePressEvent(self, ev):
        self.last_pos = ev.position().toPoint()
        super().mousePressEvent(ev)

    def mouseReleaseEvent(self, ev):
        self.last_pos = ev.position().toPoint()
        super().mouseReleaseEvent(ev)

    def reset_scroll(self) -> None:
        """把视口拉回顶部并清掉选中高亮。

        换数据时必须调用：`set_items()` 走 beginResetModel/endResetModel，
        Qt 只reset 模型与布局，**不会**把滚动条归零，
        于是刷新后视口还停在旧位置，用户看不到第一条新结果（"没有回归"）。
        """
        vbar = self.verticalScrollBar()
        vbar.setValue(0)
        # 清掉旧高亮，否则高亮会落到新数据的第一行上。
        # 注意必须传 QModelIndex()，传 None 会报 TypeError。
        self.setCurrentIndex(QModelIndex())
        self.viewport().update()


def current_of(it: dict) -> Hit:
    """一个条目当前指向的 Hit（分组卡取选中的那个）。"""
    if it["type"] == "hit":
        return it["hit"]
    g = it["group"]
    hits = g["hits"]
    k = min(int(g.get("sel", 0)), len(hits) - 1)
    return hits[k]


# ============================================================
# 卡片代理
# ============================================================
class HitDelegate(QStyledItemDelegate):
    """画三种卡片：普通命中 / 分组 / 占位。

    每张卡：顶部大图（THUMB_SIDE 见方）+ 三行文字 + 底部按钮行。
    """

    BTN_H = 22

    def __init__(self, view: QListView, model: HitModel):
        super().__init__(view)
        self.view = view
        self.model = model

    # ---- 尺寸 ----
    def sizeHint(self, opt, index: QModelIndex) -> QSize:
        it = index.data(HitModel.ROLE_ITEM)
        h = GRP_H if (it and it["type"] == "group") else HIT_H
        return QSize(CARD_W, h)

    # ---- 绘制 ----
    def paint(self, painter: QPainter, opt, index: QModelIndex):
        it = index.data(HitModel.ROLE_ITEM)
        if not it:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)

        r = opt.rect.adjusted(2, 2, -2, -2)
        hovered = bool(opt.state & QStyle.State_MouseOver)
        painter.setPen(QPen(cq("line2" if hovered else "line"), 1))
        painter.setBrush(cq("hover" if hovered else "card"))
        painter.drawRoundedRect(r.adjusted(0, 0, -1, -1), 10, 10)

        pad = 12
        x = r.left() + pad
        y = r.top() + pad
        w = r.width() - 2 * pad

        # 大图（方图）
        box = QRect(x, y, w, w)
        self._draw_thumb(painter, box, it)
        y = box.bottom() + 8

        # 文字块（文件名 / 目录 / 相似度）
        if it["type"] == "group":
            y = self._draw_group(painter, r, x, y, w, it)
        else:
            y = self._draw_hit(painter, r, x, y, w, it["hit"])

        # 分组卡轮播条：放在**文件名下方、按钮上方**（用户第六轮明确要求
        # 「每个项的小预览图得放在按钮上方 文件名下面 并且点击小图可以切换」）。
        if it["type"] == "group":
            band = self.strip_band(box, text_bottom=y)
            self._draw_strip(painter, band, it["group"])

        # 底部按钮行（打开 / 复制目录）——与 delegate 的 card_rects 严格对齐
        self.draw_buttons(painter, opt, it)
        painter.restore()

    def _draw_thumb(self, painter: QPainter, box: QRect, it: dict):
        """画大预览图（分组卡只画大图本身，轮播条由 `_draw_strip` 另画在下方）。"""
        h = current_of(it)
        pm = self.model.engine.cached(hit_thumb(h)) if h else None
        painter.setPen(Qt.NoPen)
        painter.setBrush(cq("sunken"))
        painter.drawRoundedRect(box, 8, 8)

        img_box = box

        if pm is None:
            painter.setPen(QPen(QColor(C["line2"]), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(img_box.adjusted(0, 0, -1, -1), 8, 8)
            painter.setPen(QColor(C["fg3"]))
            f = QFont()
            f.setPointSizeF(8.5)
            painter.setFont(f)
            painter.drawText(img_box, Qt.AlignCenter, "加载中…")
        else:
            # 不裁剪：等比缩放到完整放进 box，居中 + 圆角裁背景
            # （旧版是 KeepAspectRatioByExpanding → 铺满会切边，用户报「缩略图被裁剪」）
            if self.view.fill_mode:
                scaled = pm.scaled(img_box.size(), Qt.KeepAspectRatioByExpanding,
                                   Qt.SmoothTransformation)
            else:
                scaled = pm.scaled(img_box.size(), Qt.KeepAspectRatio,
                                   Qt.SmoothTransformation)
            from PySide6.QtGui import QPainterPath
            painter.save()
            cp = QPainterPath()
            cp.addRoundedRect(img_box.adjusted(0, 0, -1, -1), 8, 8)
            painter.setClipPath(cp, Qt.IntersectClip)
            sx = img_box.left() + (img_box.width() - scaled.width()) // 2
            sy = img_box.top() + (img_box.height() - scaled.height()) // 2
            painter.drawPixmap(sx, sy, scaled)
            painter.restore()

        # 右上角相似度胶囊（第七轮：卡片文字块已补「相似度 xx%」，
        # 这里再给一个贴着缩略图的角标，扫一眼就能看出高低）。
        if h is not None:
            self._draw_score_capsule(painter, box, h)

    def _draw_score_capsule(self, painter: QPainter, box: QRect, h: Hit):
        """缩略图右上角画「xx%」胶囊。"""
        pct = int(round(h.score * 100))
        text = f"{pct}%"
        f = QFont()
        f.setPointSizeF(8.0)
        f.setBold(True)
        painter.setFont(f)
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(text)
        cw = tw + 12
        ch = 17
        cap = QRect(box.right() - cw - 5, box.top() + 5, cw, ch)
        tone = C["ok"] if h.score > 0.9 else (
            C["warn"] if h.score > 0.75 else C["fg2"])
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 150))
        painter.drawRoundedRect(cap, 8, 8)
        painter.setPen(QColor(tone))
        painter.drawText(cap, Qt.AlignCenter, text)
        painter.setPen(Qt.NoPen)

    @staticmethod
    def strip_band(img_box: QRect, text_bottom: int = 0) -> QRect:
        """分组卡轮播条所占的横向条带（在**文件名下方、按钮上方**）。

        用户第六轮明确：「每个项的小预览图得放在按钮上方 文件名下面
        并且点击小图可以切换」—— 所以条带起点由文字块底部（`text_bottom`）决定，
        不再挂在大图下面。传 0 时回退到「大图正下方」，方便单测直接算几何。

        条带几何只此一处定义，`_draw_strip`（画）与 `strip_rects`（点）共用，
        保证画在哪就点在哪。
        """
        h = 34
        top = (text_bottom + 8) if text_bottom else (img_box.bottom() + 6)
        return QRect(img_box.left(), top, img_box.width(), h)

    def _draw_strip(self, painter: QPainter, band: QRect, g: dict):
        """分组卡：缩略图条里前 6 个命中各一张小图（点一下切换大图）。

        旧版这里只画了 6 个色块（无预览图），用户要求「同路径合并成组
        没有小预览图」→ 改成真的画出每个命中的缩略图。
        """
        hits = g["hits"][:6]
        if not hits:
            return
        n = len(hits)
        gap = 3
        bw = max(6, (band.width() - gap * (n - 1)) // n)
        side = h = band.height()
        painter.setPen(Qt.NoPen)
        for i, hs in enumerate(hits):
            cell = QRect(band.left() + i * (bw + gap), band.top(), bw, h)
            sel = (i == int(g.get("sel", 0)))
            pm = self.model.engine.cached(hit_thumb(hs))
            if pm is not None:
                sc = pm.scaled(cell.size(), Qt.KeepAspectRatioByExpanding,
                               Qt.SmoothTransformation)
                painter.save()
                from PySide6.QtGui import QPainterPath
                cp = QPainterPath()
                cp.addRoundedRect(cell.adjusted(0, 0, -1, -1), 3, 3)
                painter.setClipPath(cp, Qt.IntersectClip)
                painter.drawPixmap(
                    cell.left() + (cell.width() - sc.width()) // 2,
                    cell.top() + (cell.height() - sc.height()) // 2, sc)
                painter.restore()
            else:
                # 未到货：先占位，别留空洞
                f = QFont()
                f.setPointSizeF(7.0)
                painter.setFont(f)
                painter.setBrush(cq("sunken"))
                painter.drawRoundedRect(cell.adjusted(0, 0, -1, -1), 3, 3)
                painter.setPen(QColor(C["fg3"]))
                painter.drawText(cell, Qt.AlignCenter, str(i + 1))
                painter.setPen(Qt.NoPen)
            # 当前选中：方框高亮
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(C["accent"] if sel else C["line2"]),
                                2 if sel else 1))
            painter.drawRoundedRect(cell.adjusted(0, 0, -1, -1), 3, 3)
            painter.setPen(Qt.NoPen)

    def _draw_hit(self, painter: QPainter, r: QRect, x: int, y: int, w: int,
                  h: Hit) -> int:
        """单命中卡文字块（**三行**）。

        用户第六轮：「不勾选 同路径合并成组 每个项 2 行都是文件名
        第一行应该是文件夹目录」—— 第 1 行必须是**所在文件夹目录**。
        用户第七轮：「不勾选 同路径合并成组 项的内容 丢失百分比和文件类型」
        —— 所以第 3 行补回 `相似度 xx%` + 文件类型（图片/视频）。

        ⚠️ 目录名必须用 `Path(...).parent.name` —— `dir_name()` 取的是
        `Path(p).name`，对**文件路径**会返回文件名本身（上一版就是因此两行一样）。
        """
        # 第 1 行：所在文件夹目录（用户明确要求放第一行）
        folder = h.folder or str(Path(h.path).parent)
        painter.setPen(QColor(C["fg3"]))
        f1 = QFont()
        f1.setPointSizeF(8.5)
        painter.setFont(f1)
        painter.drawText(QRect(x, y, w, 16), Qt.AlignLeft | Qt.AlignVCenter,
                         mid_elide(dir_name(folder), 26))
        y += 17

        # 第 2 行：文件名
        f2 = QFont()
        f2.setPointSizeF(9.0)
        f2.setBold(True)
        painter.setFont(f2)
        painter.setPen(QColor(C["fg"]))
        painter.drawText(QRect(x, y, w, 15), Qt.AlignLeft | Qt.AlignVCenter,
                         mid_elide(h.name or Path(h.path).name, 26))
        y += 16

        # 第 3 行：相似度百分比 + 文件类型（第七轮补回）
        pct = int(round(h.score * 100))
        painter.setPen(QColor(C["accent"]))
        f3 = QFont()
        f3.setPointSizeF(8.5)
        painter.setFont(f3)
        painter.drawText(QRect(x, y, w, 15), Qt.AlignLeft | Qt.AlignVCenter,
                         f"相似度 {pct}%")
        # 类型右对齐（图片 / 视频）
        painter.setPen(QColor(C["fg3"]))
        painter.drawText(QRect(x, y, w, 15), Qt.AlignRight | Qt.AlignVCenter,
                         kind_label(h.kind))
        return y + 18

    def _draw_group(self, painter: QPainter, r: QRect, x: int, y: int, w: int,
                    it: dict) -> int:
        """分组卡文字块。返回文字块底部 y（轮播条要接在这下面）。"""
        g = it["group"]
        hits = g["hits"]
        best = int(round(g["best"] * 100))
        f1 = QFont()
        f1.setPointSizeF(9.0)
        f1.setBold(True)
        painter.setFont(f1)
        painter.setPen(QColor(C["warn"]))
        painter.drawText(QRect(x, y, w, 16), Qt.AlignLeft | Qt.AlignVCenter,
                         f"{len(hits)} 个文件 · 最高 {best}%")
        y += 17

        # 第 1 行：文件夹目录
        painter.setPen(QColor(C["fg3"]))
        painter.drawText(QRect(x, y, w, 15), Qt.AlignLeft | Qt.AlignVCenter,
                         mid_elide(dir_name(g["dir"]), 26))
        y += 15

        # 第 2 行：当前轮播到的那张的文件名（点轮播条会变）
        cur = current_of(it)
        f2 = QFont()
        f2.setPointSizeF(8.5)
        painter.setFont(f2)
        painter.setPen(QColor(C["fg"]))
        painter.drawText(QRect(x, y, w, 15), Qt.AlignLeft | Qt.AlignVCenter,
                         mid_elide(cur.name or Path(cur.path).name, 24))
        y += 15

        # 第 3 行：这张的相似度
        painter.setPen(QColor(C["accent"]))
        painter.drawText(QRect(x, y, w, 16), Qt.AlignLeft | Qt.AlignVCenter,
                         f"相似度 {int(cur.score * 100)}%")
        return y + 16

    def group_text_bottom(self, opt_rect: QRect) -> int:
        """复算分组卡文字块底部 y —— 与 `_draw_group` 同一套步进，
        供 `strip_rects` 定位轮播条（画/点必须一致）。"""
        r = opt_rect.adjusted(2, 2, -2, -2)
        pad = 12
        w = r.width() - 2 * pad
        y = r.top() + pad + w + 8     # 大图底边 + 8
        y += 17 + 15 + 15 + 16        # 三行文字 + 行距
        return y

    # ---- 卡内按钮：由页面委托处理，delegate 只负责画 ----
    def card_rects(self, opt_rect: QRect) -> dict:
        """算出卡内两个按钮的矩形（打开 / 复制目录）。"""
        r = opt_rect.adjusted(2, 2, -2, -2)
        pad = 12
        bw = (r.width() - 2 * pad - 6) // 2
        by = r.bottom() - pad - self.BTN_H + 2
        return {
            "open": QRect(r.left() + pad, by, bw, self.BTN_H),
            "copy_dir": QRect(r.left() + pad + bw + 6, by, bw, self.BTN_H),
        }

    def draw_buttons(self, painter: QPainter, opt, it: dict) -> None:
        """卡片底部两个按钮（打开 / 复制目录），悬停变色。

        用户第四轮明确要求「项打开按钮该复制目录」—— 原第二格是「定位」，
        改成「复制目录」（直接把该项所在目录拷进剪贴板，比弹出资源管理器更常用）。
        """
        rects = self.card_rects(opt.rect)
        labels = (("open", "打开"), ("copy_dir", "复制目录"))
        f = QFont()
        f.setPointSizeF(8.0)
        painter.setFont(f)
        for key, text in labels:
            br = rects[key]
            hover = opt.state & QStyle.State_MouseOver
            painter.setPen(QPen(QColor(C["line2"]), 1))
            painter.setBrush(cq("hover" if hover else "sunken"))
            painter.drawRoundedRect(br.adjusted(0, 0, -1, -1), 5, 5)
            painter.setPen(QColor(C["accent"] if hover else C["fg2"]))
            painter.drawText(br, Qt.AlignCenter, text)

    def strip_rects(self, opt_rect: QRect, g: dict) -> list[tuple[int, QRect]]:
        """分组卡缩略图条每一小段的命中矩形（供点击切换 sel）。

        几何来自 `strip_band()` —— 与 `_draw_strip` 同一处定义，
        保证「画在哪就点在哪」（上一轮的叠层问题就是两者各算了一套）。
        """
        r = opt_rect.adjusted(2, 2, -2, -2)
        pad = 12
        box_w = r.width() - 2 * pad
        big = QRect(r.left() + pad, r.top() + pad, box_w, box_w)
        band = self.strip_band(big, self.group_text_bottom(opt_rect))
        n = min(6, len(g["hits"]))
        if n <= 0:
            return []
        gap = 3
        bw = max(6, (band.width() - gap * (n - 1)) // n)
        return [(i, QRect(band.left() + i * (bw + gap), band.top(),
                          bw, band.height())) for i in range(n)]


# ============================================================
# 页面
# ============================================================
class SearchPage(ScrollPage):
    """功能三页面。"""

    def __init__(self, ctx, parent=None):
        super().__init__("内容搜索", "用一句话描述，或丢一张图，搜出画面相符的资源")
        self.ctx = ctx
        self.hits: list[Hit] = []
        self.kind = None
        self.min_score = 0.25
        self.limit = 60
        self.grouped = False
        self.rf_kind = None
        self.rf_score = 0
        self.rf_kw = ""
        self._busy = False
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(FILTER_DEBOUNCE_MS)
        self._filter_timer.timeout.connect(self.apply_filter)
        # 单击延迟预览：点缩略图 QuickLook，但等一等看是不是双击
        self._click_timer = QTimer(self)
        self._click_timer.setSingleShot(True)
        self._click_timer.setInterval(CLICK_DELAY)
        self._click_timer.timeout.connect(self._fire_preview)
        self._click_path = ""
        self._engine = ThumbEngine(self._load_thumb, parent=self)
        self._build()

    # ---- 缩略图 ----
    def _load_thumb(self, key: str, box: int) -> QPixmap | None:
        from PySide6.QtGui import QImage
        kind, _, val = key.partition(":")
        if kind == "fid" and val:
            try:
                raw = A.api_bytes(f"{self.ctx.api_url()}/api/thumb/{val}?size={box}", 20)
            except Exception:
                return None
            img = QImage()
            img.loadFromData(raw)
            if img.isNull():
                return None
        else:
            img = QImage(val)
            if img.isNull():
                return None
        if img.width() > box or img.height() > box:
            # 只做"缩小"预缩放，用 KeepAspectRatio（不裁边）——
            # 真正铺满/不裁是绘制时按 fill_mode 决定的，这里裁了就没法还原。
            img = img.scaled(box, box, Qt.KeepAspectRatio,
                             Qt.SmoothTransformation)
        return QPixmap.fromImage(img)

    # ---- 构建 ----
    def _build(self):
        ctx = self.ctx

        # 卡片1：查询
        c1 = Card("查询")
        self.c1 = c1
        self.drop = DropArea("丢一张图片进来，按图搜图",
                             "也可以直接输入文字描述（如「海边 日落」）。",
                             accept_dirs=True, accept_files=True)
        self.drop.dropped.connect(self._on_drop)
        self.drop.setToolTip("拖入一张图片做「以图搜图」，或拖入一个含图片的文件夹。")
        c1.body().addWidget(self.drop)

        row = QHBoxLayout()
        row.setSpacing(SP_S)
        self.q_edit = QLineEdit()
        self.q_edit.setPlaceholderText("用一句话描述你想要的画面…")
        self.q_edit.setToolTip("用自然语言描述画面（如「海边 日落 剪影」），回车即搜。")
        self.q_edit.returnPressed.connect(self.do_text)
        row.addWidget(self.q_edit, 1)
        self.btn_text = QPushButton("搜索")
        self.btn_text.setObjectName("Primary")
        self.btn_text.setCursor(Qt.PointingHandCursor)
        self.btn_text.setToolTip("按上面的文字描述搜索")
        self.btn_text.clicked.connect(self.do_text)
        row.addWidget(self.btn_text)
        self.btn_img = QPushButton("按图搜索")
        self.btn_img.setCursor(Qt.PointingHandCursor)
        self.btn_img.setToolTip("选一张本地图片，按画面相似度搜索")
        self.btn_img.clicked.connect(self.do_image)
        row.addWidget(self.btn_img)
        c1.body().addLayout(row)

        # 查询集 / 目录 / 去除集（空 = 全库，与网页端同一套范围语义）
        self.scope = ScopeBar(ctx, key="scope_query")
        c1.body().addWidget(self.scope)
        self.scope.bind_prefs()

        self.add(c1)

        # 卡片2：搜索选项
        self.c_opt = Card("搜索选项")
        srow = QHBoxLayout()
        srow.setSpacing(SP_M)
        l1 = QLabel("类型")
        l1.setObjectName("FieldLabel")
        srow.addWidget(l1)
        self.seg_kind = Segmented(["全部", "图片", "视频"], "全部")
        self.seg_kind.changed.connect(self._on_kind)
        self.seg_kind.tip("只搜这一类资源；「全部」把图片和视频一起搜。")
        srow.addWidget(self.seg_kind)

        l2 = QLabel("相似度下限")
        l2.setObjectName("FieldLabel")
        srow.addWidget(l2)
        self.sld = QSlider(Qt.Horizontal)
        self.sld.setRange(0, 100)          # 上限放到 100（旧版只到 90，搜不出高分）
        self.sld.setValue(int(self.min_score * 100))
        self.sld.setFixedWidth(140)
        self.sld.setToolTip("发给后端的最低相似度：越高结果越少但越准。")
        self.sld.valueChanged.connect(self._on_score)
        srow.addWidget(self.sld)
        self.lb_score = QLabel(f"{int(self.min_score * 100)}%")
        self.lb_score.setObjectName("FieldHint")
        self.lb_score.setFixedWidth(38)
        srow.addWidget(self.lb_score)

        l3 = QLabel("返回条数")
        l3.setObjectName("FieldLabel")
        srow.addWidget(l3)
        self.spin_limit = make_spin(self.limit, 10, SPIN_MAX, SPIN_W4)
        self.spin_limit.setSingleStep(10)
        self.spin_limit.setToolTip("一次最多返回多少条结果（没有上限）。")
        self.spin_limit.valueChanged.connect(self._on_limit)
        srow.addWidget(self.spin_limit)
        srow.addStretch(1)
        # 包一层容器：简约模式要整行收掉它
        self.row_opts = QWidget()
        self.row_opts.setLayout(srow)
        self.c_opt.body().addWidget(self.row_opts)

        self.boxes_w, self.boxes = checkbox_row([
            ("group", "同路径合并成组"),
            ("compact", "紧凑模式"),
        ])
        self.boxes["group"].setToolTip(
            "把同一目录下的多个命中合并成一张卡，卡底缩略图条可切换查看。")
        self.boxes["compact"].setToolTip(
            "收掉查询范围卡与选项行，只留必要控件 —— 取消勾选即可切回。")
        self.boxes["group"].toggled.connect(self._on_group)
        self.boxes["compact"].toggled.connect(self._on_compact)
        self.c_opt.body().addWidget(self.boxes_w)
        self.add(self.c_opt)

        # 卡片3：结果
        self.c_res = Card("搜索结果", "只筛本次已返回的结果，不重新查库")

        # 二次筛选行
        frow = QHBoxLayout()
        frow.setSpacing(SP_M)
        fl = QLabel("二次筛选")
        fl.setObjectName("FieldLabel")
        frow.addWidget(fl)

        self.seg_rf = Segmented(["全部", "图片", "视频"], "全部")
        self.seg_rf.changed.connect(self._on_rf_kind)
        frow.addWidget(self.seg_rf)

        kw_l = QLabel("关键词")
        kw_l.setObjectName("FieldLabel")
        frow.addWidget(kw_l)
        self.kw_edit = QLineEdit()
        self.kw_edit.setPlaceholderText("按文件名 / 目录过滤…")
        self.kw_edit.setFixedWidth(160)
        self.kw_edit.textChanged.connect(self._schedule_filter)
        frow.addWidget(self.kw_edit)

        # 目录（来源）：只列本次结果里出现过的来源名（旧版 7308 行同口径）
        src_l = QLabel("目录")
        src_l.setObjectName("FieldLabel")
        frow.addWidget(src_l)
        self.rf_source = QComboBox()
        self.rf_source.setView(stable_combo_view())   # 固定行高，展开不闪
        self.rf_source.addItem(ScopeBar.ALL_SRC)
        self.rf_source.setMinimumWidth(110)
        self.rf_source.currentIndexChanged.connect(
            lambda _i: self.apply_filter())
        frow.addWidget(self.rf_source)

        # 去除集：按路径前缀剔掉结果（纯本地过滤）
        exc_l = QLabel("去除集")
        exc_l.setObjectName("FieldLabel")
        frow.addWidget(exc_l)
        self.rf_exclude = QComboBox()
        self.rf_exclude.setView(stable_combo_view())
        self.rf_exclude.addItem(ScopeBar.NO_EXC)
        self.rf_exclude.setMinimumWidth(110)
        self.rf_exclude.currentIndexChanged.connect(
            lambda _i: self.apply_filter())
        frow.addWidget(self.rf_exclude)

        self.btn_rf_reset = QPushButton("重置筛选")
        self.btn_rf_reset.setObjectName("Link")
        self.btn_rf_reset.setCursor(Qt.PointingHandCursor)
        self.btn_rf_reset.clicked.connect(self.reset_filter)
        frow.addWidget(self.btn_rf_reset)

        self.btn_clear = QPushButton("清空结果")
        self.btn_clear.setObjectName("Link")
        self.btn_clear.setCursor(Qt.PointingHandCursor)
        self.btn_clear.clicked.connect(self.clear_results)
        frow.addWidget(self.btn_clear)
        frow.addStretch(1)
        self.c_res.body().addLayout(frow)

        # 第二行筛选：相似度过滤 + 缩略图不裁剪开关
        frow2 = QHBoxLayout()
        frow2.setSpacing(SP_M)
        sc_l = QLabel("相似度过滤")
        sc_l.setObjectName("FieldLabel")
        frow2.addWidget(sc_l)
        self.rf_sld = QSlider(Qt.Horizontal)
        self.rf_sld.setRange(0, 100)
        self.rf_sld.setValue(int(self.rf_score))
        self.rf_sld.setFixedWidth(160)
        self.rf_sld.valueChanged.connect(self._on_rf_score)
        frow2.addWidget(self.rf_sld)
        self.lb_rf_score = QLabel(f"≥ {int(self.rf_score)}%")
        self.lb_rf_score.setObjectName("FieldHint")
        self.lb_rf_score.setFixedWidth(56)
        frow2.addWidget(self.lb_rf_score)

        self.cb_fit = QCheckBox("缩略图不裁剪")
        self.cb_fit.setChecked(True)
        self.cb_fit.setToolTip("勾选：完整显示整张图（可能留白）；"
                              "取消：铺满卡片（会切掉边缘）")
        self.cb_fit.toggled.connect(self._on_fit_mode)
        frow2.addWidget(self.cb_fit)
        frow2.addStretch(1)
        self.c_res.body().addLayout(frow2)

        self.rf_hint = QLabel("还没有结果")
        self.rf_hint.setObjectName("CardHint")
        self.c_res.body().addWidget(self.rf_hint)

        # 「查询命中 · 接口时间」这类描述（用户第五轮：「查询命中 接口时间
        # 那些文字描述没有搬运」）。旧版在 `_search_done` 里往 q_status 写的
        # 就是这一串：label · 命中 N 条 · 后端 X ms · 扫描 Y 帧 · 范围 Z。
        # 单独一个标签，跑完搜索就填上，不跟过滤统计混在一起。
        self.api_hint = QLabel("")
        self.api_hint.setObjectName("CardHint")
        self.api_hint.setWordWrap(True)
        self.c_res.body().addWidget(self.api_hint)

        self.empty = EmptyState("搜索结果会显示在这里",
                                "输入文字或丢一张图，然后点「搜索」。")
        self.c_res.body().addWidget(self.empty)

        self.view = HitGrid()
        self.model = HitModel(self._engine)
        self.view.setModel(self.model)
        self.view.setViewMode(QListView.IconMode)
        self.view.setResizeMode(QListView.Adjust)
        self.view.setMovement(QListView.Static)
        self.view.setWrapping(True)
        self.view.setUniformItemSizes(False)
        self.view.setSpacing(4)
        self.view.setSelectionMode(QListView.SingleSelection)
        self.view.setMouseTracking(True)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.setItemDelegate(HitDelegate(self.view, self.model))
        self.view.setMinimumHeight(520)
        self.view.hide()
        self.view.customContextMenuRequested.connect(self._on_menu)
        self.view.clicked.connect(self._on_view_clicked)
        self.view.doubleClicked.connect(self._on_view_dbl)
        self.c_res.body().addWidget(self.view)
        # 结果区右上角的全屏图标（第十八轮）：点一下 → 这张卡占满整个标签页。
        self.btn_fs = attach_card_fullscreen(self, self.c_res, self.view)
        self.add(self.c_res)

        self._engine.batch.connect(lambda *_: self.view.viewport().update())

        ctx.prefs.bind("q_kind",
                       lambda: self.seg_kind.value(),
                       lambda v: self.seg_kind.select(str(v), emit=False))
        ctx.prefs.bind("q_group",
                       lambda: self.boxes["group"].isChecked(),
                       self.boxes["group"].setChecked)
        ctx.prefs.bind("q_compact",
                       lambda: self.boxes["compact"].isChecked(),
                       self.boxes["compact"].setChecked)
        ctx.prefs.bind("q_score", lambda: int(self.sld.value()),
                       lambda v: self.sld.setValue(int(v)))
        ctx.prefs.bind("q_limit", lambda: int(self.spin_limit.value()),
                       lambda v: self.spin_limit.setValue(int(v)))
        ctx.prefs.bind("q_query", lambda: self.q_edit.text(),
                       lambda v: self.q_edit.setText(str(v)))
        ctx.prefs.bind("q_rf_score", lambda: int(self.rf_sld.value()),
                       lambda v: self.rf_sld.setValue(int(v)))
        ctx.prefs.bind("q_fit", lambda: self.cb_fit.isChecked(),
                       self.cb_fit.setChecked)
        ctx.prefs.watch(self.seg_kind.changed, self.seg_rf.changed,
                        self.boxes["group"].toggled,
                        self.boxes["compact"].toggled,
                        self.sld.valueChanged, self.spin_limit.valueChanged,
                        self.q_edit.textChanged, self.rf_sld.valueChanged,
                        self.cb_fit.toggled)

    # ---- 选项回调 ----
    def _on_kind(self, label: str) -> None:
        new = {"全部": None, "图片": "image", "视频": "video"}.get(label)
        if new != self.kind:
            self.ctx.log(f"搜索类型：{label}"
                         + ("（不限类型）" if new is None else ""))
        self.kind = new

    def _on_score(self, v: int) -> None:
        self.min_score = v / 100.0
        self.lb_score.setText(f"{v}%")

    def _on_limit(self, v: int) -> None:
        self.limit = int(v)

    def _on_group(self, on: bool) -> None:
        if on != self.grouped:
            self.ctx.log("同路径合并成组：" + ("已开启" if on else "已关闭"))
        self.grouped = on
        self.apply_filter()

    def _on_compact(self, on: bool) -> None:
        """简约模式：收掉「搜索范围」卡与选项行。

        ⚠️ 不能把 `self.c_opt` 整张卡隐藏 —— 「紧凑模式」勾选框就在这张卡里，
        一旦藏起来用户就再也找不到切回来的入口（旧版实测踩过这个坑）。
        只收选项行，勾选框所在的那一行永远留着。
        """
        self.c1.setVisible(not on)              # 搜索范围卡
        self.c_opt.setVisible(True)             # 搜索选项卡：必须留
        self.row_opts.setVisible(not on)        # 类型/相似度/条数 行
        self.boxes_w.setVisible(True)           # 勾选框行：回来的路
        if on:
            self.ctx.log("简约模式已开启 —— 取消勾选「紧凑模式」即可切回")
        else:
            self.ctx.log("简约模式已关闭")

    def _on_rf_kind(self, label: str) -> None:
        self.rf_kind = {"全部": None, "图片": "image", "视频": "video"}.get(label)
        self._schedule_filter()

    def _on_rf_score(self, v: int) -> None:
        """二次筛选：相似度过滤（用户要求「搜索结果缺少相似度过滤」）。"""
        self.rf_score = int(v)
        self.lb_rf_score.setText(f"≥ {int(v)}%")
        self._schedule_filter()

    def _on_fit_mode(self, on: bool) -> None:
        """缩略图不裁剪开关（用户要求「缩略图被裁剪 得支持不裁剪」）。"""
        self.view.fill_mode = not on
        self.view.viewport().update()
        log = self.ctx.log
        log("缩略图：完整显示（不裁剪）" if on else "缩略图：铺满卡片（会裁剪边缘）")

    def _schedule_filter(self) -> None:
        # 关键词要以输入框为准同步过来 —— 否则 rf_kw 永远是初始的 ""，
        # 输入框里打什么都没人理（改的是框、筛的是空串）。
        self.rf_kw = self.kw_edit.text().strip().lower()
        self._filter_timer.start()

    # ---- 筛选重置 / 清空 ----
    def _rf_reset_widgets(self) -> None:
        """三个下拉 + 关键词框统一复位（新一批结果/重置筛选共用）。"""
        self.rf_kind = None
        self.rf_score = 0
        self.rf_kw = ""
        self.seg_rf.select("全部", emit=False)
        for cb, first in ((self.rf_source, ScopeBar.ALL_SRC),
                          (self.rf_exclude, ScopeBar.NO_EXC)):
            if cb is not None:
                cb.blockSignals(True)
                cb.setCurrentIndex(0)
                cb.blockSignals(False)
        self.kw_edit.blockSignals(True)
        self.kw_edit.clear()
        self.kw_edit.blockSignals(False)
        if getattr(self, "rf_sld", None) is not None:
            self.rf_sld.blockSignals(True)
            self.rf_sld.setValue(0)
            self.rf_sld.blockSignals(False)
            self.lb_rf_score.setText("≥ 0%")

    def reset_filter(self) -> None:
        """把二次筛选条件全部复位（否则上次的关键词/来源会静默粘住）。"""
        self._rf_reset_widgets()
        self.apply_filter()
        self.ctx.log("二次筛选已重置")

    def clear_results(self) -> None:
        """清空结果（保留筛选条件）。"""
        self.hits = []
        self._engine.clear()
        self.apply_filter()
        self.ctx.log("搜索结果已清空")

    # ---- 卡片内点击：按钮 / 分组缩略图条 ----
    def _hit_cards(self):
        """当前可见卡片的 (rect, item) 列表。"""
        out = []
        for row in range(self.model.rowCount()):
            idx = self.model.index(row, 0)
            it = self.model.item_at(row)
            if it is not None:
                out.append((self.view.visualRect(idx), it))
        return out

    def _on_view_clicked(self, index) -> None:
        it = index.data(HitModel.ROLE_ITEM) if index.isValid() else None
        if not it:
            return
        # 用视图自己记的**按下坐标**（clicked 信号不带位置；用全局光标会错位）
        pos = self.view.last_pos
        if pos is None:
            pos = self.view.viewport().mapFromGlobal(self.cursor().pos())
        rect = self.view.visualRect(index)
        dl = self.view.itemDelegate()
        rel = pos - rect.topLeft()
        local = QRect(0, 0, rect.width(), rect.height())
        # 分组卡：底部缩略图条 → 切换 sel（**只在这里响应**，不再与预览抢）
        # ⚠️ 用 model.set_sel（改模型里的真 dict），不要改 index.data 的副本。
        if it["type"] == "group":
            for i, sr in dl.strip_rects(local, it["group"]):
                if sr.contains(rel) and i < len(it["group"]["hits"]):
                    if self.model.set_sel(index.row(), i):
                        self.view.viewport().update(rect)
                    return
        # 卡内按钮
        rects = dl.card_rects(local)
        if rects["open"].contains(rel):
            self._open_hit(current_of(it))
            return
        if rects["copy_dir"].contains(rel):
            self._copy_dir_of(it)
            return
        # 点在图区（非按钮）→ 挂起延迟，等一等看是不是双击再预览
        self._click_path = current_of(it).path
        self._click_timer.start()

    def _copy_dir_of(self, it: dict) -> None:
        """卡片「复制目录」按钮：分组卡拷整组目录，普通卡拷该文件所在目录。"""
        from PySide6.QtWidgets import QApplication
        if it["type"] == "group":
            d = it["group"].get("dir") or ""
        else:
            d = str(Path(current_of(it).path).parent)
        if not d:
            return
        QApplication.clipboard().setText(d)
        self.ctx.log(f"已复制目录：{d}")

    def _fire_preview(self) -> None:
        """单击（延迟过后）→ QuickLook 预览。用户要求「单击 QuickLook 预览」。"""
        if self._click_path:
            quicklook_open(self._click_path, self.ctx.log)
            self._click_path = ""

    def _on_view_dbl(self, index) -> None:
        """双击 = **直接打开**（用户第四轮明确要求「双击直接打开」）。

        上一轮这里错做成「双击 = QuickLook」（旧版语义是打开，用户第一轮就
        说过「双击改 QuickLook 预览」是指**单击**那个位置，不是双击）。
        现在：单击 → QuickLook 预览；双击 → 用默认程序打开。
        """
        self._click_timer.stop()
        self._click_path = ""
        it = index.data(HitModel.ROLE_ITEM) if index.isValid() else None
        if not it:
            return
        if self._hit_card_button(index):
            return
        self._open_hit(current_of(it))

    def _hit_card_button(self, index) -> bool:
        """这一次点击是否落在卡内按钮上（打开 / 复制目录）。"""
        try:
            rect = self.view.visualRect(index)
        except RuntimeError:
            return False
        pos = self.view.viewport().mapFromGlobal(self.cursor().pos())
        rel = pos - rect.topLeft()
        local = QRect(0, 0, rect.width(), rect.height())
        dl = self.view.itemDelegate()
        for br in dl.card_rects(local).values():
            if br.contains(rel):
                return True
        return False

    def _open_hit(self, h: Hit) -> None:
        try:
            open_path(h.path)
        except Exception as e:
            self.ctx.log(f"打开失败：{e}")

    def _reveal_hit(self, h: Hit) -> None:
        try:
            reveal_path(h.path)
        except Exception as e:
            self.ctx.log(f"定位失败：{e}")

    # ---- 搜索入口 ----
    def do_text(self):
        q = self.q_edit.text().strip()
        if not q:
            self.ctx.log("请输入要搜索的内容")
            return
        self._run(text=q, label=q)

    def do_image(self):
        p, _ = QFileDialog.getOpenFileName(
            self, "选择查询图片", "",
            "图片 (*.jpg *.jpeg *.png *.webp *.bmp *.gif *.tif *.tiff)",
        )
        if p:
            self._run(image_path=p, label=f"[图] {Path(p).name}")

    def _on_drop(self, paths: list[str]):
        for raw in paths:
            p = Path(raw)
            if p.is_dir():
                from ..pages.folder import list_files
                media, _ = list_files(p)
                imgs = [m for m in media
                        if m.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp",
                                                ".bmp", ".gif", ".tif", ".tiff"}]
                if not imgs:
                    self.ctx.log(f"{p.name} 里没有图片")
                    return
                self._run(image_path=str(imgs[0]),
                          label=f"[图] {imgs[0].name}")
                return
            if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".bmp",
                                    ".gif", ".tif", ".tiff"}:
                self._run(image_path=str(p), label=f"[图] {p.name}")
                return
        self.ctx.log("拖入的既不是图片也不是含图片的文件夹")

    # ---- 执行 ----
    def _run(self, text: str | None = None, image_path: str | None = None,
             label: str = ""):
        if self._busy:
            self.ctx.log("已有搜索在进行中")
            return
        ctx = self.ctx
        self._busy = True
        self.btn_text.setEnabled(False)
        self.btn_img.setEnabled(False)
        ctx.busy.set(True)
        ctx.status(f"搜索中：{label}")
        ctx.log(f"开始搜索：{label}")
        self._engine.clear()
        t0 = time.perf_counter()

        def task():
            try:
                res = A.api_search(ctx.api_url(), text=text,
                                   image_path=image_path, kind=self.kind,
                                   limit=self.limit, min_score=self.min_score,
                                   **self.scope.selected())
            except Exception as e:
                ctx.log(f"搜索失败：{e}")
                ctx.ui.post(self._fail)
                return
            dt = (time.perf_counter() - t0) * 1000
            ctx.ui.post(lambda: self._arrived(res, dt, label))

        threading.Thread(target=task, daemon=True).start()

    def _fail(self):
        self._busy = False
        self.btn_text.setEnabled(True)
        self.btn_img.setEnabled(True)
        self.ctx.busy.set(False)
        self.ctx.status("搜索失败")

    def _arrived(self, res: dict, dt: float, label: str):
        ctx = self.ctx
        self._busy = False
        self.btn_text.setEnabled(True)
        self.btn_img.setEnabled(True)
        ctx.busy.set(False)

        raw = res.get("hits") or []
        hits = []
        for d in raw:
            fr = (d.get("frames") or [{}])[0]
            hits.append(Hit(
                fid=str(fr.get("frame_id") or ""),
                path=str(d.get("path") or ""),
                name=str(d.get("name") or ""),
                kind=str(d.get("kind") or "image"),
                score=float(d.get("score") or 0.0),
                folder=str(d.get("dir") or ""),
                source=str(d.get("source") or ""),
            ))
        self.hits = hits
        # 页内「接口信息」：旧版 `_search_done` 往 q_status 写的那一串
        # （label · 命中 N 条 · 后端 X ms · 扫描 Y 帧 · 范围 Z），搬到页面里。
        elapsed = res.get("elapsed_ms")
        scanned = res.get("scanned", 0)
        rq = res.get("query") or {}
        scope_txt = " · ".join(
            [f"{k} {res[k]}" for k in ("collection", "source", "exclude")
             if res.get(k)]) or "全库"
        parts = [f"{label} · 命中 {len(hits)} 条"]
        if elapsed is not None:
            parts.append(f"后端 {elapsed} ms")
        else:
            parts.append(f"接口 {dt:.0f} ms")
        parts.append(f"扫描 {scanned} 帧")
        parts.append(f"范围 {scope_txt}")
        if rq.get("width"):
            parts.append(f"查询图 {rq.get('width')}×{rq.get('height')}")
        self.api_hint.setText(" · ".join(parts))
        ctx.log(f"搜索「{label}」：{len(hits)} 条命中 · "
                f"扫描 {scanned} · {elapsed if elapsed is not None else int(dt)} ms")
        # ⚠️ 新一批结果必须把上次的二次筛选清掉：否则上次的关键词/类型会静默
        #    把新结果再筛一遍，用户看到「明明有命中却显示 0 条」。
        self._rf_reset_widgets()
        self._refill_rf_sources()
        self._refill_rf_excludes()
        self.apply_filter()

    # ---- 二次筛选 ----
    def _passes(self, h: Hit, kind_filter: bool = True) -> bool:
        if kind_filter and self.rf_kind and h.kind != self.rf_kind:
            return False
        # 目录（来源）筛选：只留选中的来源
        src = self.rf_source.currentText()
        if src != ScopeBar.ALL_SRC and (h.source or "") != src:
            return False
        # 去除集：命中的路径落在去除集任何一条路径之下就剔掉
        exc = self.rf_exclude.currentText()
        if exc != ScopeBar.NO_EXC:
            paths = (self.scope.excludes.get(exc) or []) if self.scope else []
            if any(under_dir(h.path, p) for p in paths):
                return False
        if int(round(h.score * 100)) < self.rf_score:
            return False
        if self.rf_kw:
            blob = f"{h.name} {h.folder} {h.path}".lower()
            if self.rf_kw not in blob:
                return False
        return True

    def _refill_rf_sources(self) -> None:
        """把本次结果里出现过的来源名填进「目录」下拉（旧版 7308 行同口径）。"""
        names = sorted({(h.source or "") for h in self.hits if h.source})
        cb = self.rf_source
        cb.blockSignals(True)
        cb.clear()
        cb.addItem(ScopeBar.ALL_SRC)
        for n in names:
            cb.addItem(n)
        cb.setCurrentIndex(0)
        cb.blockSignals(False)

    def _refill_rf_excludes(self) -> None:
        """去除集下拉的候选取自 ScopeBar 拉回来的列表。"""
        names = self.scope.exclude_names() if self.scope else []
        cb = self.rf_exclude
        cb.blockSignals(True)
        cb.clear()
        cb.addItem(ScopeBar.NO_EXC)
        for n in names:
            cb.addItem(n)
        cb.setCurrentIndex(0)
        cb.blockSignals(False)

    def apply_filter(self):
        allh = self.hits
        # 兜底同步：万一有人绕过 _schedule_filter 直接调（测试 / 重置路径）
        self.rf_kw = self.kw_edit.text().strip().lower()
        if not allh:
            self.model.set_items([])
            self.empty.show()
            self.view.hide()
            self.view.reset_scroll()# 无结果同样清掉旧高亮/视口
            self.rf_hint.setText("还没有结果")
            self.api_hint.setText("")
            return
        # 类型分段计数（口径 = 除类型外条件都套上）
        no_kind = [h for h in allh if self._passes(h, kind_filter=False)]
        n_img = sum(1 for h in no_kind if h.kind == "image")
        n_vid = sum(1 for h in no_kind if h.kind == "video")
        shown = [h for h in allh if self._passes(h)]

        if self.grouped:
            buckets: dict[str, dict] = {}
            for h in shown:
                key = norm_path(h.folder or str(Path(h.path).parent))
                b = buckets.get(key)
                if b is None:
                    b = {"dir": h.folder or key, "hits": [], "best": 0.0,
                         "sel": 0}
                    buckets[key] = b
                b["hits"].append(h)
                b["best"] = max(b["best"], h.score)
            for b in buckets.values():
                b["hits"].sort(key=lambda x: -x.score)
            ordered = sorted(buckets.values(), key=lambda b: -b["best"])
            items = [{"type": "group", "group": b} for b in ordered]
            self.rf_hint.setText(
                f"同路径合并：{len(items)} 组（覆盖 {len(shown)} 条"
                f" / 本次共 {len(allh)} 条）· 图片 {n_img} / 视频 {n_vid}")
        else:
            shown.sort(key=lambda h: -h.score)
            items = [{"type": "hit", "hit": h} for h in shown]
            self.rf_hint.setText(
                f"显示 {len(shown)} / {len(allh)} 条 · "
                f"图片 {n_img} / 视频 {n_vid} · 只筛本次已返回的结果，不重新查库")

        self.model.set_items(items)
        self.empty.hide()
        self.view.show()
        # 数据换了必须把视口拉回顶部：`set_items()` 走
        # beginResetModel/endResetModel，**不会**重置滚动条位置，
        # 不显式归零的话刷新后还停在旧位置，用户看不到新结果（"没回归"）。
        self.view.reset_scroll()
        self._request_thumbs(items)
        self.ctx.status(f"{len(items)} 张卡片")

    def _request_thumbs(self, items: list[dict]) -> None:
        keys = []
        for it in items[:200]:
            if it["type"] == "hit":
                keys.append(hit_thumb(it["hit"]))
            else:
                for h in it["group"]["hits"][:6]:
                    keys.append(hit_thumb(h))
        if keys:
            self._engine.request(keys, THUMB_SIDE)

    # ---- 右键菜单 ----
    def _on_menu(self, pos):
        idx = self.view.indexAt(pos)
        it = idx.data(HitModel.ROLE_ITEM) if idx.isValid() else None
        if not it:
            return
        cur = current_of(it)
        m = make_menu(self)
        add_head(m, f"📄 {cur.name or Path(cur.path).name}")
        add_sep(m)
        a_ql = m.addAction("QuickLook 预览")
        a_ql.setEnabled(quicklook_available())
        a_open = m.addAction("打开")
        a_rev = m.addAction("在资源管理器中显示")
        add_sep(m)
        a_cp = m.addAction("复制文件路径")
        # 复制目录：任何卡都能用（旧版只在分组卡给，用户报「缺少复制目录」）
        a_cd = m.addAction("复制所在目录")
        a_ca = None
        if it["type"] == "group":
            a_ca = m.addAction(f"复制全部 {len(it['group']['hits'])} 条路径")
        act = m.exec(self.view.viewport().mapToGlobal(pos))
        if act is None:
            return
        from PySide6.QtWidgets import QApplication
        if act == a_ql:
            quicklook_open(cur.path, self.ctx.log)
        elif act == a_open:
            try:
                open_path(cur.path)
            except Exception as e:
                self.ctx.log(f"打开失败：{e}")
        elif act == a_rev:
            try:
                reveal_path(cur.path)
            except Exception as e:
                self.ctx.log(f"定位失败：{e}")
        elif act == a_cp:
            QApplication.clipboard().setText(cur.path)
            self.ctx.log("已复制文件路径")
        elif act == a_cd:
            d = it["group"]["dir"] if it["type"] == "group" else str(Path(cur.path).parent)
            QApplication.clipboard().setText(d)
            self.ctx.log(f"已复制目录：{d}")
        elif a_ca is not None and act == a_ca:
            paths = "\n".join(h.path for h in it["group"]["hits"])
            QApplication.clipboard().setText(paths)
            self.ctx.log(f"已复制 {len(it['group']['hits'])} 条路径")

    # ---- 崩溃复位（CrashLog.add_resetter）----
    # ---- 首次显示时懒加载查询范围列表 ----
    def showEvent(self, ev):
        super().showEvent(ev)
        try:
            self.scope.load()
            if not getattr(self, "_scope_wired", False):
                # 列表回来后刷新两个二次筛选下拉的候选（只接一次）
                self.scope.changed.connect(self._refill_rf_sources)
                self.scope.changed.connect(self._refill_rf_excludes)
                self._scope_wired = True
        except Exception:
            pass

    def reset_busy(self):
        """后台线程炸了之后把忙状态解开，别让按钮永久灰着。"""
        try:
            self._busy = False
            self.btn_text.setEnabled(True)
            self.btn_img.setEnabled(True)
            self.ctx.busy.set(False)
        except Exception:
            pass
