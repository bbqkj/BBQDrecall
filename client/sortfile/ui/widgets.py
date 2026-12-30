# -*- coding: utf-8 -*-
"""可复用控件库。

每个控件只做一件事，样式全部走 theme.qss 的 objectName。
页面里禁止写死颜色 —— 要改主题只改 theme.py。
"""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDoubleSpinBox,
                               QFrame, QHBoxLayout, QLabel, QListView, QPushButton,
                               QScrollArea, QSizePolicy, QSpinBox, QVBoxLayout,
                               QWidget)

from .theme import C, FS_H2, SP_L, SP_M, SP_S


# ============================================================
# 下拉框稳定性
# ============================================================
def stable_combo_view() -> QListView:
    """给 QComboBox 装一个**行高固定**的下拉视图。

    ⚠️ 配合 `main.py` 里的 `setEffectEnabled(UI_AnimateCombo, False)` 一起用，
    单靠本函数**治不好**闪烁（下面第二段说明当时为什么测错了）。

    一、行高必须固定：
      · `setUniformItemSizes(True)` —— 行高不随内容变。
      · 不用 `setSizeAdjustPolicy(AdjustToContents)` —— 它是高度抖动的来源。
      · 高度交给 QSS 的 `QComboBox QAbstractItemView { min/max-height }` 约束。

    二、⚠️ 真正让面板闪的是 `QRollEffect`（Qt 6 的卷帘展开动画），
    它是个**独立顶层窗口**，高度从 0 逐帧涨到满高并**裁剪 popup 内容**。
    本函数解决不了它，只能由 `main.py` 关掉。

    踩过的坑（勿重犯）：我曾用 `cb.view().viewport()` 逐帧抓图对比，
    得出「像素差 0.000，闪烁已修复」的结论 —— **测错了对象**。
    viewport 是内容层，卷帘裁的是popup 窗口，所以内容层当然稳定，
    用户看到的空框它一点都测不到。验证闪烁必须看
    `QRollEffect` 的高度序列，或直接抓 popup 窗口/屏幕合成结果。
    """
    v = QListView()
    v.setUniformItemSizes(True)
    v.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
    v.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    return v


