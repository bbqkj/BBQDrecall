# -*- coding: utf-8 -*-
"""聚束详情弹窗（功能五「相似资源·全库互查」点聚束行的「比对详情」）。

为什么单独一个文件：`QDialog` 是**原生顶层窗口**，全局 QSS 里
`QWidget#Root, QWidget#Page` 的背景规则管不到它 —— 暗色主窗口里会弹出
一个白底黑字的小窗。所以弹窗必须自带一份 QSS（和 `menu.py:ask_yes_no`
同一个道理），这里顺带把表头 / 交替行 / 滚动条也补齐。

内容口径（去冗余的关键）：一个聚束 = 一堆文件夹「互相相似」，
主表里是 **N 对候选**（11 行）—— 同一个文件夹会在多行里反复出现，
用户要自己在脑子里做聚合。这里折叠成 **每个文件夹一行**，
按该文件夹的**投票总和**降序：谁是一套的正主、谁只是搭个边，一眼可见。
双击某一行 = 拿它和「票数最高的那位搭档」进功能二看逐文件比对。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QDialog,
                               QHBoxLayout, QHeaderView, QLabel, QPushButton,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)

from ..core.util import dir_name, open_path, reveal_path
from .theme import C, FS_H2, FS_SMALL, R_CTRL, SP_L, SP_M, SP_S

# 列常量（外部测试按名字取，别改顺序）
COL_NO = 0
COL_NAME = 1
COL_PATH = 2
COL_VOTES = 3
COL_PAIRS = 4
COL_BEST = 5
COL_FILES = 6


class ClusterDialog(QDialog):
    """一个聚束的「文件夹汇总」。

    `rows` 由 `pages.dupes.cluster_dirs()` 给出，每项：
        path / name / files_n / votes / pairs / best / best_peer / best_peer_name
    `on_compare(row)` —— 用户要「看这一行的逐文件比对」时回调。
    """

    HEAD = ["#", "文件夹", "目录路径", "总票数", "相关对", "最高单对", "文件数"]
    COL_W = [40, 190, 300, 84, 66, 84, 74]
    DEFAULT_SORT = COL_VOTES

    _KEYS = {
        COL_NO: lambda r: 0,
        COL_NAME: lambda r: r["name"],
        COL_PATH: lambda r: r["path"],
        COL_VOTES: lambda r: r["votes"],
        COL_PAIRS: lambda r: r["pairs"],
        COL_BEST: lambda r: r["best"],
        COL_FILES: lambda r: r["files_n"],
    }

    def __init__(self, parent=None, rows=None, summary: str = "",
                 hint: str = "", on_compare=None, log=None):
        super().__init__(parent)
        self.setObjectName("ClusterDlg")
        self.setWindowTitle("聚束详情 · 相似资源·全库互查")
        self.setModal(False)
        self.setStyleSheet(_CLUSTER_QSS)
        self.resize(940, 560)

        self._rows: list[dict] = list(rows or [])
        self._sort_col = self.DEFAULT_SORT
        self._sort_desc = True
        self._on_compare = on_compare
        self._log = log or (lambda _m: None)
        self._build(summary, hint)

    # ============================================================
    # 构建
    # ============================================================
    def _build(self, summary: str, hint: str) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SP_L + 4, SP_M + 2, SP_L + 4, SP_M)
        lay.setSpacing(SP_M)

        t = QLabel(summary or "聚束")
        t.setObjectName("DlgTitle")
        t.setWordWrap(True)
        lay.addWidget(t)

        h = QLabel(hint or "按每个文件夹的投票总和排序 · 双击一行看它与最高票搭档的逐文件比对")
        h.setObjectName("DlgHint")
        h.setWordWrap(True)
        lay.addWidget(h)

        # ---- 表格 ----
        self.table = QTableWidget(0, len(self.HEAD))
        self.table.setObjectName("ClusterTable")
        self.table.setHorizontalHeaderLabels(self.HEAD)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.verticalHeader().setDefaultSectionSize(30)
        hh = self.table.horizontalHeader()
        hh.setSectionsClickable(True)
        hh.setHighlightSections(False)
        hh.setSectionResizeMode(COL_PATH, QHeaderView.Stretch)
        for c in range(len(self.HEAD)):
            if c != COL_PATH:
                hh.setSectionResizeMode(c, QHeaderView.Interactive)
                self.table.setColumnWidth(c, self.COL_W[c])
        hh.sectionClicked.connect(self._on_sort)
        self.table.itemSelectionChanged.connect(self._sync_buttons)
        self.table.itemDoubleClicked.connect(self._on_dbl)
        self.table.customContextMenuRequested.connect(self._menu)
        lay.addWidget(self.table, 1)

        # ---- 底部 ----
        self.foot = QLabel("")
        self.foot.setObjectName("DlgFoot")
        self.foot.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.foot)

        row = QHBoxLayout()
        row.setSpacing(SP_S)
        self.b_open = self._btn("打开文件夹", self._do_open)
        self.b_reveal = self._btn("在资源管理器中定位", self._do_reveal)
        self.b_copy = self._btn("复制路径", self._do_copy)
        self.b_copy_all = self._btn("复制全部路径", self._do_copy_all)
        row.addWidget(self.b_open)
        row.addWidget(self.b_reveal)
        row.addWidget(self.b_copy)
        row.addWidget(self.b_copy_all)
        row.addStretch(1)
        self.b_cmp = QPushButton("比对")
        self.b_cmp.setObjectName("Primary")
        self.b_cmp.setCursor(Qt.PointingHandCursor)
        self.b_cmp.clicked.connect(self._do_compare)
        self.b_cmp.setToolTip("把这一行和它票数最高的搭档送进「找相似资源」")
        row.addWidget(self.b_cmp)
        self.b_close = QPushButton("关闭")
        self.b_close.setCursor(Qt.PointingHandCursor)
        self.b_close.clicked.connect(self.close)
        row.addWidget(self.b_close)
        lay.addLayout(row)

        QShortcut(QKeySequence.Copy, self.table,
                  context=Qt.WidgetWithChildrenShortcut,
                  activated=self._do_copy)

        self._fill()
        self._sync_buttons()

    def _btn(self, text: str, slot) -> QPushButton:
        b = QPushButton(text)
        b.setCursor(Qt.PointingHandCursor)
        b.clicked.connect(slot)
        return b

    # ============================================================
    # 数据
    # ============================================================
    def _sorted(self) -> list[dict]:
        keyf = self._KEYS[self._sort_col]
        out = sorted(self._rows, key=lambda r: (keyf(r), r["path"]))
        return out[::-1] if self._sort_desc else out

    def _fill(self, keep: str | None = None) -> None:
        """整表重建。

        ⚠️ 不用 `QTableWidget.sortItems()`：它按 `DisplayRole` 的**字符串**比，
        "87" 会排在 "512" 后面 —— 票数列全是数字时排序直接错位。
        这里自己排好再填，列号 `#` 也跟着显示顺序重排。

        ⚠️ `keep` 必须由调用方在**换排序键之前**取好（传 path 而不是行号）：
        行号只对旧顺序有意义，`_on_sort` 一改 `_sort_col`，`current_row()`
        读出来的行号就已经指向另一个文件夹了 —— 表现为「一换排序选中就跳到别人」。
        """
        if keep is None:
            cur = self.current_row()
            keep = cur["path"] if cur is not None else None

        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        self.table.setRowCount(len(self._rows))
        mono = QFont("Consolas")
        mono.setPointSizeF(9.5)

        for i, r in enumerate(self._sorted()):
            vals = [
                str(i + 1),
                r["name"],
                r["path"],
                str(r["votes"]),
                str(r["pairs"]),
                str(r["best"]),
                str(r["files_n"]) if r["files_n"] else "-",
            ]
            for c, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if c in (COL_VOTES, COL_BEST):
                    it.setFont(mono)
                    it.setTextAlignment(Qt.AlignCenter)
                    it.setForeground(QBrush(QColor(
                        C["ok"] if c == COL_VOTES else C["warn"])))
                elif c in (COL_PATH, COL_FILES):
                    it.setForeground(QBrush(QColor(C["fg2"])))
                    if c == COL_PATH:
                        it.setFont(mono)
                elif c == COL_NO:
                    it.setForeground(QBrush(QColor(C["fg3"])))
                    it.setTextAlignment(Qt.AlignCenter)
                elif c == COL_NAME:
                    f = it.font()
                    f.setBold(True)
                    it.setFont(f)
                elif c == COL_PAIRS:
                    it.setForeground(QBrush(QColor(C["fg2"])))
                    it.setTextAlignment(Qt.AlignCenter)
                it.setToolTip(self._cell_tip(r))
                self.table.setItem(i, c, it)

        if keep is not None:
            for i, r in enumerate(self._sorted()):
                if r["path"] == keep:
                    self.table.setCurrentCell(i, 0)
                    break
        self.table.viewport().update()

    def _cell_tip(self, r: dict) -> str:
        return (f"{r['name']}\n{r['path']}\n\n"
                f"投票总和 {r['votes']}（参与 {r['pairs']} 对候选）\n"
                f"最高单对 {r['best']} 票 · 搭档：{r.get('best_peer_name') or '-'}\n"
                f"夹内文件 {r['files_n'] or '未知'}\n\n"
                f"双击这一行 = 把它与「{r.get('best_peer_name') or '?'}」"
                f"送进「找相似资源」看逐文件比对")

    def _on_sort(self, col: int) -> None:
        # ⚠️ 先按 **path** 记住选中行，再改排序键 —— 见 _fill(keep=...) 的说明
        cur = self.current_row()
        keep = cur["path"] if cur is not None else None
        if col == self._sort_col:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col = col
            # 票数 / 对数这类「越大越像同源」的列默认降序，其余升序好读
            self._sort_desc = col in (COL_VOTES, COL_BEST, COL_PAIRS,
                                      COL_FILES)
        self._fill(keep=keep)
        self._sync_buttons()

    def current_row(self) -> dict | None:
        r = self.table.currentRow()
        rows = self._sorted()
        if 0 <= r < len(rows):
            return rows[r]
        return None

    # ============================================================
    # 交互
    # ============================================================
    def _sync_buttons(self) -> None:
        r = self.current_row()
        on = r is not None
        for b in (self.b_open, self.b_reveal, self.b_copy, self.b_cmp):
            b.setEnabled(on)
        if r is None:
            self.b_cmp.setText("比对")
            self.foot.setText(f"共 {len(self._rows)} 个文件夹"
                              f"（当前无选中行）")
            return
        peer = r.get("best_peer_name") or dir_name(r.get("best_peer") or "")
        self.b_cmp.setText(f"与「{peer}」比对…" if peer else "比对")
        self.b_cmp.setToolTip(
            f"把 {r['name']} 与它票数最高的那一位（{peer} · {r['best']} 票）"
            f"送进「找相似资源」")
        self.foot.setText(
            f"{r['name']} · 投票总和 {r['votes']} · 参与 {r['pairs']} 对 · "
            f"最高单对 {r['best']} 票（搭档 {peer or '-'}）")

    def _on_dbl(self, _item) -> None:
        if self.current_row() is not None:
            self._do_compare()

    def _do_compare(self) -> None:
        r = self.current_row()
        if r is None:
            return
        if self._on_compare is None:
            return
        self._on_compare(r)
        self.close()

    def _do_open(self) -> None:
        r = self.current_row()
        if not r:
            return
        try:
            open_path(r["path"])
        except Exception as e:                                  # noqa: BLE001
            self._log(f"打开失败：{e}")

    def _do_reveal(self) -> None:
        r = self.current_row()
        if not r:
            return
        try:
            reveal_path(r["path"])
        except Exception as e:                                  # noqa: BLE001
            self._log(f"定位失败：{e}")

    def _do_copy(self) -> None:
        r = self.current_row()
        if not r:
            return
        QApplication.clipboard().setText(r["path"])
        self._log(f"已复制路径：{r['name']}")

    def _do_copy_all(self) -> None:
        if not self._rows:
            return
        # 按显示顺序（票数从高到低）复制，用户粘到记事本就是排序好的清单
        txt = "\n".join(r["path"] for r in self._sorted())
        QApplication.clipboard().setText(txt)
        self._log(f"已复制 {len(self._rows)} 个文件夹的路径")

    def _menu(self, pos) -> None:
        from .menu import add_head, add_sep, make_menu
        item = self.table.itemAt(pos)
        if item is not None:
            self.table.setCurrentCell(item.row(), 0)
        r = self.current_row()
        if r is None:
            return
        peer = r.get("best_peer_name") or dir_name(r.get("best_peer") or "")
        m = make_menu(self)
        add_head(m, f"📁 {r['name']} · 投票总和 {r['votes']}")
        add_sep(m)
        a_cmp = m.addAction(f"与「{peer}」比对逐文件" if peer else "比对逐文件")
        a_open = m.addAction("打开文件夹")
        a_rev = m.addAction("在资源管理器中定位")
        add_sep(m)
        a_c1 = m.addAction("复制这个文件夹路径")
        a_cn = m.addAction("复制文件夹名")
        a_ca = m.addAction(f"复制这一束全部路径（{len(self._rows)} 条）")
        act = m.exec(self.table.viewport().mapToGlobal(pos))
        if act is None:
            return
        if act == a_cmp:
            self._do_compare()
        elif act == a_open:
            self._do_open()
        elif act == a_rev:
            self._do_reveal()
        elif act == a_c1:
            self._do_copy()
        elif act == a_cn:
            QApplication.clipboard().setText(r["name"])
            self._log(f"已复制文件夹名：{r['name']}")
        elif act == a_ca:
            self._do_copy_all()


# 弹窗自带 QSS：QDialog 不受 app 级 `QWidget#Root, QWidget#Page` 背景规则管，
# 必须显式给底色，否则暗色窗口里弹一个白底小窗。
_CLUSTER_QSS = f"""
QDialog#ClusterDlg {{ background: {C['card']}; }}
QLabel#DlgTitle {{ color: {C['fg']}; font-size: {FS_H2}px; font-weight: 600; }}
QLabel#DlgHint {{ color: {C['fg2']}; font-size: {FS_SMALL}px; }}
QLabel#DlgFoot {{ color: {C['fg3']}; font-size: {FS_SMALL}px;
    padding: 2px 0; }}
