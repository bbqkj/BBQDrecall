# -*- coding: utf-8 -*-
"""「Drecall 地址」下面那一行：后端启动脚本 + 选择 + 启动后端。

为什么做成控件而不是在两个页面里各写一遍：
「整理文件夹」和「同步索引」都有地址输入框（历史上是两套，键也不一样），
但启动脚本只有一份 —— 在这页配好，那页就该能直接用。所以路径存在模块级
`SCRIPT`（`ScriptStore`）里，两页的控件都监听它，谁改都立刻同步给另一个。
"""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QVBoxLayout, QWidget)

from ..core import backend as B
from ..core.const import DEFAULT_BACKEND_SCRIPT
from .theme import C, SP_S


class ScriptStore(QObject):
    """启动脚本路径的唯一真相（跨页面共用）。"""

    changed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._path = ""

    def path(self) -> str:
        return B.clean_path(self._path)

    def set_path(self, p) -> None:
        p = "" if p is None else str(p)
        if p == self._path:
            return
        self._path = p
        self.changed.emit(self.path())

    def seed(self, value: str) -> None:
        """静默写初值（构造期用；已有值就不动，也不广播）。

        为什么不直接 `set_path`：构造第二个页面的控件时广播出去没人接，
        反而容易在「谁先构造」上绕圈。等两个控件都建好了，用户在任一页
        打字/选择时再走 `set_path` 同步。
        """
        if not self._path and value:
            self._path = str(value)


# 模块级单例：prefs 的 bind 也用它的 path/set_path
SCRIPT = ScriptStore()


def reset_script(value: str = "") -> None:
    """测试与「恢复默认」用：绕过信号直接改内存值。"""
    SCRIPT._path = "" if value is None else str(value)


