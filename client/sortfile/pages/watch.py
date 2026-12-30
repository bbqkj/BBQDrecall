# -*- coding: utf-8 -*-
"""功能六 · 监听重命名

业务规则见 docs/SPEC-B-功能三至六.md 第五部分。

**纯轮询，没有文件系统事件**（旧版就是 for 循环 + sleep）：
  每 0.5 秒扫一次目录本层 → 只认主干为 `download` 的文件
  → 要求 mtime 已稳定 1 秒（防「还在下载中」被改名）
  → 用 uuid4().hex 改名，最多重试 10 次防撞名

为什么不用 QFileSystemWatcher：旧的 download 语义就是「落盘后变稳定」，
轮询反而更简单可靠；且 Windows 上 ReadDirectoryChangesW 对
「文件仍在写入」的语义支持不一致。
"""
from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
                               QPushButton, QVBoxLayout)

from ..core.util import open_path
from ..ui.theme import C, SP_S
from ..ui.widgets import Card, DropArea, EmptyState, HLine, ScrollPage

SCAN_INTERVAL = 0.5     # 扫描间隔（秒）
STABLE_TIME = 1.0       # 文件稳定时间（秒）
TARGET_STEM = "download"
MAX_RETRY = 10


class WatchPage(ScrollPage):
    """功能六页面。"""

    def __init__(self, ctx, parent=None):
        super().__init__("监听重命名", "盯住目录里名为 download 的新文件，落盘稳定后自动改成随机名")
        self.ctx = ctx
        self.monitor_path: Path | None = None
        self.monitoring = False
        self._thread: threading.Thread | None = None
        self.scan_interval = SCAN_INTERVAL
        self.stable_time = STABLE_TIME
        self._events: list[str] = []
        self._build()

    # ============================================================
    # 构建
    # ============================================================
    def _build(self):
        ctx = self.ctx

        c1 = Card("监听目录")
        self.drop = DropArea("把要盯住的文件夹拖到这里",
                             f"只有文件名（不含扩展名）正好是 "
                             f"“{TARGET_STEM}” 的文件会被改名。",
                             accept_dirs=True)
        self.drop.dropped.connect(self._on_drop)
        c1.body().addWidget(self.drop)

        row = QHBoxLayout()
        row.setSpacing(SP_S)
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("或选择文件夹…")
        self.path_edit.setReadOnly(True)
        row.addWidget(self.path_edit, 1)
        self.btn_pick = QPushButton("选择文件夹")
        self.btn_pick.setCursor(Qt.PointingHandCursor)
        self.btn_pick.clicked.connect(self._pick)
        row.addWidget(self.btn_pick)
        c1.body().addLayout(row)
        self.add(c1)

        c2 = Card("控制")
        crow = QHBoxLayout()
        crow.setSpacing(SP_S)
        self.btn_start = QPushButton("开始监听")
        self.btn_start.setObjectName("Primary")
        self.btn_start.setCursor(Qt.PointingHandCursor)
        self.btn_start.clicked.connect(self.start)
        crow.addWidget(self.btn_start)

        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop)
        crow.addWidget(self.btn_stop)

        self.state_lb = QLabel("● 已停止")
        self.state_lb.setObjectName("CardTitle")
        crow.addWidget(self.state_lb)

        self.cnt_lb = QLabel("已改名 0 个")
        self.cnt_lb.setObjectName("CardHint")
        crow.addWidget(self.cnt_lb)
        crow.addStretch(1)
        c2.body().addLayout(crow)

        hint = QLabel(
            f"· 每 {self.scan_interval} 秒扫一次目录**本层**（不含子文件夹）\n"
            f"· 文件改名前要求修改时间已稳定 {self.stable_time} 秒"
            f"（防止「还在下载」被改名）\n"
            f"· 新名字 = 随机 32 位十六进制 + 原扩展名"
        )
        hint.setObjectName("FieldHint")
        hint.setWordWrap(True)
        c2.body().addWidget(hint)
        self.add(c2)

        c3 = Card("改名记录")
        hl = c3.head_layout()
        hl.addStretch(1)
        self.btn_clear = QPushButton("清空")
        self.btn_clear.setObjectName("Link")
        self.btn_clear.clicked.connect(self._clear_log)
        hl.addWidget(self.btn_clear)

        self.empty = EmptyState("还没有改名记录",
                                "开始监听后，改名动作会记在这里。")
        c3.body().addWidget(self.empty)
        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("LogView")
        self.log_view.setReadOnly(True)
        self.log_view.setFixedHeight(220)
        self.log_view.hide()
        c3.body().addWidget(self.log_view)
        self.add(c3)

        ctx.prefs.bind("watch_dir",
                       lambda: str(self.monitor_path or ""),
                       lambda v: (self.path_edit.setText(str(v)),
                                  self._restore_dir(v)))

    def _restore_dir(self, v):
        p = Path(str(v))
        if p.is_dir():
            self.monitor_path = p

    # ============================================================
    # 目录
    # ============================================================
    def _pick(self):
        from PySide6.QtWidgets import QFileDialog
        p = QFileDialog.getExistingDirectory(self, "选择要监听的文件夹")
        if p:
            self._set_dir(Path(p))

    def _set_dir(self, p: Path):
        self.monitor_path = p
        self.path_edit.setText(str(p))
        self.ctx.status(f"监听目录：{p}")

    def _on_drop(self, paths: list[str]):
        for raw in paths:
            p = Path(raw)
            if p.is_dir():
                self._set_dir(p)
                return
        self.ctx.log("请拖入文件夹")

    # ============================================================
    # 启停
    # ============================================================
    def start(self):
        if self.monitoring:
            self.ctx.log("已在监听中")
            return
        if self.monitor_path is None:
            self.ctx.log("请先选择要监听的文件夹")
            return
        if not self.monitor_path.is_dir():
            self.ctx.log(f"目录不存在：{self.monitor_path}")
            return

        self.monitoring = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_pick.setEnabled(False)
        self.state_lb.setText("● 监听中")
        self.state_lb.setStyleSheet(f"color: {C['ok']};")
        self.ctx.log(f"开始监听：{self.monitor_path}")
        self.ctx.log(f"扫描间隔 {self.scan_interval}s · 稳定时间 {self.stable_time}s")
        self.ctx.log(f"仅处理文件名为 '{TARGET_STEM}' 的文件（不含扩展名）")
        self.ctx.status("监听中…")

    def stop(self):
        if not self.monitoring:
            return
        self.monitoring = False
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=3)          # 最多等 3 秒
        self._thread = None

        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.btn_pick.setEnabled(True)
        self.state_lb.setText("● 已停止")
        self.state_lb.setStyleSheet(f"color: {C['fg3']};")
        self.ctx.log("已停止监听")
        self.ctx.status("已停止")

    def shutdown(self):
        """关窗时调用，别让轮询线程活过窗口。"""
        self.monitoring = False
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=2)
        self._thread = None

    # ============================================================
    # 监听循环
    # ============================================================
    def _loop(self):
        while self.monitoring:
            try:
                self._scan()
            except Exception as e:
                self.ctx.log(f"扫描出错：{e}")
            time.sleep(self.scan_interval)

    def _scan(self):
        root = self.monitor_path
        if root is None or not root.is_dir():
            return
        try:
            entries = [e for e in root.iterdir() if e.is_file()]
        except PermissionError as e:
            self.ctx.log(f"没有权限读目录：{e}")
            return
        except OSError as e:
            self.ctx.log(f"读目录失败：{e}")
            return

        for f in entries:
            if not self.monitoring:
                return
            self._handle(f)

    def _handle(self, f: Path):
        if f.stem != TARGET_STEM:
            return
        try:
            mtime = f.stat().st_mtime
        except OSError:
            return
        if time.time() - mtime < self.stable_time:
            return          # 还在下载，等下一轮

        suffix = f.suffix
        target = None
        for _ in range(MAX_RETRY):
            cand = f.parent / f"{uuid.uuid4().hex}{suffix}"
            if not cand.exists():
                target = cand
                break
        if target is None:
            self.ctx.log(f"无法生成唯一文件名，跳过：{f.name}")
            return

        try:
            f.rename(target)
        except OSError as e:
            self.ctx.log(f"改名失败：{f.name} → {e}")
            return
        self.ctx.ui.post(lambda: self._record(f.name, target.name))

    def _record(self, old: str, new: str):
        msg = f"重命名：{old} -> {new}"
        self.ctx.log(msg)
        self._events.append(msg)
        self.log_view.show()
        self.empty.hide()
        self.log_view.appendPlainText(msg)
        sb = self.log_view.verticalScrollBar()
        sb.setValue(sb.maximum())
        self.cnt_lb.setText(f"已改名 {len(self._events)} 个")

    def _clear_log(self):
        self._events.clear()
        self.log_view.clear()
        self.log_view.hide()
        self.empty.show()
        self.cnt_lb.setText("已改名 0 个")

    # ---- 崩溃复位（CrashLog.add_resetter）----
    def reset_busy(self):
        """后台线程炸了之后复位按钮（监听中不强行停线程，只恢复界面）。"""
        try:
            self.ctx.busy.set(False)
        except Exception:
            pass
