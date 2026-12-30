# -*- coding: utf-8 -*-
"""界面配置持久化。

旧版用 tk 变量 + trace 自动落盘。新版改成显式注册：
每个受管控件注册 (get, set) 一对回调，改动时调 `flush()` 统一写盘。
"""
from __future__ import annotations

import json
from typing import Any, Callable

from PySide6.QtCore import QObject, QTimer

from .const import PREFS_PATH


def load_prefs() -> dict:
    try:
        with open(PREFS_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_prefs(d: dict) -> None:
    try:
        with open(PREFS_PATH, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
    except OSError as e:
        print(f"保存配置失败：{e}", file=__import__("sys").stderr)


# 触发自动落盘的信号：任何受管控件改动后调 touch()，攒 400ms 合并写一次盘。
FLUSH_DEBOUNCE_MS = 400


class PrefsStore(QObject):
    """受管键 → (取值函数, 赋值函数)。

    用法：
        store = PrefsStore()
        store.bind("match_limit", lambda: self.spin.value(), self.spin.setValue)
        store.watch(self.spin.valueChanged)   # 自动触发落盘（可选）
        store.load()          # 启动时灌一次
        store.touch()         # 任何改动后调；攒批落盘
        store.flush()         # 立即落盘（关窗兜底）
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._getters: dict[str, Callable[[], Any]] = {}
        self._setters: dict[str, Callable[[Any], None]] = {}
        self._extra: dict[str, Any] = {}   # 不走控件的键（tab / log_h 之类）
        self._migrations: list[Callable[[dict], None]] = []   # 老键 → 新键
        self._loaded = False               # 未 load 前不落盘，避免用空值覆盖磁盘
        self._dirty = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(FLUSH_DEBOUNCE_MS)
        self._timer.timeout.connect(self.flush)

    def bind(self, key: str, getter: Callable[[], Any],
             setter: Callable[[Any], None]) -> None:
        self._getters[key] = getter
        self._setters[key] = setter

    def watch(self, *signals) -> None:
        """把控件信号接到攒批落盘上。信号参数会被忽略。"""
        for sig in signals:
            if sig is not None:
                sig.connect(lambda *_: self.touch())

    def set_extra(self, key: str, value: Any) -> None:
        self._extra[key] = value

    def touch(self) -> None:
        """标记脏数据；拖拽/打字期间只重置定时器，停手 400ms 后落一次盘。"""
        if not self._loaded:
            return
        self._dirty = True
        self._timer.start()

    def get_extra(self, key: str, default: Any = None) -> Any:
        return self._extra.get(key, default)

    def load(self) -> dict:
        """从磁盘读回并灌进控件。返回原始 dict（调用方可做副作用）。"""
        prefs = load_prefs()
        for k, setter in self._setters.items():
            if k in prefs:
                try:
                    setter(prefs[k])
                except (TypeError, ValueError) as e:
                    print(f"恢复配置 {k} 失败：{e}")
        self._extra.update({k: prefs[k] for k in
                            ("tab", "log_h", "log_shown", "topmost")
                            if k in prefs})
        # 老键 → 新键的迁移，必须排在 setter 之后（控件已经有了初值）
        for fn in self._migrations:
            try:
                fn(prefs)
            except Exception:                                # noqa: BLE001
                pass
        self._loaded = True
        return prefs

    def add_migration(self, fn) -> None:
        """注册一条「老配置 → 新配置」迁移。`fn(原始dict)` 在 `load()` 末尾调用。

        为什么要有：控件一旦改成语义更复杂的形式（比如单个勾选框 → 三选一），
        老键就没地方读了；在 load 末尾拿原始 dict 看一眼，能把老用户的设置接过来，
        不用让他们重新点一遍。
        """
        self._migrations.append(fn)

    def snapshot(self) -> dict:
        d: dict[str, Any] = {}
        for k, getter in self._getters.items():
            try:
                d[k] = getter()
            except Exception:
                pass
        d.update(self._extra)
        return d

    def flush(self) -> None:
        """立即写盘。未 load 过则跳过，防止空配置覆盖用户磁盘上的配置。"""
        if not self._loaded:
            return
        self._timer.stop()
        self._dirty = False
        save_prefs(self.snapshot())
