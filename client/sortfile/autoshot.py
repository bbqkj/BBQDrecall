# -*- coding: utf-8 -*-
"""自动截图：SF_AUTOSHOT=1 时逐个切页并保存 PNG，用于回归验收。

只在开发时用，不参与业务。
"""
from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import QTimer

from .core.const import ROOT


def _out_dir() -> Path:
    d = Path(os.environ.get("SF_AUTOSHOT_DIR", str(ROOT / "shots")))
    d.mkdir(parents=True, exist_ok=True)
    return d


def run_autoshot(app, win) -> None:
    """排队：等界面画完 → 每页截图 → 退出。"""
    out = _out_dir()
    n = win.stack.count()
    step = {"i": 0}

    def shot():
        i = step["i"]
        if i >= n:
            QTimer.singleShot(300, app.quit)
            return
        win.switch(i)
        win.nav.pick(i, emit=False)
        QTimer.singleShot(700, lambda: _grab(win, out, i))

    def _grab(w, d: Path, i: int):
        pm = w.grab()
        f = d / f"page{i}_{i}.png"
        pm.save(str(f))
        print(f"[autoshot] {f}")
        step["i"] = i + 1
        QTimer.singleShot(250, shot)

    QTimer.singleShot(1200, shot)
