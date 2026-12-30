# -*- coding: utf-8 -*-
"""通用表格模型。

设计目标：功能页只要给一个「表头 + 行取值函数」，就能把任意 dataclass
列表塞进 QTableView，不用各自写一份 QAbstractTableModel 子类。

性能约定：
  · 取值函数必须廉价（字符串拼装即可），不要在 data() 里做 IO；
  · 缩略图这类重对象不要走这里，交给 delegate 的 paint 从行对象直接取。
"""
from __future__ import annotations

from typing import Any, Callable, Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QColor

from ..ui.theme import C

RowFn = Callable[[Any], Sequence[Any]]


class ObjectTableModel(QAbstractTableModel):
    """把对象列表映射成表格。

    参数
    ----
    headers : 列标题
    row_fn  : 行对象 -> 该行各列的显示值（长度需与 headers 一致）
    colors  : 可选，列号 -> (背景色, 前景色)，用来做「已标记删除」置灰
    """

    def __init__(self, headers: list[str], row_fn: RowFn,
                 colors: dict[int, tuple[str, str]] | None = None,
                 parent=None):
        super().__init__(parent)
        self._headers = list(headers)
        self._row_fn = row_fn
        self._colors = colors or {}
        self._items: list[Any] = []

    # ---------------- 数据装载 ----------------
    def set_items(self, items: list[Any]) -> None:
        """整体替换。用 reset 而不是逐行 insert —— 大数据量下快得多。"""
        self.beginResetModel()
        self._items = list(items)
        self.endResetModel()

    def items(self) -> list[Any]:
        return self._items

    def item_at(self, row: int) -> Any | None:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def row_of(self, pred: Callable[[Any], bool]) -> int:
        for i, it in enumerate(self._items):
            if pred(it):
                return i
        return -1

    # ---------------- Qt 接口 ----------------
    def rowCount(self, parent=QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._items)

    def columnCount(self, parent=QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._headers)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        row, col = index.row(), index.column()
        if not (0 <= row < len(self._items)):
            return None

        if role in (Qt.DisplayRole, Qt.EditRole):
            vals = self._row_fn(self._items[row])
            if 0 <= col < len(vals):
                v = vals[col]
                return "" if v is None else str(v)
            return ""

        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignLeft | Qt.AlignVCenter)

        if role in (Qt.BackgroundRole, Qt.ForegroundRole):
            spec = self._colors.get(col)
            if spec:
                bg, fg = spec
                obj = self._items[row]
                if getattr(obj, "marked_del", False):
                    return QColor(bg if role == Qt.BackgroundRole else fg)
            return None

        if role == Qt.UserRole:
            return self._items[row]

        return None

    def headerData(self, section: int, orientation: Qt.Orientation,
                   role: int = Qt.DisplayRole):
        if role != Qt.DisplayRole:
            return None
        if orientation == Qt.Horizontal:
            if 0 <= section < len(self._headers):
                return self._headers[section]
            return None
        return section + 1

    # ---------------- 变更通知 ----------------
    def touch_row(self, row: int) -> None:
        """单行内容变了（比如标记删除后要重绘背景）。"""
        if 0 <= row < len(self._items):
            left = self.index(row, 0)
            right = self.index(row, max(0, len(self._headers) - 1))
            self.dataChanged.emit(left, right)

    def append(self, item: Any) -> None:
        n = len(self._items)
        self.beginInsertRows(QModelIndex(), n, n)
        self._items.append(item)
        self.endInsertRows()

    def extend(self, items: list[Any]) -> None:
        items = list(items)
        if not items:
            return
        n = len(self._items)
        self.beginInsertRows(QModelIndex(), n, n + len(items) - 1)
        self._items.extend(items)
        self.endInsertRows()
