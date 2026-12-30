# -*- coding: utf-8 -*-
"""右键菜单工厂。

为什么单独抽出来：Qt 在 Windows 上默认走**原生菜单**，QSS 里的 QMenu 样式
会被忽略，暗色主题下就会变成「浅底浅字」看不清（实测右键几乎全白）。
这里统一做三件事：
  1. `Qt.AA_DontUseNativeMenuBar` 之外，还要给菜单设 `Qt.NoDropShadowWindowHint`
     并显式 `setStyleSheet`，确保 QSS 生效；
  2. 危险项（删除）单独染色；
  3. 表头项（不可点的标题）置灰且不可选。

用法：
    m = make_menu(self)
    m.addAction(...)
    add_head(m, "1.jpg")
    add_sep(m)
    add_danger(m, "删除到回收站", on_delete)
    m.exec(global_pos)
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu

from .theme import C


def make_menu(parent=None) -> QMenu:
    """建一个暗色可读的菜单。"""
    m = QMenu(parent)
    # 强制走 Qt 自绘，否则 Windows 原生菜单会无视 QSS
    m.setWindowFlag(Qt.NoDropShadowWindowHint, False)
    m.setAttribute(Qt.WA_TranslucentBackground, False)
    m.setStyleSheet(_MENU_QSS)
    return m


def add_head(m: QMenu, text: str) -> QAction:
    """不可点的表头项（文件名之类）。"""
    a = m.addAction(text)
    a.setEnabled(False)
    return a


def add_sep(m: QMenu) -> None:
    m.addSeparator()


def add_danger(m: QMenu, text: str, slot) -> QAction:
    """危险项（删除）：配一个红色圆点图标，比改文字色稳（QSS 选择器选不到 QAction）。"""
    a = m.addAction(text)
    a.triggered.connect(slot)
    a.setIcon(_color_icon(C["danger"]))
    return a


def _color_icon(color: str):
    """给危险项配一个色点图标（比改文字颜色更稳）。"""
    from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
    pm = QPixmap(12, 12)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(color))
    p.drawEllipse(2, 2, 8, 8)
    p.end()
    return QIcon(pm)


# 兜底 QSS：即使 app 级样式没覆盖到，菜单自身也保证可读
_MENU_QSS = f"""
QMenu {{
    background: {C['card']};
    border: 1px solid {C['line2']};
    border-radius: 6px;
    padding: 5px;
    color: {C['fg']};
}}
QMenu::item {{
    background: transparent;
    color: {C['fg']};
    padding: 6px 24px 6px 14px;
    border-radius: 4px;
}}
QMenu::item:selected {{ background: {C['accent_soft']}; color: {C['fg']}; }}
QMenu::item:disabled {{ color: {C['fg3']}; }}
QMenu::separator {{ height: 1px; background: {C['line']}; margin: 4px 8px; }}
"""


def ask_yes_no(parent, title: str, text: str, danger: bool = False) -> bool:
    """暗色可读的确认框（替代 QMessageBox.question）。

    用户第六轮：「清理后端缓存的确认框之类文字看不见」—— Windows 上
    `QMessageBox.question` 走**原生对话框**，QSS 完全不生效，暗色主题下会
    变成「浅底浅字」。这里用自绘 QDialog + 显式 QSS，保证任何主题下文字都清楚。

    返回 True = 用户点了确认。
    """
    from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QPushButton,
                                   QVBoxLayout)
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.setModal(True)
    dlg.setObjectName("ConfirmDlg")
    dlg.setStyleSheet(_CONFIRM_QSS)
    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(18, 16, 18, 14)
    lay.setSpacing(14)
    lb = QLabel(text)
    lb.setObjectName("ConfirmText")
    lb.setWordWrap(True)
    lb.setMinimumWidth(300)
    lb.setTextInteractionFlags(Qt.TextSelectableByMouse)
    lay.addWidget(lb)

    row = QHBoxLayout()
    row.addStretch(1)
    btn_no = QPushButton("取消")
    btn_no.setObjectName("ConfirmNo")
    btn_no.setCursor(Qt.PointingHandCursor)
    btn_no.clicked.connect(dlg.reject)
    row.addWidget(btn_no)
    btn_yes = QPushButton("确定")
    btn_yes.setObjectName("ConfirmDanger" if danger else "ConfirmYes")
    btn_yes.setCursor(Qt.PointingHandCursor)
    btn_yes.setDefault(True)
    btn_yes.clicked.connect(dlg.accept)
    row.addWidget(btn_yes)
    lay.addLayout(row)
    return dlg.exec() == QDialog.Accepted


_CONFIRM_QSS = f"""
QDialog#ConfirmDlg {{ background: {C['card']}; }}
QLabel#ConfirmText {{ color: {C['fg']}; font-size: 13px; }}
QPushButton {{
    color: {C['fg']}; background: {C['sunken']};
    border: 1px solid {C['line2']}; border-radius: 6px;
    padding: 5px 16px; min-width: 64px;
}}
QPushButton:hover {{ background: {C['hover']}; }}
QPushButton#ConfirmYes {{ background: {C['accent']}; color: #ffffff;
    border-color: {C['accent']}; font-weight: 600; }}
QPushButton#ConfirmYes:hover {{ background: {C['accent']}; }}
QPushButton#ConfirmDanger {{ background: {C['danger']}; color: #ffffff;
    border-color: {C['danger']}; font-weight: 600; }}
QPushButton#ConfirmDanger:hover {{ background: {C['danger']}; }}
"""
