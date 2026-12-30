# -*- coding: utf-8 -*-
"""sortFile 重构版 · 入口

运行：
    python  main.py     （控制台模式，能看到报错）
    pythonw main.py     （无控制台模式，run.bat 使用）

注意：pythonw.exe 下 sys.stdout/sys.stderr 为 None，早期异常会静默吞掉。
因此这里显式兜底：任何启动期异常都写入 sortFile_startup_error.log。
"""
from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# pythonw 下 stdout/stderr 为 None，print 会抛 AttributeError。
# 统一指向日志文件，保证任何输出都有落点、不丢失。
if sys.stderr is None or sys.stdout is None:
    try:
        _log = open(HERE / "sortFile_startup_error.log", "a", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = _log
        if sys.stderr is None:
            sys.stderr = _log
    except OSError:
        pass

from PySide6.QtCore import Qt                                # noqa: E402
from PySide6.QtWidgets import QApplication          # noqa: E402

from sortfile.app import MainWindow                  # noqa: E402
from sortfile.core.dispatch import CrashLog          # noqa: E402
from sortfile.ui.theme import qss                    # noqa: E402
from sortfile.ui import theme as TH                  # noqa: E402


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("sortFile")

    # ---- 窗口背景透明度（第三十四轮）----
    # 必须在**第一张样式表**里就带上用户上次的透明度：先按 100% 铺一遍、
    # 等 prefs.load() 再刷一遍的话，启动瞬间会看到「先实心、再变透」的跳变。
    # 这里直接读一次配置（只读一个键），随后 prefs.load() 再正式灌一遍。
    _alpha = TH.ALPHA_DEFAULT
    try:
        from sortfile.core.prefs import load_prefs
        _alpha = TH.clamp_alpha(load_prefs().get("window_alpha",
                                                 TH.ALPHA_DEFAULT))
    except Exception:                    # 配置读不出来就按 100%（不透明的老样子）
        pass
    TH.set_bg_alpha(_alpha)
    app.setStyleSheet(qss(_alpha))

    # ---- 关掉 QComboBox 的展开动画（关键，别删）----
    # Qt 6 的下拉面板用内部类 `QRollEffect` 做「卷帘」展开：它是一个
    # **独立顶层窗口**，高度从 0 逐帧涨到满高（实测 137→160→195→…→380），
    # 在裁剪 popup 的内容。用户看到的就是面板先出一个**空框**、下一帧才填满，
    # 26 项时中间帧甚至只画出 2 项 —— 这正是「下拉会闪一下」的根因。
    #
    # ⚠️ 它是 Qt 内部类，**没有任何公开 API 能单独关掉**。
    # 但Qt 提供了应用级的效果开关，这一条就是官方途径（实测设完后
    # `QRollEffect` 压根不会被创建，高度序列为空）。
    #
    # 只关 AnimateCombo，菜单/工具提示的动画保持原样，不要连坐。
    # `UI_FadeTooltip` 在 Windows 上基线本来就是 False，不受这里影响。
    try:
        app.setEffectEnabled(Qt.UI_AnimateCombo, False)
    except Exception:                    # 极老/裁剪版 Qt 缺这个枚举，忽略即可
        pass

    # ---- 启动画面：立刻显示，避免页面构造期的空白/闪烁 ----
    # 页面构造是同步的，旧版这段时间什么都不显示，用户感觉像卡住。
    # 这里先亮出加载动画，构造过程中不断喂进度，最后淡出切主窗口。
    from sortfile.ui.splash import show_splash
    splash = show_splash()

    crash = CrashLog()
    crash.install_hooks()

    splash.stage("正在初始化…", 0.05)
    win = MainWindow(crash)

    # 装配六个功能页（延迟 import，避免骨架期循环依赖）
    from sortfile.pages import build_pages, shutdown_pages

    def _page_stage(done: int, total: int, title: str) -> None:
        # 0.20 ~ 0.65 之间按页进度推进；同时抽帧让弧线继续转
        frac = 0.20 + 0.45 * (done / max(1, total))
        splash.stage(f"正在装配功能页 … {title}", frac)

    splash.stage("正在装配功能页…", 0.20)
    win.install_pages(build_pages(win, on_stage=_page_stage))

    # 外壳自己的配置键要先注册，再 load
    win.register_prefs()

    # 恢复界面配置
    splash.stage("正在恢复配置…", 0.70)
    win.prefs.load()
    tab = win.prefs.get_extra("tab")
    if isinstance(tab, int) and 0 <= tab < len(win.pages):
        win.nav.pick(tab, emit=False)
        win.switch(tab)
    else:
        win.switch(0)

    # 关窗前停掉所有后台轮询 + 最后一次落盘兜底
    def _on_quit() -> None:
        shutdown_pages()
        try:
            win.prefs.flush()
        except Exception:
            pass

    app.aboutToQuit.connect(_on_quit)

    # ---- 收尾：淡出 splash，切到主窗口 ----
    splash.stage("准备就绪", 1.0)

    # 上次崩过就提示
    note = crash.warn_last()
    if note:
        win.log(note)

    splash.finish(win)

    if os.environ.get("SF_AUTOSHOT") == "1":
        from sortfile.autoshot import run_autoshot
        run_autoshot(app, win)

    return app.exec()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # pythonw 下没有任何控制台，必须落盘，否则启动失败会完全静默
        traceback.print_exc()
        try:
            with open(HERE / "sortFile_startup_error.log", "a", encoding="utf-8") as f:
                f.write("\n===== 启动失败 =====\n")
                traceback.print_exc(file=f)
        except OSError:
            pass
        sys.exit(1)