QTableWidget#ClusterTable {{
    background: {C['bg']}; alternate-background-color: {C['card']};
    border: 1px solid {C['line']}; border-radius: {R_CTRL}px;
    gridline-color: transparent; color: {C['fg']};
    selection-background-color: {C['accent_soft']}; selection-color: {C['fg']};
    outline: none;
}}
QTableWidget#ClusterTable::item {{ padding: 4px 6px; border: none; }}
QTableWidget#ClusterTable::item:hover {{ background: {C['hover']}; }}
QHeaderView {{ background: {C['head']}; }}
QHeaderView::section {{
    background: {C['head']}; color: {C['fg2']}; font-size: {FS_SMALL}px;
    padding: 6px 8px; border: none;
    border-right: 1px solid {C['line']}; border-bottom: 1px solid {C['line']};
}}
QHeaderView::section:hover {{ color: {C['fg']}; background: {C['hover']}; }}
QHeaderView::section:last {{ border-right: none; }}
QTableCornerButton::section {{ background: {C['head']}; border: none; }}
QPushButton {{
    background: {C['sunken']}; color: {C['fg']};
    border: 1px solid {C['line']}; border-radius: {R_CTRL}px;
    padding: 6px 14px;
}}
QPushButton:hover {{ background: {C['hover']}; border-color: {C['line2']}; }}
QPushButton:disabled {{ color: {C['fg3']}; border-color: {C['line']}; }}
QPushButton#Primary {{
    background: {C['accent']}; border: 1px solid {C['accent']};
    color: #FFFFFF; font-weight: 600;
}}
QPushButton#Primary:hover {{ background: {C['accent_dim']};
    border-color: {C['accent_dim']}; }}
QPushButton#Primary:disabled {{ background: {C['sunken']};
    border-color: {C['line']}; color: {C['fg3']}; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {C['line2']}; border-radius: 4px;
    min-height: 32px; }}
QScrollBar::handle:vertical:hover {{ background: {C['fg3']}; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: {C['line2']}; border-radius: 4px;
    min-width: 32px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QToolTip {{
    color: {C['fg']}; background: {C['card']};
    border: 1px solid {C['line2']}; padding: 6px 8px; font-size: {FS_SMALL}px;
}}
"""