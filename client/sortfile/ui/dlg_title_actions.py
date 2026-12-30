# -*- coding: utf-8 -*-
"""「设置」对话框（标题栏快捷按钮 + 恢复默认窗口大小）。

用户要能配置标题栏上显示哪些快捷动作（目前是「建立索引」「清空回收站」）。

为什么单独一个文件：`QDialog` 是原生顶层窗口，全局 QSS 里
`QWidget#TitleBar` 那些规则管不到它 —— 不自带样式的话，暗色主窗口里
会弹一个白底黑字的小窗（和 `menu.ask_yes_no` / `dlg_history` 同一个坑）。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QDialog, QHBoxLayout, QLabel,
                               QPushButton, QVBoxLayout, QWidget)

from .theme import C, FS_H2, FS_SMALL, R_CTRL, SP_L, SP_M, SP_S


class TitleActionsDialog(QDialog):
    """勾选标题栏要显示的动作 + 一个「恢复默认窗口大小」按钮。

    `available`：[(key, 显示名, 说明), ...]，顺序即标题栏里的排列顺序。
    `current`：当前已启用的 key 列表。
    `default_size`：(w, h)，用于按钮文案；不给就只写「恢复默认窗口大小」。
    """

    # 点「恢复默认窗口大小」时发出去，由 MainWindow 真正去 resize + 落盘。
    # 用信号而不是直接调父窗口：对话框不该知道父窗口的类。
    reset_window = Signal()

    # 固定宽度；高度由内容一次算好，**不要**用 `resize(w, 0)` ——
    # 那样 Qt 会先按 0 高显示、show 时再按布局撑开，用户看到小弹窗「变大变小」。
    DLG_W = 520

    def __init__(self, parent=None, available=None, current=None,
                 default_size=None):
        super().__init__(parent)
        self.setObjectName("TitleActionDlg")
        self.setWindowTitle("设置")
        self.setModal(True)
        self.setStyleSheet(_QSS)

        self._items: list[tuple[str, str, str]] = list(available or [])
        self._boxes: dict[str, QCheckBox] = {}
        self._chosen: list[str] = list(current or [])
        self._default_size = tuple(default_size) if default_size else None
        self._build()
        self._fit_before_show()

    def _fit_before_show(self) -> None:
        """在**显示之前**把尺寸定成最终值，避免打开瞬间的那一次撑开。

        之前是 `resize(520, 0)`：高度写 0，Qt 在 show 时才按布局算出真实高度
        （实测 0 → 268），肉眼就是「弹窗先出来一条、再长高」。
        这里改成先让布局算完再定高；宽度保持固定，文案换行才不会随内容跳。
        """
        lay = self.layout()
        if lay is not None:
            lay.activate()
        h = max(self.sizeHint().height(), self.minimumSizeHint().height())
        self.resize(self.DLG_W, h)

    def _build(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SP_L + 4, SP_M + 2, SP_L + 4, SP_M)
        lay.setSpacing(SP_M)

        t = QLabel("标题栏显示哪些按钮")
        t.setObjectName("DlgTitle")
        lay.addWidget(t)

        h = QLabel("勾选的动作会出现在右上角（窗口控制钮左边）。"
                   "标题栏地方有限，建议只放一两个最常用的。")
        h.setObjectName("DlgHint")
        h.setWordWrap(True)
        lay.addWidget(h)

        if not self._items:
            empty = QLabel("（还没有可配置的动作）")
            empty.setObjectName("DlgHint")
            lay.addWidget(empty)

        for key, label, desc in self._items:
            row = QHBoxLayout()
            row.setSpacing(SP_S)
            cb = QCheckBox(label)
            cb.setChecked(key in self._chosen)
            cb.setCursor(Qt.PointingHandCursor)
            if desc:
                cb.setToolTip(desc)
            row.addWidget(cb)
            if desc:
                lb = QLabel(desc)
                lb.setObjectName("DlgHint")
                row.addWidget(lb, 1)
            row.addStretch(0)
            lay.addLayout(row)
            self._boxes[key] = cb

        # ---- 窗口大小（第二十九轮后新增的止血按钮）----
        # 分隔线用固定 1px 的 QWidget 而不是 QFrame(HLine)：QFrame 的 HLine 靠
        # 自身 frame 绘制，在这套 QSS 下 `background` 不上色，画出来看不见。
        line = QWidget()
        line.setObjectName("DlgLine")
        line.setFixedHeight(1)
        lay.addWidget(line)

        sub = QLabel("窗口大小")
        sub.setObjectName("DlgSub")
        lay.addWidget(sub)

        hint2 = QLabel("窗口偶尔会被撑得比屏幕还大：底边跑到屏幕外抓不到，"
                       "只能拖左右两边，高度就再也改不回去。点下面的按钮恢复"
                       "默认大小并居中，之后你随便拖，拖成什么样它记什么样。")
        hint2.setObjectName("DlgHint")
        hint2.setWordWrap(True)
        lay.addWidget(hint2)

        row2 = QHBoxLayout()
        row2.setSpacing(SP_S)
        text = "恢复默认窗口大小"
        if self._default_size:
            text += f"（{self._default_size[0]} × {self._default_size[1]}）"
        self.btn_reset = QPushButton(text)
        self.btn_reset.setCursor(Qt.PointingHandCursor)
        self.btn_reset.clicked.connect(self._on_reset)
        row2.addWidget(self.btn_reset)
        self.lbl_done = QLabel("")
        self.lbl_done.setObjectName("DlgOk")
        self.lbl_done.hide()
        row2.addWidget(self.lbl_done)
        row2.addStretch(1)
        lay.addLayout(row2)

        lay.addSpacing(SP_S)
        btns = QHBoxLayout()
        btns.setSpacing(SP_S)
        btns.addStretch(1)
        b_ok = QPushButton("确定")
        b_ok.setObjectName("Primary")
        b_ok.setCursor(Qt.PointingHandCursor)
        b_ok.clicked.connect(self._ok)
        btns.addWidget(b_ok)
        b_cancel = QPushButton("取消")
        b_cancel.setCursor(Qt.PointingHandCursor)
        b_cancel.clicked.connect(self.reject)
        btns.addWidget(b_cancel)
        lay.addLayout(btns)

    def _on_reset(self) -> None:
        """立即生效（不等「确定」）—— 这是个动作，不是选项。"""
        self.reset_window.emit()
        p = self.parent()
        try:
            self.lbl_done.setText(f"✓ 已恢复为 {p.width()} × {p.height()}")
        except Exception:                                    # noqa: BLE001
            self.lbl_done.setText("✓ 已恢复")
        self.lbl_done.show()
        # 父窗口大小变了，把对话框重新摆回它中间，别歪在一边
        try:
            if p is not None:
                g = p.geometry()
                self.move(g.center().x() - self.width() // 2,
                          max(g.top() + 40,
                              g.center().y() - self.height() // 2))
        except Exception:                                    # noqa: BLE001
            pass

    def _ok(self) -> None:
        # 按 _items 的顺序收集，保证标题栏里按钮顺序稳定（不随勾选先后变）
        self._chosen = [k for k, _l, _d in self._items
                        if self._boxes[k].isChecked()]
        self.accept()

    def chosen(self) -> list[str]:
        """用户确认的动作 key（按 available 的顺序）。"""
        return list(self._chosen)


_QSS = f"""
QDialog#TitleActionDlg {{ background: {C['card']}; }}
QLabel#DlgTitle {{ color: {C['fg']}; font-size: {FS_H2}px; font-weight: 600; }}
QLabel#DlgSub {{ color: {C['fg']}; font-size: {FS_H2 - 1}px; font-weight: 600; }}
QLabel#DlgHint {{ color: {C['fg3']}; font-size: {FS_SMALL}px; }}
QLabel#DlgOk {{ color: {C['accent']}; font-size: {FS_SMALL}px; }}
QWidget#DlgLine {{ background: {C['line2']}; }}
/* 复选框的 indicator **不要**在这里重定义：全局 QSS 里那份带
   `image: url(<生成的勾选图标>)`，一旦这里也写 `::indicator:checked`，
   这一级规则会把那条 image 盖掉 —— 勾选后只剩一个纯蓝方块，没有勾。
   这里只改字号。 */
QCheckBox {{ font-size: {FS_SMALL + 1}px; }}
QPushButton {{
    background: {C['sunken']}; color: {C['fg']};
    border: 1px solid {C['line']}; border-radius: {R_CTRL}px;
    padding: 6px 16px;
}}
QPushButton:hover {{ background: {C['hover']}; border-color: {C['line2']}; }}
QPushButton#Primary {{
    background: {C['accent']}; border: 1px solid {C['accent']};
    color: #FFFFFF; font-weight: 600;
}}
QPushButton#Primary:hover {{ background: {C['accent_dim']};
    border-color: {C['accent_dim']}; }}
"""
