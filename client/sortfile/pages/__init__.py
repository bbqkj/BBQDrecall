# -*- coding: utf-8 -*-
"""功能页装配。

七个页面对应侧栏的七项（第六项之后新增了「相似资源·视频」），
顺序与 app.NAV_TITLES 必须一致。

模块级 `_PAGES` 保存已构造的页面实例 —— 因为功能五的「送进功能二」
需要拿到功能二页面直接操作它（旧版也是这么做的：`nb.select(tab2)` 后
直接改控件）。这是刻意的耦合，不是疏漏。
"""
from __future__ import annotations

from PySide6.QtWidgets import QLabel, QWidget

from ..ui.widgets import Card, ScrollPage

_PAGES: list[QWidget] = []


def get_page(idx: int):
    return _PAGES[idx] if 0 <= idx < len(_PAGES) else None


def get_match_page():
    """功能二页面（功能五要往里塞比对卡）。"""
    return get_page(match_page_index())


def match_page_index() -> int:
    """「相似资源·文件夹」在页面栈里的**运行时**索引。

    ⚠️ 不要写死 1：页序会随导航分组调整（第四轮把这个页从「相似资源发现」
    （第十轮改名「相似资源排查」）挪到了「内容搜索」上面），
    写死就会跳到别的页 —— 这是「双击不跳转」的根因之一。
    这里按页面的类名查，页序怎么变都对。
    """
    for i, pg in enumerate(_PAGES):
        if type(pg).__name__ == "MatchPage":
            return i
    return 1


def page_index(cls_name: str, default: int = 0) -> int:
    """按**类名**找页面在栈里的运行时索引（页序会变，别写死数字）。"""
    for i, pg in enumerate(_PAGES):
        if type(pg).__name__ == cls_name:
            return i
    return default


def get_dupes_page():
    return get_page(page_index("DupesPage", 3))


class _Stub(ScrollPage):
    """占位页：功能尚未移植完时顶上，保证导航与切页可用。"""

    def __init__(self, title: str, desc: str, parent=None):
        super().__init__(title, desc)
        c = Card("施工中")
        lb = QLabel("这一页正在从旧版移植，稍后可用。")
        lb.setObjectName("CardHint")
        lb.setWordWrap(True)
        c.body().addWidget(lb)
        self.add(c)


def build_pages(win, on_stage=None) -> list[QWidget]:
    """构造并返回七个页面（顺序 = 导航顺序）。

    `on_stage(done, total)`：每构造完一页回调一次，用于驱动启动动画的进度
    （构造是同步的，回调里应抽帧 `processEvents()`，否则弧线会卡住）。
    """
    global _PAGES
    ctx = win.ctx

    from .dupes import DupesPage
    from .folder import FolderPage
    from .match import MatchPage
    from .search import SearchPage
    from .sync import SyncPage
    from .video import VideoPage
    from .watch import WatchPage

    makers = [
        ("整理文件夹", FolderPage),        # 0 整理文件夹
        ("相似资源·文件夹", MatchPage),      # 1 相似资源·文件夹
        ("相似资源·视频", VideoPage),        # 2 相似资源·视频（单视频查库）
        ("相似资源·全库互查", DupesPage),    # 3 相似资源·全库互查
        ("内容搜索", SearchPage),          # 4 内容搜索
        ("更新索引", SyncPage),            # 5 更新索引
        ("监听重命名", WatchPage),          # 6 监听重命名
    ]

    pages: list[QWidget] = []
    total = len(makers)
    for i, (title, cls) in enumerate(makers):
        pages.append(cls(ctx))
        if on_stage:
            on_stage(i + 1, total, title)
    _PAGES = pages

    # 崩溃复位：后台线程炸了之后，把各页的「忙」状态解开，
    # 否则按钮会永久灰着，用户只能重启（旧版每个页都注册了回调）。
    for pg in _PAGES:
        reset_fn = getattr(pg, "reset_busy", None)
        if callable(reset_fn):
            ctx.crash.add_resetter(reset_fn)

    return _PAGES


def shutdown_pages() -> None:
    """关窗前调用：停掉所有后台轮询线程。"""
    for pg in _PAGES:
        fn = getattr(pg, "shutdown", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