# ============================================================
# 基础容器
# ============================================================
class Card(QFrame):
    """卡片分区：圆角 + 细描边 + 固定内边距。"""

    def __init__(self, title: str = "", hint: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("Card")
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(SP_L, SP_M, SP_L, SP_L)
        self._lay.setSpacing(SP_M)

        self._head: QHBoxLayout | None = None
        if title:
            head = QHBoxLayout()
            head.setSpacing(SP_S)
            t = QLabel(title)
            t.setObjectName("CardTitle")
            head.addWidget(t)
            head.addStretch(1)
            self._head = head
            self._lay.addLayout(head)
            if hint:
                h = QLabel(hint)
                h.setObjectName("CardHint")
                h.setWordWrap(True)
                self._lay.addWidget(h)

    def body(self) -> QVBoxLayout:
        return self._lay

    def head_layout(self) -> QHBoxLayout | None:
        return self._head


class HLine(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("HLine")
        self.setFixedHeight(1)


class EmptyState(QFrame):
    """虚线框空态。"""

    def __init__(self, title: str, hint: str = "", parent=None,
                 pad_v: int = 28):
        super().__init__(parent)
        self.setObjectName("EmptyBox")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SP_L, pad_v, SP_L, pad_v)
        lay.setSpacing(6)
        t = QLabel(title)
        t.setObjectName("EmptyTitle")
        t.setAlignment(Qt.AlignCenter)
        lay.addWidget(t)
        if hint:
            h = QLabel(hint)
            h.setObjectName("EmptyHint")
            h.setAlignment(Qt.AlignCenter)
            h.setWordWrap(True)
            lay.addWidget(h)


# ============================================================
# 分段器（替代下拉框做二选一）
# ============================================================
class Segmented(QWidget):
    """胶囊分段选择器。"""

    changed = Signal(str)

    def __init__(self, items: list[str], current: str = "", parent=None):
        super().__init__(parent)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._box = QFrame()
        self._box.setObjectName("SegBox")
        bl = QHBoxLayout(self._box)
        bl.setContentsMargins(2, 2, 2, 2)
        bl.setSpacing(2)

        self._btns: dict[str, QPushButton] = {}
        self._val = current or (items[0] if items else "")
        for it in items:
            b = QPushButton(it)
            b.setObjectName("SegItem")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setChecked(it == self._val)
            b.clicked.connect(lambda _=False, k=it: self.select(k))
            bl.addWidget(b)
            self._btns[it] = b

        outer.addWidget(self._box)
        outer.addStretch(1)

    def value(self) -> str:
        return self._val

    def tip(self, text: str) -> "Segmented":
        """给整个分段器挂悬浮说明（用户要求「增加悬浮文字显示详细描述」）。"""
        self.setToolTip(text)
        for b in self._btns.values():
            b.setToolTip(text)
        return self

    def tip_item(self, key: str, text: str) -> "Segmented":
        """给单个选项挂独立的悬浮说明。"""
        b = self._btns.get(key)
        if b is not None:
            b.setToolTip(text)
        return self

    def select(self, key: str, emit: bool = True) -> None:
        if key not in self._btns:
            return
        self._val = key
        for k, b in self._btns.items():
            b.setChecked(k == key)
        if emit:
            self.changed.emit(key)

    def set_items(self, items: list[str], current: str = "") -> None:
        bl = self._box.layout()
        while bl.count():
            it = bl.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self._btns.clear()
        self._val = current or (items[0] if items else "")
        for it in items:
            b = QPushButton(it)
            b.setObjectName("SegItem")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setChecked(it == self._val)
            b.clicked.connect(lambda _=False, k=it: self.select(k))
            bl.addWidget(b)
            self._btns[it] = b


# ============================================================
# 查询范围栏（查询集 / 目录 / 去除集）
# ============================================================
class ScopeBar(QWidget):
    """查询集 / 目录 / 去除集 三个下拉 —— 与网页端同一套范围语义。

    列表来自后端 `/api/collections` `/api/sources` `/api/exclude_sets`；
    选了查询集后，目录下拉只列该集合包含的来源（网页端也是这么联动的）。
    传空 = 不限（全库），和后端「不给参数就不筛」一致。

    数据形状（后端历史上有两种，都认）：
      · 新：`["a", "b"]` 或 `{"items": [...]}`
      · 旧：`{"collections": [{"name": ..., "sources": [...]}]}`
    """

    ALL_COL = "全部（全库）"
    ALL_SRC = "全部目录"
    NO_EXC = "不排除"

    changed = Signal()

    def __init__(self, ctx, compact: bool = False, key: str = "", parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.key = key                # 配置存档用的键前缀
        self.collections: dict[str, list[str]] = {}   # 集合名 -> [来源名]
        self.sources: list[str] = []                  # 全部来源名
        self.excludes: dict[str, list[str]] = {}      # 去除集名 -> [路径]
        self._loading = False
        self._loaded_once = False

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(SP_S)

        def _lbl(t):
            lb = QLabel(t)
            lb.setObjectName("FieldLabel")
            return lb

        self.col_cb = self._mk_combo()
        self.src_cb = self._mk_combo()
        self.exc_cb = self._mk_combo()
        self.col_cb.addItem(self.ALL_COL)
        self.src_cb.addItem(self.ALL_SRC)
        self.exc_cb.addItem(self.NO_EXC)

        lay.addWidget(_lbl("查询集"))
        lay.addWidget(self.col_cb)
        lay.addWidget(_lbl("目录"))
        lay.addWidget(self.src_cb)
        lay.addWidget(_lbl("去除集"))
        lay.addWidget(self.exc_cb)

        self.refresh_btn = QPushButton("↻")
        self.refresh_btn.setObjectName("Link")
        self.refresh_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_btn.setToolTip("刷新查询集 / 目录 / 去除集列表")
        self.refresh_btn.setFixedWidth(28)
        self.refresh_btn.clicked.connect(lambda: self.load(force=True))
        lay.addWidget(self.refresh_btn)

        self.status = QLabel("范围未加载")
        self.status.setObjectName("Muted")
        lay.addWidget(self.status)
        lay.addStretch(1)

        self.col_cb.currentIndexChanged.connect(lambda _i: self._on_col_picked())
        self.src_cb.currentIndexChanged.connect(lambda _i: self._emit())
        self.exc_cb.currentIndexChanged.connect(lambda _i: self._emit())

    # ---- 控件 ----
    def _mk_combo(self) -> QComboBox:
        cb = QComboBox()
        cb.setObjectName("ScopeCombo")
        cb.setMinimumWidth(130)
        cb.setCursor(Qt.PointingHandCursor)
        cb.setView(stable_combo_view())
        return cb

    # ---- 取列表 ----
    def load(self, force: bool = False) -> None:
        """后台拉一次三个列表；失败只更新提示文字，不影响其它功能。"""
        if self._loading:
            return
        if not force and self._loaded_once:
            return
        from ..core.api import api_scope_lists

        url = self.ctx.api_url()
        self._loading = True
        self.status.setText("加载中…")

        def task():
            try:
                data = api_scope_lists(url)
            except Exception as e:                       # noqa: BLE001
                self.ctx.ui.post(lambda: self._fail(str(e)))
                return
            self.ctx.ui.post(lambda: self._apply(data))

        import threading
        threading.Thread(target=task, daemon=True).start()

    def _fail(self, msg: str) -> None:
        self._loading = False
        self.status.setText(f"列表取不到：{msg}")
        self.status.setProperty("tone", "danger")
        self._repolish(self.status)

    def _apply(self, data: dict) -> None:
        self._loading = False
        self._loaded_once = True
        self.fill(data.get("collections"), data.get("sources"),
                  data.get("excludes"))

    # ---- 归一化 + 填值 ----
    @staticmethod
    def _rows(raw) -> list:
        """把各种返回形态统一成 list[dict]。"""
        if raw is None:
            return []
        if isinstance(raw, dict):
            if "items" in raw and isinstance(raw["items"], list):
                return [x for x in raw["items"] if x is not None]
            # 旧版 / 真实后端形态：
            #   {"collections":[...]} / {"sources":[...]}
            #   /api/exclude_sets 实测返回 {"sets":[...]}
            for k in ("collections", "sources", "exclude_sets", "excludes",
                      "sets"):
                v = raw.get(k)
                if isinstance(v, list):
                    return [x for x in v if x is not None]
            return []
        if isinstance(raw, list):
            return [x for x in raw if x is not None]
        return []

    @staticmethod
    def _name_of(item) -> str:
        if isinstance(item, str):
            return item
        if isinstance(item, dict):
            return str(item.get("name") or "")
        return str(item or "")

    def fill(self, cols, srcs, exs) -> None:
        """灌入三张列表。`exs` 是 dict{名: [路径]} 或 list[dict]。"""
        # 查询集：名字 + 它包含的来源
        collections: dict[str, list[str]] = {}
        for c in self._rows(cols):
            nm = self._name_of(c)
            if not nm:
                continue
            if isinstance(c, dict):
                sub = c.get("sources") or c.get("source_names") or []
                collections[nm] = [self._name_of(s) for s in sub
                                   if self._name_of(s)]
            else:
                collections[nm] = []
        self.collections = collections

        # 目录：全部来源名
        self.sources = []
        for s in self._rows(srcs):
            nm = self._name_of(s)
            if nm:
                self.sources.append(nm)
        # 来源可能是 dict{名: 路径}（新版 api_scope_lists 直接透传）
        if isinstance(srcs, dict) and not self.sources:
            self.sources = [str(k) for k in srcs.keys()]

        # 去除集：名字 + 路径清单
        excludes: dict[str, list[str]] = {}
        # 包裹形态（{"exclude_sets": [...]} / {"sets": [...]} / {"items": [...]}）
        # 先拆出来；真实后端 /api/exclude_sets 实测返回 {"sets": [...]}
        wrapped = None
        if isinstance(exs, dict):
            for k in ("exclude_sets", "excludes", "sets", "items"):
                if isinstance(exs.get(k), list):
                    wrapped = exs[k]
                    break
        if wrapped is not None:
            for e in wrapped:
                nm = self._name_of(e)
                if not nm:
                    continue
                paths = []
                if isinstance(e, dict):
                    paths = e.get("paths") or e.get("path_list") or []
                excludes[nm] = [str(p) for p in paths]
        elif isinstance(exs, dict):
            # 直接就是 {名: [路径]} 的形态
            for nm, paths in exs.items():
                excludes[str(nm)] = ([str(p) for p in paths]
                                     if isinstance(paths, (list, tuple)) else [])
        else:
            for e in self._rows(exs):
                nm = self._name_of(e)
                if not nm:
                    continue
                paths = []
                if isinstance(e, dict):
                    paths = e.get("paths") or e.get("path_list") or []
                excludes[nm] = [str(p) for p in paths]
        self.excludes = excludes

        self._refill(self.col_cb, self.ALL_COL, sorted(self.collections))
        self._refill(self.exc_cb, self.NO_EXC, sorted(self.excludes))
        self._fill_sources()
        self.status.setText(
            f"查询集 {len(self.collections)} · 目录 {len(self.sources)} · "
            f"去除集 {len(self.excludes)}")
        self.status.setProperty("tone", "")
        self._repolish(self.status)
        self._emit()          # 通知订阅者（功能三要重填二次筛选下拉）

    @staticmethod
    def _refill(cb: QComboBox, all_item: str, names: list[str]) -> None:
        """重填下拉并保住原来的选中项（没了就回落默认）。

        ⚠️ 重填期间必须关掉重绘：`clear()` 会让 QComboBox 重建内部的 popup
        容器，`addItem()` 又逐项触发布局，若此时主线程在抽帧（启动动画的
        `processEvents()`），用户会看到下拉框「闪一下」。
        这里用 `setUpdatesEnabled(False)` 把整个过程压成一次重绘。
        """
        cur = cb.currentText()
        cb.blockSignals(True)
        cb.setUpdatesEnabled(False)
        try:
            cb.clear()
            cb.addItem(all_item)
            for n in names:
                cb.addItem(n)
            idx = cb.findText(cur)
            cb.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            cb.setUpdatesEnabled(True)
            cb.blockSignals(False)
        cb.update()

    def _fill_sources(self) -> None:
        """目录下拉只列当前查询集包含的来源（选了「全部」就列全部）。"""
        col = self.col_cb.currentText()
        names = (self.sources if col == self.ALL_COL
                 else self.collections.get(col, []))
        self._srclist = sorted(names)
        self._refill(self.src_cb, self.ALL_SRC, self._srclist)

    def _on_col_picked(self) -> None:
        self._fill_sources()
        self._emit()

    def _emit(self) -> None:
        self.changed.emit()

    @staticmethod
    def _repolish(w: QWidget) -> None:
        w.style().unpolish(w)
        w.style().polish(w)

    # ---- 读值 ----
    def selected(self) -> dict:
        """给后端用：不选就是 None（= 不筛）。"""
        col = self.col_cb.currentText()
        src = self.src_cb.currentText()
        exc = self.exc_cb.currentText()
        return {
            "collection": None if col == self.ALL_COL else (col or None),
            "source": None if src == self.ALL_SRC else (src or None),
            "exclude": None if exc == self.NO_EXC else (exc or None),
        }

    def scope_args(self) -> dict:
        """只保留非空项 —— 直接 `body.update(bar.scope_args())` 就能用。"""
        return {k: v for k, v in self.selected().items() if v}

    def scope_text(self) -> str:
        s = self.selected()
        parts = [f"查询集 {s['collection']}" if s["collection"] else None,
                 f"目录 {s['source']}" if s["source"] else None,
                 f"去除集 {s['exclude']}" if s["exclude"] else None]
        return " · ".join([p for p in parts if p]) or "全库"

    def exclude_paths(self) -> list:
        """当前去除集的路径清单（结果内二次筛选用，纯本地过滤）。"""
        exc = self.exc_cb.currentText()
        return [] if exc == self.NO_EXC else list(self.excludes.get(exc, []))

    def exclude_names(self) -> list:
        return sorted(self.excludes)

    def source_names(self) -> list:
        """当前查询集下可选的来源名（给功能三的二次筛选下拉用）。"""
        return list(getattr(self, "_srclist", []) or self.sources)

    # ---- 配置联动 ----
    def bind_prefs(self) -> None:
        """把三个下拉存进配置（键前缀 `key`）。"""
        if not self.key:
            return
        store = self.ctx.prefs
        for suffix, cb in ((".col", self.col_cb), (".src", self.src_cb),
                           (".exc", self.exc_cb)):
            k = self.key + suffix
            store.bind(k,
                       (lambda c=cb: c.currentText()),
                       (lambda v, c=cb: self._restore(c, str(v))))
        store.watch(self.changed)

    @staticmethod
    def _restore(cb: QComboBox, value: str) -> None:
        """恢复配置时若列表还没到，先塞个缺失项顶上，等 load 后 _refill 会保住。"""
        idx = cb.findText(value)
        if idx < 0 and value:
            cb.addItem(value)
            idx = cb.findText(value)
        if idx >= 0:
            cb.setCurrentIndex(idx)


# ============================================================
# 拖拽区
# ============================================================
class DropArea(QFrame):
    """文件/文件夹拖入区。拖入时发 dropped(list[str])。"""

    dropped = Signal(list)

    def __init__(self, text: str = "把文件夹拖到这里", hint: str = "",
                 accept_dirs: bool = True, accept_files: bool = False,
                 parent=None):
        super().__init__(parent)
        self.setObjectName("DropArea")
        self.setAcceptDrops(True)
        self.setMinimumHeight(88)
        self.setProperty("hot", "false")
        self.accept_dirs = accept_dirs
        self.accept_files = accept_files

        lay = QVBoxLayout(self)
        lay.setContentsMargins(SP_L, SP_M, SP_L, SP_M)
        lay.setSpacing(4)
        self._label = QLabel(text, self)
        self._label.setObjectName("DropText")
        self._label.setAlignment(Qt.AlignCenter)
        lay.addWidget(self._label)
        # 提示行常驻（即使初始为空），这样 set_hint() 随时可改
        #
        # ⚠️ 构造时必须带 `parent=self`，且必须先 `addWidget` 再 `setVisible`。
        # 无 parent 且尚未交给布局的 QLabel 此刻是**顶层窗口**，对它
        # `setVisible(True)` 会真的创建一个带 WS_CAPTION 的原生窗口，
        # Windows 上就表现为「加载动画左上方一闪一闪的小标题栏窗口」。
        self._hint = QLabel(hint, self)
        self._hint.setObjectName("Muted")
        self._hint.setAlignment(Qt.AlignCenter)
        self._hint.setWordWrap(True)
        lay.addWidget(self._hint)
        self._hint.setVisible(bool(hint))

    def set_text(self, t: str) -> None:
        self._label.setText(t)

    def set_hint(self, t: str) -> None:
        self._hint.setText(t)
        self._hint.setVisible(bool(t))

    def _set_hot(self, on: bool) -> None:
        self.setProperty("hot", "true" if on else "false")
        # 属性选择器要手动触发重绘
        self.style().unpolish(self)
        self.style().polish(self)

    def dragEnterEvent(self, ev):
        if ev.mimeData().hasUrls():
            ev.acceptProposedAction()
            self._set_hot(True)

    def dragLeaveEvent(self, ev):
        self._set_hot(False)

    def dropEvent(self, ev):
        self._set_hot(False)
        paths = []
        for u in ev.mimeData().urls():
            p = u.toLocalFile()
            if not p:
                continue
            from pathlib import Path
            pp = Path(p)
            if pp.exists() and (pp.is_dir() if self.accept_dirs else pp.is_file()):
                paths.append(p)
            elif self.accept_files and pp.is_file():
                paths.append(p)
        if paths:
            ev.acceptProposedAction()
            self.dropped.emit(paths)


# ============================================================
# 设置行
# ============================================================
class Field(QWidget):
    """一行设置项：左侧标签，右侧控件。"""

    def __init__(self, label: str, widget: QWidget | None = None,
                 label_w: int = 96, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(SP_M)
        lb = QLabel(label)
        lb.setObjectName("FieldLabel")
        lb.setFixedWidth(label_w)
        lay.addWidget(lb)
        if widget is not None:
            lay.addWidget(widget, 1)
        else:
            lay.addStretch(1)


def checkbox_row(items: list[tuple[str, str]], parent=None) -> tuple[QWidget, dict]:
    """一行多个勾选框。items = [(键, 文案)]，返回 (容器, {键: QCheckBox})。"""
    w = QWidget(parent)
    lay = QHBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(SP_M)
    boxes = {}
    for key, text in items:
        cb = QCheckBox(text)
        cb.setCursor(Qt.PointingHandCursor)
        lay.addWidget(cb)
        boxes[key] = cb
    lay.addStretch(1)
    return w, boxes


# ============================================================
# 数字框（第十二轮）
# ============================================================
# 宽度按「3~4 位数 + 步进箭头」算：QSpinBox 右侧有 up/down 两个按钮
# （theme.py 里各 14px），文字区本身不用太宽。各页之前一律
# `setFixedWidth(92)`，给 3 位数留了太多空白，一行四个框松散得难看。
SPIN_W = 68          # 3 位数（999）+ 箭头
SPIN_W4 = 78         # 4 位数（2024 / 上万）
# 上限取 QSpinBox 自己的天花板（2^31-1），不要给业务设限：
# 用户抱怨「有很多数字框不要设限制」—— 上限该由**后端**的合理上限
# 决定，客户端只负责不挡路。真填错了后端会报错，比静默截断诚实。
SPIN_MAX = 2_147_483_647


def make_spin(value: int, lo: int = 0, hi: int = SPIN_MAX,
              width: int = SPIN_W) -> "QSpinBox":
    """一个不限死上限、按 3~4 位数宽的数字框。

    统一收口「放开上限」+「收窄宽度」两件事，避免各页各写一套
    `setRange(1, 999)` / `setFixedWidth(92)` 又漏改一处。
    """
    b = QSpinBox()
    b.setRange(int(lo), int(hi))
    b.setValue(int(value))
    b.setFixedWidth(width)
    b.setAlignment(Qt.AlignCenter)
    b.setCursor(Qt.PointingHandCursor)
    return b


def make_dspin(value: float, lo: float, hi: float, decimals: int = 2,
               width: int = SPIN_W) -> "QDoubleSpinBox":
    """浮点数字框。**调用方必须自己判断 lo/hi 是不是语义约束** ——
    例如相似度 0.50~1.00 是业务定义，不能为了「不设限」放开到 0~100。"""
    b = QDoubleSpinBox()
    b.setRange(float(lo), float(hi))
    b.setSingleStep(0.01 if decimals <= 2 else 1.0)
    b.setDecimals(int(decimals))
    b.setValue(float(value))
    b.setFixedWidth(width)
    b.setAlignment(Qt.AlignCenter)
    b.setCursor(Qt.PointingHandCursor)
    return b


# ============================================================
# 左侧导航
# ============================================================
class NavItem(QPushButton):
    def __init__(self, text: str, parent=None):
        super().__init__("  " + text, parent)
        self.setObjectName("NavItem")
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(34)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)


class SideNav(QWidget):
    """左侧导航栏。groups = [(组名, [项名])]，组名为空串则不加组标题。"""

    picked = Signal(int)

    def __init__(self, groups: list[tuple[str, list[str]]], brand: str = "sortFile",
                 sub: str = "资源整理工作台", parent=None):
        super().__init__(parent)
        self.setObjectName("Rail")
        # 190：第二十二轮改名后最长一项是「相似资源·全库互查」（9 字），
        # 选中态是粗体、比平时更宽 —— 168 会把它切掉半个字。
        self.setFixedWidth(190)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        b = QLabel(brand)
        b.setObjectName("Brand")
        lay.addWidget(b)
        s = QLabel(sub)
        s.setObjectName("BrandSub")
        lay.addWidget(s)

        self._items: list[NavItem] = []
        idx = 0
        for gname, names in groups:
            if gname:
                gl = QLabel(gname)
                gl.setObjectName("NavGroup")
                lay.addWidget(gl)
            for nm in names:
                it = NavItem(nm)
                it.clicked.connect(lambda _=False, i=idx: self.pick(i))
                lay.addWidget(it)
                self._items.append(it)
                idx += 1

        lay.addStretch(1)
        self._cur = -1
        if self._items:
            self.pick(0, emit=False)

    def pick(self, i: int, emit: bool = True) -> None:
        if i < 0 or i >= len(self._items):
            return
        self._cur = i
        for k, it in enumerate(self._items):
            it.setChecked(k == i)
        if emit:
            self.picked.emit(i)

    def current(self) -> int:
        return self._cur


# ============================================================
# 页面骨架
# ============================================================
class ScrollPage(QWidget):
    """带滚动的内容页：固定标题条 + 可滚动卡片区。

    用法：page = ScrollPage("标题", "副标题"); page.add(Card(...))
    """

    def __init__(self, title: str, subtitle: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("Page")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        bar = QWidget()
        bar.setObjectName("Page")
        bl = QVBoxLayout(bar)
        bl.setContentsMargins(SP_L + 4, SP_L, SP_L + 4, SP_M)
        bl.setSpacing(2)
        # 标题行做成横向布局，方便页面在最上面标题**旁边**挂一个 ? 图标
        # （用户第六轮：「？图标应该放在最上面标题旁边」）。
        self._title_row = QHBoxLayout()
        self._title_row.setContentsMargins(0, 0, 0, 0)
        self._title_row.setSpacing(6)
        t = QLabel(title)
        t.setObjectName("PageTitle")
        # 存成属性：功能二要在「找相似资源」↔「相似资源比对」之间切标题，
        # 而标题 QLabel 原本只是局部变量，外部拿不到（见 set_title）。
        self._title_label = t
        self._title_row.addWidget(t)
        self._title_row.addStretch(1)
        bl.addLayout(self._title_row)
        if subtitle:
            s = QLabel(subtitle)
            s.setObjectName("PageSub")
            s.setWordWrap(True)
            bl.addWidget(s)
            self._sub_label = s
        outer.addWidget(bar)
        self._bar = bar

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget()
        inner.setObjectName("Page")
        self._body = QVBoxLayout(inner)
        self._body.setContentsMargins(SP_L + 4, 0, SP_L + 4, SP_L + 4)
        self._body.setSpacing(SP_M)
        self._body.addStretch(1)
        self._scroll.setWidget(inner)

        outer.addWidget(self._scroll, 1)

    def add(self, w: QWidget) -> QWidget:
        self._body.insertWidget(self._body.count() - 1, w)
        return w

    def set_title(self, title: str, subtitle: str = "") -> None:
        """运行时改页面大标题（功能二在两种模式间切换时用）。

        只改标签文字，**不碰侧栏导航名** —— 导航项是全局定位用的
        （NAV_TITLES / match_page_index 都按名字找页），跟着改会牵连跳转。
        """
        self._title_label.setText(title)
        if subtitle:
            s = getattr(self, "_sub_label", None)
            if s is None:
                s = QLabel(subtitle)
                s.setObjectName("PageSub")
                s.setWordWrap(True)
                # 插到标题行之后：第一项是 self._title_row
                self._layout().itemAt(1).layout().addWidget(s)
                self._sub_label = s
            else:
                s.setText(subtitle)

    def title_layout(self) -> QHBoxLayout:
        """最上面标题行（横向）。页面可在这里 addWidget 一个 ? 帮助图标，
        让它紧挨标题右侧显示（而非塞进卡片标题里）。"""
        return self._title_row

    def body(self) -> QVBoxLayout:
        return self._body

    # ---------------- 卡片全屏（结果区放大） ----------------
    def set_fullscreen(self, w: QWidget, on: bool,
                       grow: QWidget | None = None) -> None:
        """把 `w` 这张卡片放大到**占满整个标签页**（页面其它元素全部收起）。

        用户需求（第十八轮）：「结果列表框右上角加个全屏的图标 放大占满标签页
        不显示其它元素」。

        实现要点：
        · 卡片本来就活在可滚动区里，**不需要 reparent** —— 只要
          ① 收起页面标题条（`_bar`），② 收起同一滚动区里的**其它卡片**，
          ③ 把 `_body` 末尾那个 `addStretch(1)` 收掉、给本卡片 stretch 1，
          卡片自然撑满整个视口（`_scroll` 是 `setWidgetResizable(True)`）。
        · `grow` 是卡片内部要跟着长高的控件（结果表格）。三个结果视图竖向
          本来就是 `Expanding`，卡片被拉高时它们会自动吃掉多余空间；这里
          显式记一笔 **stretch**，既保证把剩余空间判给表格（而不是留给别的
          兄弟控件），也让退出时能原样还原。
        · 隐藏/恢复走**快照**：进全屏时记下每个 widget 原本的可见性与
          每一项的 stretch，退出时原样放回 —— **不能无脑 `show()`**，
          因为有的卡片本来就可能是隐藏的（例如结果卡在空态时的兄弟元素）。
          ⚠️ 记的是 `isHidden()`（「自身被 hide 过」）而**不是** `isVisible()`：
          后者在父窗口还没显示时对谁都返回 False，按它恢复会把整页藏死
          （离屏测试里一眼可见）。

        ⚠️ 只允许一张卡在全屏：已有别的卡在全屏时，本次进入直接忽略。
        """
        if on and getattr(self, "_fs_w", None) is not None and self._fs_w is not w:
            return
        if bool(getattr(self, "_fs_w", None) is w) == bool(on):
            return                      # 状态没变，别重复折腾（会丢快照）

        body = self._body
        n = body.count()
        if on:
            saved = []
            for i in range(n):
                ww = body.itemAt(i).widget()
                saved.append([ww,
                              ww.isHidden() if ww is not None else None,
                              body.stretch(i)])
            for i in range(n):
                ww = body.itemAt(i).widget()
                if ww is None:
                    continue
                if ww is w:
                    body.setStretch(i, 1)
                else:
                    ww.setVisible(False)
            body.setStretch(n - 1, 0)   # 末尾的 addStretch 让位给卡片

            gl = w.layout() if w is not None else None
            gi = gl.indexOf(grow) if (gl is not None and grow is not None) else -1
            self._fs_grow = (gl, gi, gl.stretch(gi) if gi >= 0 else 0)
            if gi >= 0:
                gl.setStretch(gi, 1)    # 卡片内部：剩余空间给结果表格

            self._fs_saved = saved
            self._fs_bar_hidden = self._bar.isHidden()
            self._fs_margins = body.contentsMargins()
            m = self._fs_margins
            # 标题条收起来了，得自己补一点上边距，否则卡片会顶到页面上沿
            body.setContentsMargins(m.left(), SP_M, m.right(), m.bottom())
            self._bar.setVisible(False)
            self._fs_w = w
        else:
            for i, (ww, hidden, st) in enumerate(getattr(self, "_fs_saved", [])):
                if ww is not None:
                    ww.setVisible(not hidden)
                body.setStretch(i, st)
            gl, gi, st = getattr(self, "_fs_grow", (None, -1, 0))
            if gl is not None and gi >= 0:
                gl.setStretch(gi, st)
            om = getattr(self, "_fs_margins", None)
            if om is not None:
                body.setContentsMargins(om)
            self._bar.setVisible(not getattr(self, "_fs_bar_hidden", False))
            self._fs_w = None
            self._fs_saved = []
            self._fs_grow = (None, -1, 0)

        # 隐藏/显示会改变 inner 的 minimumSize，让布局真正重算一次
        inner = self._scroll.widget()
        if inner is not None:
            inner.updateGeometry()
        if w is not None:
            w.updateGeometry()

    def fullscreen_widget(self) -> QWidget | None:
        """当前处于全屏的卡片（没有则 `None`）。"""
        return getattr(self, "_fs_w", None)


def attach_card_fullscreen(page: ScrollPage, card: Card,
                           grow: QWidget | None = None) -> QPushButton:
    """给卡片的标题栏右侧挂一个「全屏」图标：点一下 → 卡片占满整个标签页。

    用户需求（第十八轮）：「结果列表框右上角加个全屏的图标 放大占满标签页
    不显示其它元素」。

    · 图标是自绘的四角（`ui/icons.py`），进入 / 还原两态形状不同，
      一眼能看出当前状态；
    · 再点一次还原，`F11` 也能切换（和多数软件的全屏习惯一致）；
    · ⚠️ **刻意不接 `Esc`**：在「找相似资源」里 `Esc` 已经是「退出预览导航」，
      两个语义抢一个键，用户会分不清当下 Esc 关掉的到底是哪一个。
    """
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QKeySequence, QShortcut

    from .icons import fullscreen_icon

    btn = QPushButton()
    btn.setObjectName("CardIconBtn")
    btn.setCheckable(True)
    btn.setCursor(Qt.PointingHandCursor)
    btn.setFocusPolicy(Qt.NoFocus)          # 别抢结果表格的键盘焦点
    btn.setFixedSize(26, 26)
    btn.setIconSize(QSize(18, 18))
    head = card.head_layout()
    if head is not None:
        head.addWidget(btn)

    def sync(on: bool) -> None:
        btn.setIcon(fullscreen_icon(on))
        btn.setToolTip("还原（再点一次，或按 F11）" if on
                       else "全屏：把这一块放大到占满整个标签页（F11）")
        page.set_fullscreen(card, on, grow)

    btn.toggled.connect(sync)
    sync(False)                             # 初始化图标与 tooltip（不进全屏）

    sc = QShortcut(QKeySequence(Qt.Key_F11), page)
    sc.setContext(Qt.WindowShortcut)
    sc.activated.connect(btn.toggle)
    btn._fs_shortcut = sc                   # 明确持一份引用，别被回收
    card._fs_btn = btn
    return btn


# ============================================================
# 状态栏
# ============================================================
class StatusBar(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("StatusBar")
        self.setFixedHeight(26)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(SP_L, 0, SP_L, 0)
        lay.setSpacing(SP_M)
        self.text = QLabel("就绪")
        self.text.setObjectName("StatusText")
        lay.addWidget(self.text)
        lay.addStretch(1)
        self.metrics = QLabel("")
        self.metrics.setObjectName("StatusAccent")
        lay.addWidget(self.metrics)

    def set_text(self, t: str) -> None:
        self.text.setText(t)

    def set_metrics(self, t: str) -> None:
        self.metrics.setText(t)


# ============================================================
# 磁盘空间面板（旧版 DiskPanel / _DiskRow）
# ============================================================
class DiskRow(QWidget):
    """单个磁盘的一行：盘符 + 卷标 · 占用条 · 档位 / 数字。"""

    def __init__(self, root_path: str, bar_h: int = 9, parent=None):
        super().__init__(parent)
        self.root_path = root_path
        self.total = 0
        self.used = 0
        self.free = 0
        self.pct = 0.0

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(SP_S)

        # 左：盘符徽标
        self.badge = QLabel(root_path.rstrip("\\"))
        self.badge.setObjectName("DiskBadge")
        self.badge.setAlignment(Qt.AlignCenter)
        self.badge.setFixedWidth(44)
        self.badge.setFixedHeight(22)
        self.badge.setWordWrap(False)
        lay.addWidget(self.badge)

        # 卷标 + 类型
        name = QVBoxLayout()
        name.setContentsMargins(0, 0, 0, 0)
        name.setSpacing(0)
        self.lbl_label = QLabel("")
        self.lbl_label.setObjectName("DiskName")
        name.addWidget(self.lbl_label)
        self.lbl_kind = QLabel("")
        self.lbl_kind.setObjectName("DiskKind")
        name.addWidget(self.lbl_kind)
        lay.addLayout(name)

        # 中：占用条（外层灰底 + 内层彩色按比例）
        self.barbox = QFrame()
        self.barbox.setObjectName("DiskBar")
        self.barbox.setFixedHeight(bar_h)
        self.barbox.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.bar_fill = QFrame(self.barbox)
        self.bar_fill.setObjectName("DiskBarFill")
        self.bar_fill.setFixedHeight(bar_h)
        self.bar_fill.setGeometry(0, 0, 0, bar_h)
        lay.addWidget(self.barbox, 1)

        # 右：档位 + 数字
        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        self.lbl_level = QLabel("")
        self.lbl_level.setObjectName("DiskLevel")
        self.lbl_level.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        right.addWidget(self.lbl_level)
        self.lbl_num = QLabel("")
        self.lbl_num.setObjectName("DiskNum")
        self.lbl_num.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        right.addWidget(self.lbl_num)
        lay.addLayout(right)

        self._bar_h = bar_h

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._paint_bar()

    def _paint_bar(self) -> None:
        """按占用率画内层条。宽度跟着容器走，窗口一变就跟着变。"""
        w = self.barbox.width()
        h = self._bar_h
        self.bar_fill.setGeometry(0, 0, int(w * max(0.0, min(1.0, self.pct / 100.0))), h)

    def update_vol(self, label: str, kind: str, color: str) -> None:
        """重读这一个盘的容量并刷新这一行的显示。"""
        from ..core.util import disk_level, human_size
        self.lbl_label.setText(label or "（未命名卷）")
        self.lbl_kind.setText(kind or "")
        try:
            import shutil
            u = shutil.disk_usage(self.root_path)
            self.total, self.used, self.free = u.total, u.used, u.free
            self.pct = (u.used / u.total * 100) if u.total else 0.0
        except Exception:                                  # noqa: BLE001
            self.total = self.used = 0
            self.pct = 0.0
            self.lbl_level.setText("不可用")
            self.lbl_level.setStyleSheet(f"color: {C['fg3']};")
            self.lbl_num.setText("读不到容量")
            self.badge.setStyleSheet(f"color: {C['fg3']};")
            self._paint_bar()
            return
        level, tone = disk_level(self.pct)
        c = C.get(tone, C["ok"])
        self.lbl_level.setText(f"{level} {self.pct:.0f}%")
        self.lbl_level.setStyleSheet(f"color: {c};")
        self.lbl_num.setText(f"剩 {human_size(self.free)} / {human_size(self.total)}")
        self.bar_fill.setStyleSheet(
            f"QFrame#DiskBarFill {{ background: {c}; border: none; "
            f"border-radius: {self._bar_h // 2}px; }}")
        # 徽标跟着档位染色，一眼扫过去就知道哪个盘告急
        self.badge.setStyleSheet(f"color: {c};")
        self._paint_bar()


class DiskPanel(QWidget):
    """每个盘一行（占用条 + 数字），定时自动刷新。

    不自带标题 —— 外层 Card 已经有「磁盘空间」了。这里只放
    汇总 / 时间戳 / 刷新 / 自动 四个控件 + 磁盘行。
    """

    REFRESH_MS = 1000          # 自动刷新间隔（每秒一次）
    BAR_H = 9                  # 占用条高度
    PREF_KEY = "disk_auto"     # 配置键：「自动」勾选框的状态

    # ------------------------------------------------------------
    # ⚠️ 「自动」这一格的默认值，是**两个地方**的默认值，别让它们打架：
    #
    #   · `AUTO_DEFAULT`  —— 控件自己构造时的初值（写死 True）
    #   · `AutoDefault`   —— 配置**第一次**灌回来时的兜底（必须与上面同值）
    #
    # 差一格就会出现「用户从没动过这个框，第二次启动它却自己变了」：
    # 开关的绑定是 `toggled → touch() → 落盘`，load 时 setChecked 触发的
    # 那次落盘会把「兜底值」写成用户配置 —— 兜底与初值不一致的话，
    # 用户第一次启动看到的 True、第二次启动就变成兜底值了。
    # 这里写成一个常量，`test_round20` 有一条断言专门盯着它俩相等。
    # ------------------------------------------------------------
    AUTO_DEFAULT = True

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("DiskPanel")
        self._rows: dict[str, DiskRow] = {}
        self._order: list[str] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        head = QHBoxLayout()
        head.setSpacing(SP_S)
        self.sum_lbl = QLabel("")
        self.sum_lbl.setObjectName("Muted")
        head.addWidget(self.sum_lbl)
        head.addStretch(1)
        self.stamp_lbl = QLabel("")
        self.stamp_lbl.setObjectName("Muted")
        head.addWidget(self.stamp_lbl)

        self.btn_refresh = QPushButton("↻ 刷新")
        self.btn_refresh.setObjectName("Link")
        self.btn_refresh.setCursor(Qt.PointingHandCursor)
        self.btn_refresh.clicked.connect(self.refresh)
        head.addWidget(self.btn_refresh)

        self.cb_auto = QCheckBox("自动")
        self.cb_auto.setChecked(self.AUTO_DEFAULT)
        self.cb_auto.setCursor(Qt.PointingHandCursor)
        self.cb_auto.toggled.connect(self._on_auto)
        head.addWidget(self.cb_auto)
        lay.addLayout(head)

        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(4)
        lay.addLayout(self.body)

        self._timer = QTimer(self)
        self._timer.setInterval(self.REFRESH_MS)
        self._timer.timeout.connect(self._tick)

        self.refresh()
        self._schedule()

    # ---- 配置 ----
    def bind_prefs(self, prefs) -> None:
        """把「自动」勾选框接进配置表（第二十一轮）。

        页面装配时调（`prefs.load()` 之前），之后 `load()` 会把它灌回来。
        `prefs` 为 None 就跳过 —— 这样不接配置的调用方（测试、探针）不用改。

        ⚠️ 为什么这个键必须持久化：用户把「自动」取消勾选，是想「别每一秒
        读一遍盘」。不记住的话，下次启动又变回勾选 —— 用户眼里这就是个
        「怎么关都关不掉」的开关。这个开关本身没有别的入口，记不住等于没有。
        """
        if prefs is None:
            return
        prefs.bind(self.PREF_KEY,
                   lambda: bool(self.cb_auto.isChecked()),
                   self.set_auto)
        prefs.watch(self.cb_auto.toggled)

    def set_auto(self, on: bool) -> None:
        """设置「自动」并立即生效（配置恢复时也会走这里，别只看控件信号）。

        ⚠️ 不能只 `setChecked` 就完事：`_on_auto` 是 `toggled` 的槽，
        而 `setChecked` 到同值时**不发信号** —— 于是「配置里存的是 False、
        控件初值也是 False」这种情况不会去 `_schedule()`，
        但初值为 True 而配置为 False 时又会正常停表。两条路的最终状态
        必须一样，所以这里显式调一次 `_on_auto`，不依赖信号。
        """
        self.cb_auto.setChecked(bool(on))
        self._on_auto(bool(on))

    # ---- 刷新节拍 ----
    def _schedule(self) -> None:
        self._timer.stop()
        if self.cb_auto.isChecked():
            self._timer.start()

    def _on_auto(self, _on: bool) -> None:
        if self.cb_auto.isChecked():
            self.refresh()
        self._schedule()

    def _tick(self) -> None:
        self.refresh()

    def stop(self) -> None:
        """关窗前停掉定时器。"""
        self._timer.stop()

    # ---- 数据 ----
    def refresh(self) -> DiskRow | None:
        """重新读一遍所有盘的容量并刷新界面。返回最满的那个盘（供空间预检）。"""
        from ..core.util import human_size, list_drives
        import time

        drives = list_drives()
        seen = set()
        for root, label, kind in drives:
            seen.add(root)
            row = self._rows.get(root)
            if row is None:
                row = DiskRow(root, self.BAR_H)
                self._rows[root] = row
                self._order.append(root)
                self.body.addWidget(row)     # 新建的盘追加在末尾
            row.update_vol(label, kind, C["ok"])

        # 拔掉的盘 / 断开的网络盘：从面板上撤掉
        for root in list(self._rows):
            if root not in seen:
                row = self._rows.pop(root, None)
                if root in self._order:
                    self._order.remove(root)
                if row is not None:
                    self.body.removeWidget(row)
                    row.deleteLater()

        # 保持顺序稳定（新建的盘在末尾，拔盘不乱序）
        for i, root in enumerate(self._order):
            row = self._rows.get(root)
            if row is not None:
                self.body.removeWidget(row)
                self.body.insertWidget(i, row)

        # 汇总 + 时间戳
        tot = used = 0
        worst = None
        for root in self._order:
            r = self._rows.get(root)
            if r is None or r.total <= 0:
                continue
            tot += r.total
            used += r.used
            if worst is None or r.pct > worst.pct:
                worst = r
        if tot > 0:
            tp = used / tot * 100
            self.sum_lbl.setText(f"共 {human_size(tot)} · 已用 {human_size(used)} "
                                 f"({tp:.0f}%) · 剩余 {human_size(tot - used)}")
        else:
            self.sum_lbl.setText("读不到磁盘信息")
        self.stamp_lbl.setText("更新于 " + time.strftime("%H:%M:%S"))
        return worst

    def worst(self) -> DiskRow | None:
        """当前最满的那个盘（没有就 None）—— 供「开始处理」前做空间预检。"""
        best = None
        for row in self._rows.values():
            if row.total <= 0:
                continue
            if best is None or row.pct > best.pct:
                best = row
        return best


# ============================================================
# 忙状态管理（旧版 _set_busy / _busy_widgets）
# ============================================================
class BusyGate:
    """统一管理「任务进行中」时哪些控件该禁用。

    用法：
        gate = BusyGate()
        gate.add(btn1, btn2)
        gate.set(True)      # 全部禁用
        gate.set(False)     # 全部解禁
    """

    def __init__(self):
        self._widgets: list[QWidget] = []

    def add(self, *widgets: QWidget) -> None:
        for w in widgets:
            if w is not None and w not in self._widgets:
                self._widgets.append(w)

    def set(self, busy: bool) -> None:
        for w in self._widgets:
            try:
                w.setEnabled(not busy)
            except RuntimeError:
                pass

    def busy(self) -> bool:
        return any(not w.isEnabled() for w in self._widgets)
