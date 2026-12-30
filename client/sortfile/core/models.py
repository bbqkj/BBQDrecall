# -*- coding: utf-8 -*-
"""业务数据模型。

全是轻量 dataclass —— 不含 Qt 依赖，方便后台线程里构造、跨线程搬运。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


# ============================================================
# 功能一 · 整理文件夹
# ============================================================
@dataclass
class FolderFile:
    """待整理列表里的一行。"""

    kind: str            # "image" / "video" / "other"
    name: str
    size: int = 0
    mtime: float = 0.0


@dataclass
class OpStep:
    """一次改名/移动记录，用于一键还原。

    old / new 都是绝对路径。还原时逆序执行 new -> old。
    """

    old: str
    new: str
    kind: str = "move"        # "move"（移出到父目录）/ "rename"（原地改名）
    ts: float = 0.0


@dataclass
class OpsRecord:
    """落盘的 sortFile_last.json 结构。"""

    folder: str = ""
    steps: list[OpStep] = field(default_factory=list)
    created: float = 0.0

    def to_json(self) -> dict:
        return {
            "folder": self.folder,
            "created": self.created,
            "steps": [
                {"old": s.old, "new": s.new, "kind": s.kind, "ts": s.ts}
                for s in self.steps
            ],
        }

    @classmethod
    def from_json(cls, d: dict) -> "OpsRecord":
        steps = []
        for s in d.get("steps") or []:
            try:
                steps.append(OpStep(old=str(s["old"]), new=str(s["new"]),
                                    kind=str(s.get("kind", "move")),
                                    ts=float(s.get("ts", 0.0))))
            except (KeyError, TypeError, ValueError):
                continue
        return cls(folder=str(d.get("folder", "")), steps=steps,
                   created=float(d.get("created", 0.0)))


# ============================================================
# 功能二 · 找相似资源
# ============================================================
@dataclass
class Evidence:
    """功能二的一条相似证据：一对（查询图 → 命中图）。"""

    fid: str = ""             # 命中侧 frame id
    path: str = ""            # 命中侧路径
    query_fid: str = ""       # 查询侧 frame id
    query_path: str = ""      # 查询侧路径
    name: str = ""            # 命中侧显示名
    query: str = ""           # 查询侧显示名
    kind: str = "image"       # 命中侧类型
    query_kind: str = "image"   # 查询侧类型
    score: float = 0.0
    # 两侧时长（秒，后端 files.dur 直接给；图片/没索引的文件是 0）。
    # 界面「状态」列拿它做左右时长对比 —— 时长不同 = 基本不是同一个视频。
    query_dur: float = 0.0
    dur: float = 0.0
    thumb: object = None      # 预留：QPixmap，一般不在这里放


@dataclass
class Candidate:
    """功能二明细行：一张图或一个视频切片的候选。"""

    fid: str = ""
    path: str = ""
    kind: str = "image"       # "image" / "video"
    score: float = 0.0
    duration: float = 0.0
    size: int = 0
    mtime: float = 0.0
    thumb: object = None
    evid: list[Evidence] = field(default_factory=list)
    marked_del: bool = False


@dataclass
class MatchGroup:
    """功能二的一个相似组（卡片）。

    `items` 是正向明细，`rev` 是反向明细 —— 后端一次给全，
    勾「对调比较方向」时只换数据不重新请求。
    """

    gid: str = ""             # 组 id（= 后端 dir）
    title: str = ""
    folder: str = ""
    kind: str = "image"
    score: float = 0.0
    head_thumb: object = None
    head_path: str = ""
    head_fid: str = ""
    head_duration: float = 0.0
    # 顶层卡片行是否画封面。默认 False —— 功能二的候选是**文件夹**，
    # 拿某个文件的帧当封面会误导；「相似资源·视频」的候选是视频，才有封面可言。
    head_show: bool = False
    items: list[Evidence] = field(default_factory=list)
    rev: list[Evidence] = field(default_factory=list)
    total: int = 0
    q_max: int = 0
    loaded: bool = False      # 明细是否已展开加载
    loading: bool = False
    thr: float = 0.0          # 当前阈值（降阈值加载更多用）
    thr_base: float | None = None
    dur_done: bool = False    # 时长优先趟是否跑过
    dur_busy: bool = False
    del_fwd: bool = False     # 正向已整体置灰
    del_rev: bool = False
    dur_same: int = 0

    # ---- 分页 / 加载更多状态（对应旧版 card["more"][side]）----
    shown: int = 0            # 当前已建出多少明细行（分页游标）
    total_hint: int = 0       # 后端说的这一份共多少行（total_rev/total）
    truncated: bool = False   # 是否撞过 max_pairs 截断
    floor: bool = False       # 是否已降到地板
    more_busy: bool = False   # 加载更多请求在途
    dur_missing: int = 0      # 这一份里还有几个文件时长未知
    dur_skipped: bool = False # 用户点过「跳过时长优先」
    dur_showing: bool = False # 当前显示的是「时长优先」那一份
    # 顶层行「状态」列的文本覆盖（空 = 用默认的「N 项」）。
    # 功能二不用它；「相似资源·视频」拿它显示「覆盖率 56% · 67/120 帧」。
    sub: str = ""
    _side: str = "fwd"        # 当前操作的方向（fwd=源→目标 rev=目标→源）

    def remain_of(self, side: str) -> int:
        """指定方向还有多少行没显示。"""
        lst = self.rev if side == "rev" else self.items
        return max(0, len(lst) - self.shown)

    @property
    def remain(self) -> int:
        """这一份明细还有多少行没显示出来。"""
        return self.remain_of(self._side)

    @property
    def count(self) -> int:
        return self.total or len(self.items)

    def evs(self, swap: bool = False) -> list[Evidence]:
        """当前该看哪一份明细。"""
        return self.rev if swap else self.items


# ---- 兼容旧命名 ----
Card2 = MatchGroup


def _f(v) -> float:
    try:
        return float(v or 0.0)
    except (TypeError, ValueError):
        return 0.0


def mk_ev(d: dict) -> Evidence:
    """后端 evidence dict → Evidence。字段名保持后端原名。"""
    return Evidence(
        fid=str(d.get("frame_id") or ""),
        path=str(d.get("path") or ""),
        query_fid=str(d.get("query_frame_id") or ""),
        query_path=str(d.get("query_path") or ""),
        name=str(d.get("name") or ""),
        query=str(d.get("query") or ""),
        kind=str(d.get("kind") or "image"),
        query_kind=str(d.get("query_kind") or "image"),
        score=float(d.get("score") or 0.0),
        # query_dur / dur 是后端 `_pair_dict` 给的秒数（files.dur），可能没有
        query_dur=_f(d.get("query_dur")),
        dur=_f(d.get("dur")),
    )


def mk_group(d: dict) -> MatchGroup:
    """后端 candidate dict → MatchGroup。"""
    folder = str(d.get("dir") or "")
    g = MatchGroup(
        gid=folder,
        folder=folder,
        title=str(d.get("name") or Path(folder).name or folder),
        score=float(d.get("best") or 0.0),
        items=[mk_ev(e) for e in (d.get("evidence") or [])],
        rev=[mk_ev(e) for e in (d.get("evidence_rev") or [])],
        total=int(d.get("total_hits") or 0),
        q_max=int(d.get("q_max") or 0),
        thr=float(d.get("min_score") or 0.0),
    )
    if g.items:
        g.head_fid = g.items[0].fid
        g.head_path = g.items[0].path
    if g.total <= 0:
        g.total = len(g.items)
    return g


# ============================================================
# 功能三 · 内容搜索
# ============================================================
@dataclass
class Hit:
    """一条搜索命中。"""

    fid: str = ""
    path: str = ""
    name: str = ""
    kind: str = "image"
    score: float = 0.0
    size: int = 0
    mtime: float = 0.0
    duration: float = 0.0
    folder: str = ""
    source: str = ""          # 所属来源名（功能三二次筛选「目录」用）
    thumb: object = None
    checked: bool = False


# ============================================================
# 功能四 · 更新索引
# ============================================================
@dataclass
class JobState:
    """任务进度快照。"""

    running: bool = False
    phase: str = ""
    done: int = 0
    total: int = 0
    ok: bool = True
    message: str = ""

    @property
    def pct(self) -> int:
        if self.total <= 0:
            return 0
        return max(0, min(100, int(self.done * 100 / self.total)))


# ============================================================
# 功能五 · 相似资源排查
# ============================================================
@dataclass
class ClusterItem:
    """聚束里的一项。"""

    fid: str = ""
    path: str = ""
    name: str = ""
    kind: str = "image"
    size: int = 0
    mtime: float = 0.0
    thumb: object = None
    keep: bool = False       # 投票后的保留者
    votes: int = 0
    marked_del: bool = False


@dataclass
class DupeCluster:
    """一个相似聚束。"""

    cid: str = ""
    kind: str = "image"
    items: list[ClusterItem] = field(default_factory=list)
    reason: str = ""         # 保留理由（投票结果说明）

    @property
    def count(self) -> int:
        return len(self.items)

    @property
    def total_size(self) -> int:
        return sum(i.size for i in self.items if i.marked_del)


# ============================================================
# 功能六 · 监听重命名
# ============================================================
@dataclass
class WatchEvent:
    """一次监听到的变更。"""

    ts: float = 0.0
    action: str = ""         # "renamed" / "created" / "deleted"
    src: str = ""
    dst: str = ""
    ok: bool = True
