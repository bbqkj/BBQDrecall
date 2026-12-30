# -*- coding: utf-8 -*-
"""应用外壳：左导航 + 页面栈 + 状态栏 + 可折叠日志区。

不承载业务；业务都在 pages/ 下，通过 `AppCtx` 拿共享对象。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QPlainTextEdit,
                               QPushButton, QSizePolicy, QSplitter,
                               QStackedWidget, QVBoxLayout, QWidget)

from .core.dispatch import CrashLog, UiQueue
from .core.prefs import PrefsStore
from .core.const import DEFAULT_API
from .ui.framewindow import FrameWindow
from .ui import theme as TH
from .ui.theme import C, FS_SMALL, SP_L, SP_M, SP_S
from .ui.titlebar import TITLEBAR_H, TitleBar
from .ui.widgets import BusyGate, SideNav, StatusBar

# 导航分组（原六个功能页 + 第二十五轮新增「相似资源·视频」）
# 第二十二轮改名（用户：「标签名歧义难以区分」）：
#   「找相似资源」   → 「相似资源·文件夹」   （页内三种模式：文件夹:全库 /
#                                            文件夹:文件夹 / 文件夹自查）
#   「相似资源排查」 → 「相似资源·全库互查」 （全库跨文件夹投票，功能五）
# 只改显示名，类名（MatchPage / DupesPage）与页面索引都不动，避免牵连跳转逻辑。
NAV_GROUPS = [
    ("", ["整理文件夹", "相似资源·文件夹", "相似资源·视频",
          "相似资源·全库互查"]),
    ("数据", ["内容搜索", "更新索引", "监听重命名"]),
]
NAV_TITLES = ["整理文件夹", "相似资源·文件夹", "相似资源·视频",
              "相似资源·全库互查", "内容搜索", "更新索引", "监听重命名"]

# Qt 的 QWIDGETSIZE_MAX（(1<<24)-1）：展开时用来解除收起态锁死的 max 高度。
# PySide6 没把这个常量导出到 Python 侧，直接写数值。
_MAX_WIDGET_H = 16777215


# ============================================================
# 标题栏快捷动作（第二十七轮）
# ============================================================
# (key, 标题栏上的文字, 说明, 实现方法名)
# 想加新动作：往这里加一行 + 在 MainWindow 里写对应的 `_act_xxx` 方法。
TITLE_ACTIONS = [
    ("index", "建立索引", "增量建立索引：只扫动过的目录，日常几秒", "_act_index"),
    ("emptybin", "清空回收站", "清空 Windows 回收站（不可撤销）", "_act_empty_bin"),
]
TITLE_ACTIONS_DEFAULT = ["index", "emptybin"]


@dataclass
class AppCtx:
    """页面共享上下文。页面从它取队列 / 配置 / 忙门禁，别自己 new。"""

    ui: UiQueue
    crash: CrashLog
    prefs: PrefsStore
    busy: BusyGate
    api_url: Callable[[], str]
    status: Callable[[str], None] = field(default=lambda _m: None)

    def log(self, msg: str) -> None:
        self.ui.log(msg)


class LogPanel(QWidget):
    """可折叠日志区（旧版底部日志区的等价物）。

    高度可拖拽：顶部有一条 5px 抓手，拖动改 view 的固定高度。
    当前高度通过 `height()` / `set_height()` 与配置联动。
    """

    MIN_H = 60
    MAX_H = 520
    DEFAULT_H = 150

    def __init__(self, on_toggle: Callable[[bool], None] | None = None,
                 on_resize: Callable[[int], None] | None = None,
                 parent=None):
        super().__init__(parent)
        self._on_toggle = on_toggle
        self._on_resize = on_resize
        self._drag_y: int | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SP_L, 0, SP_L, SP_S)
        lay.setSpacing(4)

        head = QHBoxLayout()
        head.setSpacing(SP_S)
        t = QLabel("运行日志")
        t.setObjectName("CardTitle")
        head.addWidget(t)
        head.addStretch(1)
        self.btn_clear = QPushButton("清空")
        self.btn_clear.setObjectName("Link")
        head.addWidget(self.btn_clear)
        self.btn_hide = QPushButton("收起")
        self.btn_hide.setObjectName("Link")
        head.addWidget(self.btn_hide)
        lay.addLayout(head)

        self.view = QPlainTextEdit()
        self.view.setObjectName("LogView")
        self.view.setReadOnly(True)
        self.view.setFont(QFont("Consolas", 9))
        self.view.setFixedHeight(self.DEFAULT_H)
        lay.addWidget(self.view)

        # 抓手：日志框下沿（视觉上是状态栏上方那条细线）
        self.grip = QWidget()
        self.grip.setObjectName("LogGrip")
        self.grip.setFixedHeight(5)
        self.grip.setCursor(Qt.SizeVerCursor)
        self.grip.setToolTip("拖动调整日志高度")
        self.grip.installEventFilter(self)
        lay.addWidget(self.grip)

        self.btn_clear.clicked.connect(self.view.clear)
        self.btn_hide.clicked.connect(self._hide)

    def height(self) -> int:
        return self.view.height()

    def set_height(self, h: int) -> None:
        try:
            h = int(h)
        except (TypeError, ValueError):
            return
        self.view.setFixedHeight(max(self.MIN_H, min(self.MAX_H, h)))

    def eventFilter(self, obj, ev):
        if obj is self.grip:
            et = ev.type()
            if et == ev.Type.MouseButtonPress and ev.button() == Qt.LeftButton:
                self._drag_y = int(ev.globalPosition().y())
                return True
            if et == ev.Type.MouseMove and self._drag_y is not None:
                now = int(ev.globalPosition().y())
                # 抓手向下拖 → 日志变矮
                self.set_height(self.height() - (now - self._drag_y))
                self._drag_y = now
                return True
            if et == ev.Type.MouseButtonRelease:
                if self._drag_y is not None:
                    self._drag_y = None
                    if self._on_resize:
                        self._on_resize(self.height())
                return True
        return super().eventFilter(obj, ev)

    def _hide(self) -> None:
        if self._on_toggle:
            self._on_toggle(False)

    def append(self, line: str) -> None:
        self.view.appendPlainText(line)
        sb = self.view.verticalScrollBar()
        sb.setValue(sb.maximum())


class MainWindow(FrameWindow):
    """主窗口。

    外壳：自绘标题栏 + 左导航 + 页面栈 + 状态栏 + 可折叠日志区。

    ⚠️ 为什么继承 `FrameWindow` 而不是 `QWidget`（第十三轮）
    ----------------------------------------------------
    用户要把「置顶」放进**真标题栏**（和最小化/最大化/关闭并排）。
    原生标题栏是操作系统的非客户区，PySide6 没有任何扩展点可以塞控件，
    所以只能放弃原生标题栏、自己做一条（详见 ui/framewindow.py）。

    代价是系统白送的交互要自己接：拖动 / 八向缩放 / 双击最大化 /
    Aero Snap / 系统右键菜单 / 最大化内边距。全部在 FrameWindow 里。

    保底：`SF_NATIVE_FRAME=1` 时退回原生标题栏，此时
    **不创建自绘标题栏**，置顶按钮回到内容区顶部的工具条上（见下方），
    功能不打折。
    """

    # ---- 窗口尺寸 ----
    # 只在这几个常量里定义，别再散落魔法数字。
    GEOM_DEFAULT = (1440, 920)      # 「恢复默认窗口」用的目标尺寸
    MIN_W, MIN_H = 1120, 720        # 与 setMinimumSize 一致
    GEOM_MARGIN = 16                # 判定「放得下」时给边框留的余量

    def __init__(self, crash: CrashLog, parent=None):
        super().__init__(parent)
        self.setObjectName("Root")
        self.setWindowTitle("sortFile · 资源整理工作台")
        self.setMinimumSize(self.MIN_W, self.MIN_H)
        self.resize(*self.GEOM_DEFAULT)

        self.crash = crash
        self.ui = UiQueue(self)
        self.prefs = PrefsStore(self)
        self.busy = BusyGate()

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- 自绘标题栏（第十三轮）----
        # 只在无边框模式下创建。原生模式下如果也建一条，
        # 就会「系统标题栏 + 自绘标题栏」两条叠着，很丑。
        self.titlebar = None
        self.topbar = None
        # 标题栏动作（第二十七轮）：默认显示「建立索引 / 清空回收站」，
        # 之后 prefs.load() 会用磁盘上的配置覆盖它。
        self._title_actions: list[str] = list(TITLE_ACTIONS_DEFAULT)
        if self.is_frameless:
            self.titlebar = TitleBar("sortFile", "资源整理工作台")
            self.titlebar.topmost_toggled.connect(self._on_topmost_toggled)
            self.titlebar.settings_clicked.connect(self.open_title_settings)
            self.titlebar.alpha_changed.connect(self.set_window_alpha)
            self.titlebar.collapse_clicked.connect(self.toggle_collapse)
            # 滑块先对齐「当前真正生效的值」（main.py 启动时已按配置刷过一次样式表）
            self.titlebar.set_alpha(TH.bg_alpha())
            # 动作按钮在 install_pages 之后再加（要先有页面实例才能点）
            self.install_frame(self.titlebar)      # 建立双向引用
            root.addWidget(self.titlebar)

            # 置顶按钮在标题栏里（用户第十三轮要求）
            self.btn_topmost = self.titlebar.btn_pin
        else:
            # ---- 原生标题栏退路：置顶按钮放回内容区顶部的工具条 ----
            # 这条工具条是第十二轮的产物（原生标题栏塞不进控件的临时方案），
            # 现在有了自绘标题栏，正常情况下不该再出现。
            self.topbar = QWidget()
            self.topbar.setObjectName("TopBar")
            tb = QHBoxLayout(self.topbar)
            tb.setContentsMargins(SP_L, SP_S, SP_L, SP_S)
            tb.setSpacing(SP_S)

            self.btn_topmost = QPushButton("置顶")
            self.btn_topmost.setObjectName("PinBtn")
            self.btn_topmost.setCheckable(True)
            self.btn_topmost.setCursor(Qt.PointingHandCursor)
            self.btn_topmost.setToolTip(
                "把窗口固定在最上层，不被其他窗口盖住。\n"
                "状态会记住，下次启动仍生效。")
            self.btn_topmost.toggled.connect(self._on_topmost_toggled)
            tb.addWidget(self.btn_topmost)

            self.lbl_title = QLabel("sortFile · 资源整理工作台")
            self.lbl_title.setObjectName("TopBarTitle")
            tb.addWidget(self.lbl_title)
            tb.addStretch(1)
            root.addWidget(self.topbar)

        mid = QHBoxLayout()
        mid.setContentsMargins(0, 0, 0, 0)
        mid.setSpacing(0)

        self.nav = SideNav(NAV_GROUPS,
                           brand="sortFile", sub="资源整理工作台")
        self.nav.picked.connect(self.switch)
        mid.addWidget(self.nav)

        self.stack = QStackedWidget()
        mid.addWidget(self.stack, 1)
        root.addLayout(mid, 1)

        # 日志区 + 显示按钮
        self.log_panel = LogPanel(on_toggle=self.set_log_shown,
                                  on_resize=self._on_log_resized)
        root.addWidget(self.log_panel)
        self.ui.logged.connect(self.log_panel.append)

        self.log_show_btn = QPushButton("显示日志")
        self.log_show_btn.setObjectName("Link")
        self.log_show_btn.clicked.connect(lambda: self.set_log_shown(True))
        self.log_show_btn.hide()
        root.addWidget(self.log_show_btn)

        self.status = StatusBar()
        root.addWidget(self.status)

        # 崩溃记录绑到界面
        crash.bind_ui(self.ui.log)

        # 上下文（页面构造时注入）
        self.ctx = AppCtx(
            ui=self.ui, crash=crash, prefs=self.prefs, busy=self.busy,
            api_url=self.api_url, status=self.set_status)

        self.pages: list[QWidget] = []
        self._log_shown = True

        # 收起 / 展开（第三十五轮）：只放在内存里，不写进配置。
        # 启动时永远是展开的 —— 否则一打开只剩一条标题栏，会以为程序坏了；
        # 也避免 load 期间 resize 造成「一打开就变大变小」（第三十二轮的坑）。
        self._collapsed = False
        self._expanded_h: int | None = None
        self._expanded_log_h: int | None = None

    # ---- 页面装配（在 build 里做，保证 ctx 已就绪）----
    def install_pages(self, pages: list[QWidget]) -> None:
        self.pages = pages
        for pg in pages:
            self.stack.addWidget(pg)
        self._build_title_actions()

    # ---- 标题栏快捷动作（第二十七轮）----
    def _page_of(self, cls_name: str):
        """按类名找页面实例（页序会变，别用下标）。"""
        for pg in (self.pages or []):
            if type(pg).__name__ == cls_name:
                return pg
        return None

    def _build_title_actions(self) -> None:
        """把注册表里的动作挂到标题栏上（按钮默认隐藏，由配置决定显示哪些）。"""
        if self.titlebar is None:
            return
        self.titlebar.add_action_map([
            (key, text, tip, getattr(self, meth, None))
            for key, text, tip, meth in TITLE_ACTIONS
        ])
        self._apply_title_actions(self._title_actions)

    def _apply_title_actions(self, keys) -> None:
        """应用「显示哪些动作」——既是 prefs 的 setter，也是设置对话框的出口。"""
        known = [k for k, _t, _d, _m in TITLE_ACTIONS]
        if isinstance(keys, str):
            keys = [keys]
        picked = [k for k in known if k in set(keys or ())]
        self._title_actions = picked
        if self.titlebar is not None:
            self.titlebar.set_actions(picked)
        # 一个都没选时，齿轮至少还在，用户找得到入口
        try:
            self.prefs.touch()
        except Exception:
            pass

    def open_title_settings(self) -> None:
        from .ui.dlg_title_actions import TitleActionsDialog
        dlg = TitleActionsDialog(
            self,
            available=[(k, t, d) for k, t, d, _m in TITLE_ACTIONS],
            current=self._title_actions,
            default_size=self.default_geom(),
        )
        # 按钮点了就立刻生效（不等「确定」），所以用信号而不是返回值
        dlg.reset_window.connect(self.reset_window_geometry)
        if dlg.exec() != TitleActionsDialog.Accepted:
            return
        self._apply_title_actions(dlg.chosen())
        picked = "、".join(t for k, t, _d, _m in TITLE_ACTIONS
                           if k in self._title_actions) or "（无）"
        try:
            self.ctx.log(f"标题栏按钮已更新：{picked}")
        except Exception:
            pass

    def _act_index(self) -> None:
        """建立索引（增量）。不弹确认 —— 这是日常动作，弹窗反而烦。"""
        pg = self._page_of("SyncPage")
        if pg is None:
            return
        try:
            pg.start(False)
        except Exception as e:                               # noqa: BLE001
            try:
                self.ctx.log(f"建立索引失败：{e}")
            except Exception:
                pass

    def _act_empty_bin(self) -> None:
        """清空回收站（页面里自带确认框，这里只转调）。"""
        pg = self._page_of("FolderPage")
        if pg is None:
            return
        try:
            pg.empty_recycle_bin()
        except Exception as e:                               # noqa: BLE001
            try:
                self.ctx.log(f"清空回收站失败：{e}")
            except Exception:
                pass

    # ---- 配置联动 ----
    def register_prefs(self) -> None:
        """把外壳自己的状态注册进配置表（页面各自的键在页面里注册）。

        必须在 `prefs.load()` 之前调用。
        """
        # 标题栏动作（第二十七轮）：存 key 列表，读回来就直接应用到标题栏
        self.prefs.bind("title_actions",
                        lambda: list(self._title_actions),
                        self._apply_title_actions)
        self.prefs.bind("log_h", self._log_h_state,
                        self.log_panel.set_height)
        self.prefs.bind("log_shown",
                        lambda: bool(self._log_shown),
                        self.set_log_shown)
        self.prefs.bind("topmost",
                        lambda: bool(self.windowFlags() & Qt.WindowStaysOnTopHint),
                        lambda v: (self.set_topmost(v),
                                   self._sync_topmost_btn()))
        self.prefs.bind("geom", self._geom_state, self._restore_geom)
        # 窗口背景透明度（第三十四轮）：恢复时不回写，否则 load 期间
        # 每次 touch 都把还没灌完的键当成用户改动
        self.prefs.bind("window_alpha", self.window_alpha,
                        lambda v: self.set_window_alpha(v, save=False))

    # ---------------- 窗口尺寸 ----------------
    def _avail_rect(self):
        """当前窗口所在屏幕的**可用区域**（已扣掉任务栏）。取不到返回 None。"""
        scr = None
        try:
            scr = self.screen()
        except Exception:                                    # noqa: BLE001
            scr = None
        if scr is None:
            try:
                from PySide6.QtWidgets import QApplication
                scr = QApplication.primaryScreen()
            except Exception:                                # noqa: BLE001
                scr = None
        try:
            return scr.availableGeometry() if scr is not None else None
        except Exception:                                    # noqa: BLE001
            return None

    def default_geom(self) -> tuple:
        """默认窗口尺寸；屏幕比默认值还小时按屏幕缩，保证一定放得下。"""
        w, h = self.GEOM_DEFAULT
        a = self._avail_rect()
        if a is not None:
            w = min(w, max(self.MIN_W, a.width() - self.GEOM_MARGIN))
            h = min(h, max(self.MIN_H, a.height() - self.GEOM_MARGIN))
        return int(w), int(h)

    def reset_window_geometry(self, save: bool = True) -> None:
        """恢复默认窗口大小并居中 —— 只由设置里的按钮（以及测试）调用。

        ⚠️ 它**不是**启动时的自动兜底：第三十一轮曾让 `_restore_geom` 在「放不下」
        时自动调它，结果多屏/虚拟显示器下误判，窗口一打开就 resize + move，
        用户看到的是「变大变小」。现在只剩手动这一条路。
        """
        w, h = self.default_geom()
        self.resize(w, h)
        a = self._avail_rect()
        if a is not None:
            self.move(a.center().x() - w // 2, a.center().y() - h // 2)
        try:
            self.ctx.log(f"窗口已恢复为默认大小 {w} × {h}")
        except Exception:                                    # noqa: BLE001
            pass
        if save:
            self._persist_geom()

    def _persist_geom(self) -> None:
        """把当前窗口尺寸立刻写回配置（`load()` 跑完之后才真正落盘）。"""
        try:
            self.prefs.touch()
            self.prefs.flush()
        except Exception:                                    # noqa: BLE001
            pass

    def _geom_state(self) -> list:
        """落盘用的窗口尺寸 —— **只夹上限，绝不改动窗口本身**。

        为什么要夹在「写」这一侧：存进去的值下次启动会原样还原，一旦它比屏幕
        可用区还高，窗口底边就跑到屏幕外、鼠标抓不到，高度再也改不回来
        （第三十一轮的坑）。夹在写的时候，屏幕上一点变化都没有，只保证存下去
        的值永远放得下。

        ⚠️ 不要在还原那一侧做「发现放不下就 resize + 居中」——多屏 / 投影 /
        虚拟显示器下 `self.screen()` 会指到另一块屏，判定「放不下」后窗口当场
        被 resize 并 move，用户看到的就是「一打开就变大变小」（第三十二轮删掉）。
        """
        w = int(self.width())
        # 收起时窗口只有标题栏高（38px）。落盘必须用收起前的高度，
        # 否则下次启动 `_restore_geom` 会把这个脏值当非法尺寸丢掉，
        # 用户展开前的窗口大小就永久丢了。
        h = (int(self._expanded_h) if self._collapsed and self._expanded_h
             else int(self.height()))
        a = self._avail_rect()
        if a is not None:
            w = min(w, max(self.MIN_W, a.width()))
            h = min(h, max(self.MIN_H, a.height()))
        return [w, h]

    def _restore_geom(self, v) -> None:
        """把上次关窗时的尺寸还原回去 —— **只还原，不修正、不挪位置**。

        第三十二轮把原来的「放不下就自动回默认并居中 + 延时写盘」整段删掉了：
        那个自动修正会在多屏 / 虚拟显示器 / 切换缩放时误判，把窗口 resize + move，
        用户看到的就是「打开时变大变小」。现在只做两件事：
          · 值太小（< 最小尺寸）当作脏数据忽略；
          · 其余原样 `resize`，一个像素都不多改。
        真被撑坏了，用设置里的「恢复默认窗口大小」手动兜底。
        """
        try:
            w, h = int(v[0]), int(v[1])
        except (TypeError, IndexError, ValueError):
            return
        if w < self.MIN_W or h < self.MIN_H:
            return
        self.resize(w, h)

    def _on_log_resized(self, _h: int) -> None:
        self.prefs.touch()

    def set_topmost(self, on: bool) -> None:
        """置顶开关。改 windowFlags 会让窗口隐藏，需要重新 show。

        ⚠️ 必须用 `setWindowFlag()` 只翻转「置顶」这一位，绝不能
        `setWindowFlags(flags | hint)` 整体覆盖 —— 在窗口尚未 show 时
        `windowFlags()` 的快照不含 `WindowCloseButtonHint`，整体覆盖会把
        关闭按钮丢掉，标题栏右上角 × 变灰不可点（旧版就是这个坑）。

        第十三轮补充：无边框模式下关闭按钮是**自绘**的，不再依赖
        `WindowCloseButtonHint`，所以那条保险跳过（设了也没意义，
        反而每次置顶都白白抖一次 flag）。
        """
        on = bool(on)
        before = bool(self.windowFlags() & Qt.WindowStaysOnTopHint)
        if on == before:
            return
        visible = self.isVisible()
        # setWindowFlag 只改这一位，其余 flag（含关闭按钮）原样保留
        self.setWindowFlag(Qt.WindowStaysOnTopHint, on)
        if not self.is_frameless:
            # 原生标题栏：显式确保关闭按钮在（旧坑的保险）
            self.setWindowFlag(Qt.WindowCloseButtonHint, True)
        if visible:
            self.show()
        # 无边框窗口重新 show 后要重新拿 windowHandle 才能拖动/缩放
        self.sync_max_btn()

    def _on_topmost_toggled(self, on: bool) -> None:
        """置顶按钮 → 真正的置顶切换。

        两种外壳模式都接这里（无边框=标题栏图钉，原生=工具条文字按钮），
        所以置顶的**唯一入口**是这个方法，不会出现两套逻辑打架。

        ⚠️ 用 blockSignals 断开回环：`set_topmost` 内部会 `show()`
        让窗口重建，若让它顺带把按钮状态又写回去，就成了信号乒乓。
        而且 prefs 那侧也 bind 了 topmost，三处互相触发很容易变成
        「点了没反应」或无限递归。
        """
        self.set_topmost(bool(on))
        self._sync_topmost_btn()
        self.prefs.touch()

    def _sync_topmost_btn(self) -> None:
        """按钮勾选态 ← 窗口真实 flag（唯一的真相来源）。

        两种外壳模式共用：无边框时是真标题栏上的图钉按钮，
        原生退路时是内容区工具条上的文字按钮。
        """
        real = bool(self.windowFlags() & Qt.WindowStaysOnTopHint)
        btn = getattr(self, "btn_topmost", None)
        if btn is None:
            return
        btn.blockSignals(True)
        btn.setChecked(real)
        btn.blockSignals(False)
        if self.titlebar is not None:
            # 标题栏按钮是自绘的，不用改文字；tooltip 由 titlebar 自己维护
            self.titlebar.sync_topmost(real)
        else:
            # 原生退路：文字按钮，置顶时改成「已置顶」+ 重刷样式
            btn.setText("已置顶" if real else "置顶")
            try:
                btn.style().unpolish(btn)
                btn.style().polish(btn)
            except Exception:
                pass

    def toggle_topmost(self) -> None:
        self.set_topmost(not (self.windowFlags() & Qt.WindowStaysOnTopHint))
        self.prefs.touch()

    # ---------------- 收起 / 展开（第三十五轮）----------------
    def is_collapsed(self) -> bool:
        """窗口是否处于「只剩标题栏」形态。"""
        return bool(self._collapsed)

    def toggle_collapse(self) -> None:
        """标题栏按钮 / 外部调用的统一入口。"""
        self.set_collapsed(not self._collapsed)

    def set_collapsed(self, on: bool) -> None:
        """收起内容（只留标题栏）或展开回原来的窗口大小。

        关键约束：
          · 只放开下限**没用**：真机上 QLayout 会在事件循环里把窗口撑回
            381px（标题栏 38 + 隐藏内容区仍占的 343）。必须 `setFixedHeight`
            把 min/max 同时锁到 38，任何布局/原生的撑高都会被夹住。
          · 展开时先解除 maximum 再 resize，最后才抬回 minimum —— 顺序错了
            会先被 38 的 max 夹住，或者先撑到 720 再缩回去（肉眼可见地跳）。
          · 收起前的高度记在内存里，落盘侧（`_geom_state` / `_log_h_state`）
            用记忆值代替当前值，绝不把 38px 写进 `geom`。
          · 不写 `prefs`：启动永远展开，状态不跨会话。
        """
        on = bool(on)
        if on == self._collapsed:
            return
        if on:
            # 最大化状态下 resize 无效，先还原；Qt 会带回-normal 前的尺寸
            if self.isMaximized():
                self.showNormal()
            self._expanded_h = int(self.height())
            self._expanded_log_h = int(self.log_panel.height())
            w = int(self.width())

            # 隐藏内容区。nav / stack 是并列的两个 widget，单独隐藏它们
            # 不必动布局层级（很多测试按 parentWidget() 找卡片，别改结构）。
            self.nav.hide()
            self.stack.hide()
            self.log_panel.hide()
            self.log_show_btn.hide()
            self.status.hide()

            # 锁死高度：只 setMinimumHeight(0) 不够，真机布局会把窗口撑回
            # 381px（38 + 隐藏内容区仍占的 343）。min=max=38 后任何撑高都无效。
            self.setFixedHeight(TITLEBAR_H)
            self.resize(w, TITLEBAR_H)
        else:
            h = int(self._expanded_h or self.GEOM_DEFAULT[1])
            h = max(h, self.MIN_H)
            w = int(self.width())
            # ① 先解除 38 的 max（不然后面 resize 会被立刻夹回去）
            self.setMaximumHeight(_MAX_WIDGET_H)
            # ② 再 resize 到目标高度
            self.resize(w, h)
            # ③ 最后抬回 720 的下限（放前面会把 38px 先撑到 720，闪一下）
            self.setMinimumHeight(self.MIN_H)

            self.nav.show()
            self.stack.show()
            self.log_panel.setVisible(bool(self._log_shown))
            self.log_show_btn.setVisible(not bool(self._log_shown))
            self.status.show()
            self._expanded_h = None
            self._expanded_log_h = None

        self._collapsed = on
        if self.titlebar is not None:
            self.titlebar.sync_collapse(on)
        try:
            self.ctx.log("窗口已收起，只留标题栏（点标题栏上的 ⌄ 展开）" if on
                         else "窗口已展开")
        except Exception:                                    # noqa: BLE001
            pass

    def _log_h_state(self) -> int:
        """收起时 `log_panel.height()` 不可信，用收起前的高度落盘。"""
        if self._collapsed and self._expanded_log_h:
            return int(self._expanded_log_h)
        return int(self.log_panel.height())

    # ---------------- 窗口背景透明度（第三十四轮）----------------
    def window_alpha(self) -> int:
        """当前窗口背景透明度百分比（30~100，唯一真相在 theme）。"""
        return int(TH.bg_alpha())

    def set_window_alpha(self, pct, save: bool = True) -> int:
        """标题栏滑块 / 配置恢复的**唯一出口**。

        只重刷全局样式表（衬底色按比例降 alpha），不碰任何控件尺寸、
        不重建窗口 —— 拖动过程中窗口不会跳、不会闪。
        """
        p = TH.clamp_alpha(pct)
        if p != TH.bg_alpha():
            TH.apply_alpha(p)
        if self.titlebar is not None:
            self.titlebar.set_alpha(p, emit=False)
        if save:
            self.prefs.touch()
        return p

    def api_url(self) -> str:
        """当前 Drecall 地址。页面里凡是 api_var 的读取都走这里。"""
        v = getattr(self, "api_var_holder", None)
        if v:
            try:
                return (v.text().strip() or DEFAULT_API)
            except RuntimeError:
                pass
        return DEFAULT_API

    def set_api_holder(self, line_edit) -> None:
        self.api_var_holder = line_edit

    def set_status(self, text: str) -> None:
        self.status.set_text(text)
        # 自绘标题栏右侧的状态标签也跟着走（参考图里「ffmpeg 就绪」那个位置）
        if self.titlebar is not None:
            try:
                self.titlebar.set_status(text)
            except Exception:
                pass

    def switch(self, i: int) -> None:
        if 0 <= i < self.stack.count():
            self.stack.setCurrentIndex(i)
            self.nav.pick(i, emit=False)     # 页序可能被外部改过，同步导航高亮
            self.status.set_text(f"当前：{NAV_TITLES[i]}")
            self.prefs.set_extra("tab", i)
            self.prefs.touch()

    def showEvent(self, ev) -> None:
        """首次显示时把置顶按钮对齐到窗口真实状态。

        prefs 的 bind 在 `load()` 时已经调过一次 set_topmost，
        但那时窗口还没 show；`show()` 可能带来 flag 变化，
        所以这里再对一次 —— 按钮勾选态的唯一真相是 windowFlags。
        """
        super().showEvent(ev)
        try:
            self._sync_topmost_btn()
            self.sync_max_btn()
            if self.titlebar is not None:
                self.titlebar.set_tooltip_window_title(self.windowTitle())
        except Exception:
            pass

    def set_log_shown(self, on: bool) -> None:
        on = bool(on)
        self._log_shown = on
        self.log_panel.setVisible(on)
        self.log_show_btn.setVisible(not on)
        self.prefs.set_extra("log_shown", on)

    def log(self, msg: str) -> None:
        self.ui.log(msg)

    def closeEvent(self, ev) -> None:
        """关窗兜底落盘（aboutToQuit 不一定能拿到窗口对象）。"""
        try:
            self.prefs.set_extra("tab", self.stack.currentIndex())
            self.prefs.set_extra("log_shown", bool(self._log_shown))
            self.prefs.set_extra("log_h", self._log_h_state())
            self.prefs.set_extra(
                "topmost",
                bool(self.windowFlags() & Qt.WindowStaysOnTopHint))
            self.prefs.flush()
        except Exception:
            pass
        super().closeEvent(ev)
