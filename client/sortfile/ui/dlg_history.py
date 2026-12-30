# -*- coding: utf-8 -*-
"""整理历史弹窗（功能一「整理历史」）。

为什么单独一个文件：`QDialog` 是**原生顶层窗口**，全局 QSS 里
`QWidget#Root, QWidget#Page` 那条背景规则管不到它 —— 暗色主窗口里会弹出
一个白底黑字的小窗（跟 `dlg_cluster.py` / `menu.ask_yes_no` 同一个坑）。
所以弹窗必须自带一份 QSS。

这一屏解决的是「一键还原只能还原最后一次」：
每次整理在 `sortFile_history/` 落一条快照，这里列出来，随便挑一条单独还原。
「清空历史」也放在这里 —— 它**只删记录**，不动磁盘文件、不动回收站。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout,
                               QHeaderView, QLabel, QPushButton, QTableWidget,
                               QTableWidgetItem, QVBoxLayout)

from .theme import C, FS_H2, FS_SMALL, R_CTRL, SP_L, SP_M, SP_S

# 列常量（测试按名字取，别改顺序）
COL_TIME = 0
COL_MODE = 1
COL_WHERE = 2
COL_COUNT = 3
COL_STATE = 4


class HistoryDialog(QDialog):
    """整理历史清单。

    `items` 是 `pages.folder.list_history()` 的返回（摘要，新 → 旧），每项：
        id / time / mode("new"|"direct") / where / n_steps / n_trashed
        / count / in_progress / restored_at
    `on_restore(sid)` —— 点「还原选中」时回调，真正的还原由页面在后台线程做；
    `on_clear()` —— 点「清空历史」时回调，返回删掉的条数。
    """

    HEAD = ["时间", "方式", "位置", "动作", "状态"]
    # 时间列要放得下「2026-10-22 20:11:33」（19 字符等宽）—— 140 会把秒截掉
    COL_W = [170, 92, 420, 66, 92]

    def __init__(self, parent=None, items=None, on_restore=None,
                 on_clear=None, log=None, hint_n: int = 200):
        super().__init__(parent)
        self.setObjectName("HistDlg")
        self.setWindowTitle("整理历史 · 整理文件夹")
        self.setModal(False)
        self.setStyleSheet(_HIST_QSS)
        self.resize(880, 480)

        self._items: list[dict] = list(items or [])
        self._on_restore = on_restore
        self._on_clear = on_clear
        self._log = log or (lambda _m: None)
        self._hint_n = hint_n
        self._build()

    # ============================================================
    # 构建
    # ============================================================
    def _build(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SP_L + 4, SP_M + 2, SP_L + 4, SP_M)
        lay.setSpacing(SP_M)

        t = QLabel("整理历史")
        t.setObjectName("DlgTitle")
        lay.addWidget(t)

        h = QLabel("每次整理留一条记录 · 挑一条单独还原（只回滚那一次）· "
                   "「一键还原」永远指向最新一条未还原的")
        h.setObjectName("DlgHint")
        h.setWordWrap(True)
        lay.addWidget(h)

        self.table = QTableWidget(0, len(self.HEAD))
        self.table.setObjectName("HistTable")
        self.table.setHorizontalHeaderLabels(self.HEAD)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setDefaultSectionSize(28)
        hh = self.table.horizontalHeader()
        hh.setHighlightSections(False)
        hh.setSectionResizeMode(COL_WHERE, QHeaderView.Stretch)
        for c in range(len(self.HEAD)):
            if c != COL_WHERE:
                hh.setSectionResizeMode(c, QHeaderView.Interactive)
                self.table.setColumnWidth(c, self.COL_W[c])
        self.table.itemSelectionChanged.connect(self._sync)
        self.table.itemDoubleClicked.connect(self._on_dbl)
        lay.addWidget(self.table, 1)

        self.foot = QLabel("")
        self.foot.setObjectName("DlgFoot")
        self.foot.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.foot.setWordWrap(True)
        lay.addWidget(self.foot)

        row = QHBoxLayout()
        row.setSpacing(SP_S)
        self.b_clear = QPushButton("清空历史")
        self.b_clear.setObjectName("Danger")
        self.b_clear.setCursor(Qt.PointingHandCursor)
        self.b_clear.setToolTip("只删这些记录：不动磁盘上的文件，也不动回收站")
        self.b_clear.clicked.connect(self._do_clear)
        row.addWidget(self.b_clear)
        row.addStretch(1)

        self.b_restore = QPushButton("还原选中")
        self.b_restore.setObjectName("Primary")
        self.b_restore.setCursor(Qt.PointingHandCursor)
        self.b_restore.clicked.connect(self._do_restore)
        row.addWidget(self.b_restore)

        self.b_close = QPushButton("关闭")
        self.b_close.setCursor(Qt.PointingHandCursor)
        self.b_close.clicked.connect(self.close)
        row.addWidget(self.b_close)
        lay.addLayout(row)

        self.set_items(self._items)

    # ============================================================
    # 数据
    # ============================================================
    def set_items(self, items) -> None:
        self._items = list(items or [])
        self._fill()

    def _fill(self, keep: str | None = None) -> None:
        """整表重建。

        ⚠️ `keep` 用 **id** 而不是行号：还原完刷新一次表，行号会变，
        按行号恢复选中会跳到隔壁那条记录上。
        """
        if keep is None:
            cur = self.current_row()
            keep = cur["id"] if cur else None

        self.table.setRowCount(0)
        self.table.setRowCount(len(self._items))
        mono = QFont("Consolas")
        mono.setPointSizeF(9.5)

        for i, it in enumerate(self._items):
            restored = bool(it.get("restored_at"))
            vals = [
                it.get("time") or "-",
                "原地改名" if it.get("mode") == "direct" else "移出+改名",
                it.get("where") or "-",
                str(it.get("count") or 0),
                self._state_text(it),
            ]
            for c, v in enumerate(vals):
                cell = QTableWidgetItem(v)
                if restored:
                    cell.setForeground(QBrush(QColor(C["fade"])))
                elif c == COL_TIME:
                    cell.setFont(mono)
                    cell.setForeground(QBrush(QColor(C["fg2"])))
                elif c == COL_WHERE:
                    cell.setFont(mono)
                    cell.setForeground(QBrush(QColor(C["fg2"])))
                elif c == COL_COUNT:
                    cell.setFont(mono)
                    cell.setTextAlignment(Qt.AlignCenter)
                    cell.setForeground(QBrush(QColor(C["fg2"])))
                elif c == COL_STATE:
                    if it.get("in_progress"):
                        cell.setForeground(QBrush(QColor(C["warn"])))
                    else:
                        cell.setForeground(QBrush(QColor(C["ok"])))
                elif c == COL_MODE:
                    cell.setForeground(QBrush(QColor(C["fg2"])))
                cell.setToolTip(self._tip(it))
                self.table.setItem(i, c, cell)

        if keep:
            for i, it in enumerate(self._items):
                if it.get("id") == keep:
                    self.table.setCurrentCell(i, COL_STATE)
                    break
        if self.table.currentRow() < 0 and self._items:
            self.table.setCurrentCell(0, COL_STATE)
        self._sync()

    @staticmethod
    def _state_text(it: dict) -> str:
        if it.get("restored_at"):
            return "已还原"
        if it.get("in_progress"):
            return "中途中断"
        return "可还原"

    def _tip(self, it: dict) -> str:
        lines = [
            f"时间：{it.get('time') or '-'}",
            f"方式：{'原地改名' if it.get('mode') == 'direct' else '移出+改名'}",
            f"位置：{it.get('where') or '-'}",
            f"动作：改名/移动 {it.get('n_steps', 0)} 个 · "
            f"回收站 {it.get('n_trashed', 0)} 项",
            f"状态：{self._state_text(it)}",
        ]
        if it.get("restored_at"):
            lines.append(f"已于 {it['restored_at']} 还原")
        elif it.get("in_progress"):
            lines.append("这条记录是做到一半中断的，已完成的动作仍可还原")
        lines.append("")
        lines.append("双击这一行 = 还原这一次整理")
        return "\n".join(lines)

    def current_row(self) -> dict | None:
        r = self.table.currentRow()
        if 0 <= r < len(self._items):
            return self._items[r]
        return None

    # ============================================================
    # 交互
    # ============================================================
    def _sync(self) -> None:
        it = self.current_row()
        self.b_clear.setEnabled(bool(self._items))
        can = bool(it) and not it.get("restored_at") and (
            (it.get("n_steps") or 0) + (it.get("n_trashed") or 0) > 0)
        self.b_restore.setEnabled(can)
        if it is None:
            self.foot.setText(f"共 {len(self._items)} 条记录（当前无选中行）")
            return
        left = sum(1 for x in self._items if not x.get("restored_at"))
        if it.get("restored_at"):
            self.foot.setText(
                f"{it.get('time')} · 这条已经还原过了（{it['restored_at']}），"
                f"记录保留着，不会自动消失")
        else:
            self.foot.setText(
                f"共 {len(self._items)} 条记录 · {left} 条未还原 · "
                f"选中：{it.get('time')} · {it.get('where') or '-'} · "
                f"{it.get('count') or 0} 个动作")
        if len(self._items) > self._hint_n:
            self.foot.setText(self.foot.text() +
                              f"　（超过 {self._hint_n} 条了，建议清掉旧记录）")

    def _on_dbl(self, _item) -> None:
        self._do_restore()

    def _do_restore(self) -> None:
        it = self.current_row()
        if it is None or it.get("restored_at") or self._on_restore is None:
            return
        sid = str(it.get("id") or "")
        if not sid:
            return
        self._on_restore(sid)

    def _do_clear(self) -> None:
        if not self._items or self._on_clear is None:
            return
        # 页面那边会写日志、弹确认框；这里只负责把表刷成空
        n = self._on_clear()
        if n:
            self.set_items([])


# 弹窗自带 QSS：QDialog 不受 app 级 `QWidget#Root, QWidget#Page` 背景规则管
_HIST_QSS = f"""
QDialog#HistDlg {{ background: {C['card']}; }}
QLabel#DlgTitle {{ color: {C['fg']}; font-size: {FS_H2}px; font-weight: 600; }}
QLabel#DlgHint {{ color: {C['fg2']}; font-size: {FS_SMALL}px; }}
QLabel#DlgFoot {{ color: {C['fg3']}; font-size: {FS_SMALL}px; padding: 2px 0; }}
QTableWidget#HistTable {{
    background: {C['bg']}; alternate-background-color: {C['card']};
    border: 1px solid {C['line']}; border-radius: {R_CTRL}px;
    gridline-color: transparent; color: {C['fg']};
    selection-background-color: {C['accent_soft']}; selection-color: {C['fg']};
    outline: none;
}}
QTableWidget#HistTable::item {{ padding: 4px 6px; border: none; }}
QTableWidget#HistTable::item:hover {{ background: {C['hover']}; }}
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
QPushButton#Danger {{
    background: {C['dangerbtn']}; border: 1px solid {C['dangerbtn']};
    color: #FFFFFF; font-weight: 600;
}}
QPushButton#Danger:hover {{ background: {C['danger']};
    border-color: {C['danger']}; }}
QPushButton#Danger:disabled {{ background: {C['sunken']};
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