class BackendRow(QWidget):
    """一行「启动脚本」+ 下面一行状态提示。

    用法：
        row = BackendRow(ctx, self._api)      # _api() 返回当前后端地址
        card.body().addWidget(row)            # 紧贴在地址行下面
        ctx.prefs.bind("backend_script", SCRIPT.path, SCRIPT.set_path)
    """

    def __init__(self, ctx, api_getter=None, on_ready=None, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self._api_getter = api_getter
        self.on_ready = on_ready          # 后端就绪后的回调（同步页用它刷新概况）
        self._busy = False
        self._token = 0                   # 每次启动自增，晚到的旧结果直接丢弃
        self._spawn = None                # 测试注入用

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)

        row = QHBoxLayout()
        row.setSpacing(SP_S)
        lb = QLabel("启动脚本")
        lb.setObjectName("FieldLabel")
        row.addWidget(lb)
        self.label = lb

        self.edit = QLineEdit(self._initial_text())
        self.edit.setPlaceholderText(DEFAULT_BACKEND_SCRIPT)
        self.edit.setToolTip("Drecall 的启动脚本（.bat / .cmd / .exe / .ps1）——"
                             "配好后点「启动后端」即可，不用再去双击")
        self.edit.setClearButtonEnabled(True)
        self.edit.textChanged.connect(self._on_typed)
        row.addWidget(self.edit, 1)

        self.btn_pick = QPushButton("选择…")
        self.btn_pick.setCursor(Qt.PointingHandCursor)
        self.btn_pick.setToolTip("挑一个启动脚本（一般是 Drecall 根目录的 run.bat）")
        self.btn_pick.clicked.connect(self.pick)
        row.addWidget(self.btn_pick)

        self.btn_run = QPushButton("启动后端")
        self.btn_run.setCursor(Qt.PointingHandCursor)
        self.btn_run.setToolTip("拉起后端服务，并等它就绪（会先看看是不是已经在跑）")
        self.btn_run.clicked.connect(self.start_backend)
        row.addWidget(self.btn_run)

        outer.addLayout(row)

        self.hint = QLabel("")
        self.hint.setObjectName("FieldHint")
        self.hint.setWordWrap(True)
        outer.addWidget(self.hint)

        SCRIPT.changed.connect(self._on_script_changed)
        self._refresh_hint()

    # ---------------- 初值 / 同步 ----------------
    def align_to(self, label: QLabel) -> None:
        """跟上一行的字段标签对齐宽度 —— 标签长短不一（「Drecall 地址」比
        「启动脚本」长），不撑一下两个输入框的起点就会错开。"""
        try:
            self.label.setMinimumWidth(label.sizeHint().width())
        except Exception:                                  # noqa: BLE001
            pass

    def _initial_text(self) -> str:
        cur = SCRIPT.path()
        if cur:
            return cur
        # 第一次打开：默认路径真的存在就填上（并落进共享值），
        # 不存在就留空 + 占位提示，免得界面里塞一个本机根本没有的路径
        if Path(DEFAULT_BACKEND_SCRIPT).is_file():
            SCRIPT.seed(DEFAULT_BACKEND_SCRIPT)
            return DEFAULT_BACKEND_SCRIPT
        return ""

    def _on_script_changed(self, path: str) -> None:
        if self.edit.text().strip() == (path or ""):
            return
        self.edit.blockSignals(True)
        self.edit.setText(path or "")
        self.edit.blockSignals(False)
        self._refresh_hint()

    def _on_typed(self, text: str) -> None:
        SCRIPT.set_path(text)
        self._refresh_hint()
        if self.ctx is not None and getattr(self.ctx, "prefs", None):
            self.ctx.prefs.touch()

    def _refresh_hint(self) -> None:
        if self._busy:
            return
        p = self.edit.text().strip()
        if not p:
            self._set_hint("还没配置启动脚本 —— 点「选择…」挑 Drecall 的 run.bat，"
                           "以后就能在这里一键拉起后端", "off")
        elif not Path(B.clean_path(p)).exists():
            self._set_hint(f"找不到 {B.clean_path(p)} —— 检查路径或点「选择…」重选",
                           "danger")
        elif not B.startable(p):
            self._set_hint(f"{Path(p).name} 不是能启动的脚本"
                           f"（支持 {' / '.join(sorted(B.STARTABLE_EXT))}）", "danger")
        else:
            self._set_hint(f"就绪：点「启动后端」拉起 {Path(p).name}，"
                           f"日志在它自己的窗口里", "ok")

    def _set_hint(self, text: str, tone: str = "") -> None:
        self.hint.setText(text)
        if tone in ("ok", "off", ""):
            # 这两种靠 QSS 的 tone 属性，别写死颜色
            self.hint.setStyleSheet("")
            self.hint.setProperty("tone", tone)
        else:
            self.hint.setProperty("tone", "")
            self.hint.setStyleSheet(f"color: {C[tone]};")
        try:
            self.hint.style().unpolish(self.hint)
            self.hint.style().polish(self.hint)
        except Exception:                                  # noqa: BLE001
            pass

    # ---------------- 选择 ----------------
    def pick(self):
        from PySide6.QtWidgets import QFileDialog
        cur = B.clean_path(self.edit.text())
        start_dir = str(Path(cur).parent) if cur else str(Path(DEFAULT_BACKEND_SCRIPT).parent)
        p, _f = QFileDialog.getOpenFileName(
            self, "选择 Drecall 的启动脚本", start_dir,
            "启动脚本 (*.bat *.cmd *.exe *.ps1);;所有文件 (*)")
        if p:
            self.set_script(p)

    def set_script(self, path: str) -> None:
        self.edit.setText(path or "")
        if self.ctx is not None and getattr(self.ctx, "prefs", None):
            self.ctx.prefs.touch()

    # ---------------- 启动 ----------------
    def _url(self) -> str:
        if self._api_getter is not None:
            try:
                return self._api_getter()
            except Exception:                              # noqa: BLE001
                pass
        if self.ctx is not None and hasattr(self.ctx, "api_url"):
            try:
                return self.ctx.api_url()
            except Exception:                              # noqa: BLE001
                pass
        return ""

    def start_backend(self):
        """先探活，再启动，最后等到可应答 —— 全程在工作线程里跑。"""
        if self._busy:
            return
        script = B.clean_path(self.edit.text())
        if not script:
            self._set_hint("还没配置启动脚本 —— 先点「选择…」挑一个", "danger")
            return
        if not B.startable(script):
            self._set_hint(f"启动脚本不可用：{script}", "danger")
            return

        self._token += 1
        token = self._token
        self._busy = True
        self.btn_run.setEnabled(False)
        self.btn_run.setText("启动中…")
        self._set_hint("正在检查后端是否已在运行…", "off")
        url = self._url()
        spawn = self._spawn

        def task():
            alive = B.api_ready(url, timeout=1.0) if url else False
            if alive:
                self._post(token, True, f"后端已经在运行（{url}），不用重复启动")
                return
            ok, msg = B.launch(script, spawn=spawn)
            if not ok:
                self._post(token, False, msg, failure=True)
                return
            self._post(token, None, f"已拉起 {Path(script).name}，等后端就绪…", wait=True)
            ready = B.wait_ready(url, timeout=B.WAIT_SECONDS) if url else False
            if ready:
                self._post(token, True, f"后端已就绪（{url}）")
            else:
                self._post(token, False,
                           f"等了 {int(B.WAIT_SECONDS)} 秒后端还没起来 —— "
                           f"去看启动窗口里的报错；地址填的是 {url or '（空）'}",
                           failure=True)

        threading.Thread(target=task, daemon=True).start()

    def _post(self, token: int, ok, msg: str, failure: bool = False,
              wait: bool = False) -> None:
        """把工作线程的结论送回 UI 线程（token 过期就丢）。"""
        def apply():
            if token != self._token:
                return
            if wait:
                self._set_hint(msg, "off")
                return
            self._finish(bool(ok), msg, failure)
        ui = getattr(self.ctx, "ui", None)
        if ui is not None and hasattr(ui, "post"):
            ui.post(apply)
        else:
            apply()

    def _finish(self, ok: bool, msg: str, failure: bool = False) -> None:
        self._busy = False
        self.btn_run.setEnabled(True)
        self.btn_run.setText("启动后端")
        self._set_hint(msg, "ok" if ok else ("danger" if failure else "off"))
        log = getattr(self.ctx, "log", None)
        if callable(log):
            try:
                log(msg)
            except Exception:                              # noqa: BLE001
                pass
        if ok and callable(self.on_ready):
            try:
                self.on_ready()
            except Exception:                              # noqa: BLE001
                pass
