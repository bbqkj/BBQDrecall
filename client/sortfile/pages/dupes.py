# -*- coding: utf-8 -*-
"""功能五 · 相似资源·全库互查（原「相似资源排查」）

业务规则见 docs/SPEC-B-功能三至六.md 第四部分。

注意职责边界（重要）：
  **四条剔除规则的枚举与计数全部在后端**，客户端只传阈值 + 展示 dropped 计数。
  投票 / 覆盖 / 置信分档也全是后端给的，客户端只做**聚束**（纯展示分组）。

聚束用并查集，但**只把 vote >= min_vote(10) 的边做 union**，
且只有「组内夹数 3~25」才成组 —— 2 夹 1 对的不单独成组，>25 的不聚
（防广播枢纽吞掉整张表）。
"""
from __future__ import annotations

import csv
import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (QCheckBox, QDoubleSpinBox, QFileDialog,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QProgressBar, QPushButton, QSpinBox,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from ..core import api as A
from ..core.util import dir_name, mid_elide
from ..ui.menu import add_head, add_sep, make_menu
from ..ui.theme import C, SP_M, SP_S, cq
from ..ui.widgets import (Card, DropArea, EmptyState, HLine, ScopeBar,
                          ScrollPage, Segmented, SPIN_MAX, SPIN_W, SPIN_W4,
                          make_dspin, make_spin, attach_card_fullscreen)

POLL_INTERVAL = 0.5      # 秒
GPU_RETRY_MS = 1200      # GPU 探测重试间隔
GPU_MAX_TRIES = 6

CONF_TXT = {"high": "同源", "mid": "疑似", "low": "参考"}

# ---- 聚束参数（旧版 _dupes_blocks 默认）----
BLOCK_MIN_VOTE = 10
BLOCK_MAX_DIRS = 25


# ============================================================
# 聚束：并查集 + 成组条件
# ============================================================
def block_items(items: list[dict], min_vote: int = BLOCK_MIN_VOTE,
                max_dirs: int = BLOCK_MAX_DIRS) -> list[dict]:
    """把比对项按「≥min_vote 票」的边聚成组。

    返回 [{"dirs": n, "items": [...], "best": max_vote, "key": (...)}]。
    不满足成组条件的项各自单独成块。
    """
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:      # 路径压缩
            parent[x], x = root, parent[x]
        return root

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # 1) 只对 >= min_vote 的边做 union
    for it in items:
        if int(it["vote"]) >= min_vote:
            union(it["a"]["path"], it["b"]["path"])

    # 2) 收集每组夹集合
    members: dict[str, set] = {}
    for it in items:
        if int(it["vote"]) < min_vote:
            continue
        r = find(it["a"]["path"])
        s = members.setdefault(r, set())
        s.add(it["a"]["path"])
        s.add(it["b"]["path"])

    # 3) 成组条件：3 <= 夹数 <= max_dirs
    gid: dict[str, str] = {}
    for root, mem in members.items():
        if 3 <= len(mem) <= max_dirs:
            for m in mem:
                gid[m] = root

    # 4) 分块
    blocks: dict[tuple, dict] = {}
    for pair_idx, it in enumerate(items):
        ka = gid.get(it["a"]["path"])
        kb = gid.get(it["b"]["path"])
        if ka is not None and ka == kb:
            key = ("g", ka)
        else:
            key = ("s", it["a"]["path"], it["b"]["path"], pair_idx)
        b = blocks.get(key)
        if b is None:
            b = {"dirs": 0, "items": [], "best": 0, "grouped": key[0] == "g"}
            blocks[key] = b
        b["items"].append(it)
        b["best"] = max(b["best"], int(it["vote"]))

    out = list(blocks.values())
    for b in out:
        b["items"].sort(key=lambda x: (-int(x["vote"]), x["a"]["path"]))
        if b["grouped"]:
            dirs = set()
            for x in b["items"]:
                dirs.add(x["a"]["path"])
                dirs.add(x["b"]["path"])
            b["dirs"] = len(dirs)
    out.sort(key=lambda b: -b["best"])
    return out


def cluster_dirs(block: dict) -> list[dict]:
    """把一束里的「N 对候选」折叠成「每个文件夹一行」，按投票总和降序。

    用户第十二轮：「聚束行点比对详情没有内容」—— 主表里一束是 11 行
    候选对，同一个文件夹会在多行里反复出现（6 个夹 → 11 行），
    冗余全在重复上。这里按文件夹聚合：

      · votes     投票总和 = 该文件夹参与的所有候选对的票数相加（排序键）
      · pairs     参与了几对候选
      · best      单对最高票（和这一束的「最高 N 票」不是一回事）
      · best_peer 单对最高票那一对的另一方 —— 双击送功能二时用它当对手

    纯函数（不碰 Qt），方便单测。
    """
    agg: dict[str, dict] = {}
    for it in block.get("items") or []:
        try:
            v = int(it["vote"])
        except (KeyError, TypeError, ValueError):
            v = 0
        a = it.get("a") or {}
        b = it.get("b") or {}
        for sd, od in ((a, b), (b, a)):
            p = str(sd.get("path") or "")
            if not p:
                continue
            e = agg.get(p)
            if e is None:
                e = agg[p] = {
                    "path": p,
                    "name": str(sd.get("name") or "") or dir_name(p),
                    "files_n": _as_int(sd.get("files")),
                    "votes": 0, "pairs": 0, "best": 0,
                    "best_peer": "", "best_peer_name": "",
                    "conf": str(it.get("conf") or "low"),
                }
            e["votes"] += v
            e["pairs"] += 1
            if v > e["best"]:
                e["best"] = v
                e["best_peer"] = str(od.get("path") or "")
                e["best_peer_name"] = (str(od.get("name") or "")
                                       or dir_name(e["best_peer"])
                                       if e["best_peer"] else "")
    out = list(agg.values())
    # 主排序：投票总和降序；同分再按参与对数、最强单对，最后按路径保证稳定
    out.sort(key=lambda e: (-e["votes"], -e["pairs"], -e["best"], e["path"]))
    return out


def _as_int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def cluster_summary(block: dict, rows: list[dict] | None = None) -> str:
    """弹窗标题行：一句话说清这一束有多大。"""
    rows = rows if rows is not None else cluster_dirs(block)
    items = block.get("items") or []
    best = max((_as_int(x.get("vote")) for x in items), default=0)
    dirs = block.get("dirs") or len(rows)
    return (f"聚束：{dirs} 个文件夹互相相似 · {len(items)} 对候选 · "
            f"最高 {best} 票")


# ============================================================
# 页面
# ============================================================
class DupesPage(ScrollPage):
    """功能五页面。"""

    def __init__(self, ctx, parent=None):
        super().__init__("相似资源·全库互查", "全库扫描重复与近似资源，投票排序后一键清理")
        self.ctx = ctx
        self.path: Path | None = None
        self.items: list[dict] = []
        self.result: dict = {}
        self.iid_map: dict[str, dict] = {}   # 行 id → 比对项（明细行）
        self.gid_map: dict[str, dict] = {}   # 聚束行 id → 那一束（含 items）
        self._cluster_dlg = None            # 已打开的聚束弹窗（防被 GC）
        self._busy = False
        self._closing = False
        self._gpu_tries = 0
        self._build()

    # ============================================================
    # 构建
    # ============================================================
    def _help_tooltip(self) -> str:
        """标题旁 ? 图标的悬浮说明（富文本，按 ~34 字折行）。

        用户第六轮：「？图标应该放在最上面标题旁边 并且不够灵敏 也没有换行
        导致太宽」—— 原样 tooltip 一行太宽。这里把 `desc_text` 的每个自然段
        按 ~34 字见宽处插 `<br>`，再包成 HTML，tooltip 就不会横向撑爆屏幕。
        """
        out = []
        for para in self.desc_text.split("\n"):
            buf, line = [], ""
            for ch in para:
                line += ch
                if len(line) >= 34:
                    buf.append(line)
                    line = ""
            if line:
                buf.append(line)
            out.append("<br>".join(buf))
        return "<div style='width:340px'>" + "<br><br>".join(out) + "</div>"

    def _build(self):
        ctx = self.ctx

        # ---- 卡片1：扫描范围 ----
        c1 = Card("扫描范围")
        self.drop = DropArea("把要扫描的文件夹拖进来（留空则用全部来源）",
                             "范围越大越慢。四条剔除规则在后端执行。",
                             accept_dirs=True)
        self.drop.dropped.connect(self._on_drop)
        c1.body().addWidget(self.drop)

        row = QHBoxLayout()
        row.setSpacing(SP_S)
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("限定目录（可留空）…")
        self.path_edit.setReadOnly(True)
        row.addWidget(self.path_edit, 1)
        self.btn_pick = QPushButton("选择目录")
        self.btn_pick.setCursor(Qt.PointingHandCursor)
        self.btn_pick.clicked.connect(self._pick)
        row.addWidget(self.btn_pick)
        self.btn_reset = QPushButton("清除限定")
        self.btn_reset.clicked.connect(self._reset_path)
        row.addWidget(self.btn_reset)
        c1.body().addLayout(row)

        # 查询集 / 目录 / 去除集（空 = 全库；旧版 _dupes_scope_args 同口径）
        self.scope = ScopeBar(ctx, key="scope_dupes")
        c1.body().addWidget(self.scope)
        self.scope.bind_prefs()

        self.add(c1)

        # ---- 卡片2：参数 ----
        self.c_opt = Card("筛选参数")
        # 业务口径说明（投票怎么算 / 剔除了什么 / 双击干什么）本属于**这一块卡片**的
        # 解释，不该堆在「开始扫描」下面当正文（用户第五轮：「这种描述是上方的
        # 建议这种描述类型放上面对应位置 加个类似？的图标 悬浮显示描述提示」）。
        # 所以：标题后挂一个 ? 图标，说明全文塞进它的 tooltip，鼠标一悬停就看得见。
        self.desc_text = (
            "先找出范围内「不同文件夹之间」的相似文件对（默认 ≥ 0.99），"
            "再按「文件夹对」投票：票数 = 两侧命中文件数的较小值"
            "（一个文件对另一个文件夹最多投一票，防「大众脸」刷票）。"
            "票数越高越可能是同一套资源；票数低的是「疑似 / 参考」。\n"
            "已自动剔除：同文件夹、直接父子目录、大型根目录（直接子目录数 或 夹内文件数）、"
            "通用素材（一个文件跨 ≥ 8 个夹命中 → 它的票全部作废）；隔层但内容重合的保留。"
            "只读查询，不动任何文件。\n"
            "★ 双击任意一行 = 跳到「相似资源·文件夹」看这两个文件夹之间的逐对明细"
            "（左右缩略图并排，点缩略图上的 ✕ 就删进回收站），一次看一组、边看边删；"
            "右键还能「对调方向再比对」。\n"
            "★ 聚束标题行上点「比对详情」（或双击标题行）= 弹窗按**文件夹**汇总"
            "这一束：合并主表里重复的候选对，按投票总和排序，附相关对数、"
            "最高单对票，可直接复制目录路径 / 打开 / 定位。"
        )
        hl0 = self.title_layout()
        if hl0 is not None:
            self.help_ico = QLabel("?")
            self.help_ico.setObjectName("HelpIcon")
            self.help_ico.setCursor(Qt.WhatsThisCursor)
            self.help_ico.setAlignment(Qt.AlignCenter)
            # 悬停更灵敏：整块图标都可触发；tooltip 用富文本 + 显式换行限宽，
            # 避免「不够灵敏 / 没有换行导致太宽」（用户第六轮）。
            self.help_ico.setToolTip(self._help_tooltip())
            hl0.insertWidget(1, self.help_ico)   # 紧跟标题右侧（标题行的 addStretch 之前）

        g = QHBoxLayout()
        g.setSpacing(SP_M)

        g.addWidget(self._lbl("最低相似度"))
        # ⚠️ 0.50~1.00 是**语义约束**（相似度是比例），保留。
        self.sp_score = make_dspin(0.99, 0.50, 1.0, 3, SPIN_W)
        self.sp_score.setSingleStep(0.005)
        self.sp_score.setToolTip("两张图相似度达到这个值才算数；越高越严格（0.99 近乎一模一样）。")
        g.addWidget(self.sp_score)

        g.addWidget(self._lbl("最少票数"))
        # 第十二轮：放开上限（原 9999）+ 收窄宽度（原 92）
        self.sp_vote = make_spin(2, 1, SPIN_MAX, SPIN_W)
        self.sp_vote.setToolTip("一对文件夹至少要有这么多文件互相匹配，"
                                "才算被判为重复（大库可以调到几千）。")
        g.addWidget(self.sp_vote)

        g.addWidget(self._lbl("最多目录对"))
        self.sp_limit = make_spin(500, 1, SPIN_MAX, SPIN_W4)
        self.sp_limit.setToolTip("最多比较这么多组目录对，防止扫描过久"
                                 "（全库排查可以调到几万）。")
        g.addWidget(self.sp_limit)

        g.addWidget(self._lbl("粗筛降维"))
        # ⚠️ 32~512 步长 32 是**算法约束**（向量维度必须 32 的倍数，
        # 后端按块取），这个不能放开 —— 填 100 会被后端拒。
        self.sp_lowdim = make_spin(128, 32, 512, SPIN_W)
        self.sp_lowdim.setSingleStep(32)
        self.sp_lowdim.setToolTip("粗筛用的降维维度：越小越快、越粗；256 更准但更慢。\n"
                                  "必须是 32 的倍数（算法要求）。")
        g.addWidget(self.sp_lowdim)
        g.addStretch(1)
        c1_aux = g
        self.c_opt.body().addLayout(c1_aux)

        g2 = QHBoxLayout()
        g2.setSpacing(SP_M)
        g2.addWidget(self._lbl("类型"))
        self.seg_kind = Segmented(["都看", "只看图片", "只看视频"], "都看")
        g2.addWidget(self.seg_kind)
        self.seg_kind.tip("扫描时把图片和视频一起看，还是只看其中一类。")

        g2.addWidget(self._lbl("大型根：子目录≥"))
        self.sp_rootchild = make_spin(20, 0, SPIN_MAX, SPIN_W)
        self.sp_rootchild.setToolTip("子目录数达到这个值的目录按「大型根」处理。")
        g2.addWidget(self.sp_rootchild)

        g2.addWidget(self._lbl("文件≥"))
        self.sp_rootfiles = make_spin(3000, 0, SPIN_MAX, SPIN_W4)
        self.sp_rootfiles.setToolTip("文件数达到这个值的目录按「大型根」处理，会走剪枝。")
        g2.addWidget(self.sp_rootfiles)

        g2.addWidget(self._lbl("广播剪枝≥"))
        self.sp_bcast = make_spin(8, 0, SPIN_MAX, SPIN_W)
        self.sp_bcast.setToolTip("大型根里被过多目录命中的项会被剪掉，这里设阈值。")
        g2.addWidget(self.sp_bcast)
        g2.addStretch(1)
        self.c_opt.body().addLayout(g2)

        opt_row = QHBoxLayout()
        opt_row.setSpacing(SP_M)
        self.cb_group = QCheckBox("按文件夹聚束")
        self.cb_group.setChecked(True)
        self.cb_group.setCursor(Qt.PointingHandCursor)
        self.cb_group.toggled.connect(self._on_group_toggled)
        opt_row.addWidget(self.cb_group)
        self.cb_group.setToolTip("把互相相似的多个文件夹并查集聚成一束，便于按组浏览。")
        self.cb_refresh = QCheckBox("强制重算（忽略缓存）")
        self.cb_refresh.setCursor(Qt.PointingHandCursor)
        opt_row.addWidget(self.cb_refresh)
        self.cb_refresh.setToolTip("忽略后端缓存重新计算（首次/改参数后建议勾上）。")
        self.cb_gpu = QCheckBox("GPU 加速")
        self.cb_gpu.setChecked(True)
        self.cb_gpu.setCursor(Qt.PointingHandCursor)
        opt_row.addWidget(self.cb_gpu)
        self.cb_gpu.setToolTip("可用时用 GPU 计算特征；不可用会自动回退 CPU。")
        self.gpu_lb = QLabel("检测中…")
        self.gpu_lb.setObjectName("FieldHint")
        self.gpu_lb.setProperty("tone", "off")     # 检测中先按灰暗，可用时转亮绿
        opt_row.addWidget(self.gpu_lb)
        opt_row.addStretch(1)

        self.btn_run = QPushButton("开始扫描")
        self.btn_run.setObjectName("Primary")
        self.btn_run.setCursor(Qt.PointingHandCursor)
        self.btn_run.clicked.connect(self.start)
        opt_row.addWidget(self.btn_run)
        self.btn_run.setToolTip("开始扫描选定目录，找出内部互相重复的文件夹。")
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop)
        opt_row.addWidget(self.btn_stop)
        self.btn_stop.setToolTip("中止当前扫描。")
        self.btn_clear = QPushButton("清空后端缓存")
        self.btn_clear.clicked.connect(self.clear_cache)
        opt_row.addWidget(self.btn_clear)
        self.btn_clear.setToolTip("清空后端已缓存的相似度结果，下次从头算。")
        self.c_opt.body().addLayout(opt_row)

        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.c_opt.body().addWidget(self.bar)

        # 「开始扫描」下方 —— 用户第五轮纠正了这里该放什么：
        # 「这一块的描述本来是 查询接口的查询信息 多少对多少秒之类」。
        # 所以这里不再重复业务口径（那已挪到标题的 ? 悬浮提示），
        # 而是显示**本次查询的接口信息**：命中多少对 / 多少夹文件 / 后端多少 ms。
        self.desc = QLabel("")
        self.desc.setObjectName("CardHint")
        self.desc.setWordWrap(True)
        self.desc.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.c_opt.body().addWidget(self.desc)

        # 进度状态（跑起来后覆盖显示百分比与阶段）
        self.hint = QLabel("还没有扫描 —— 选好范围与条件后点「开始扫描」"
                           "（首次全库约 1.5 分钟，之后同一批条件走缓存秒回）")
        self.hint.setObjectName("CardHint")
        self.c_opt.body().addWidget(self.hint)
        self.add(self.c_opt)

        # ---- 卡片3：结果 ----
        self.c_res = Card("结果")
        hl = self.c_res.head_layout()
        self.stats_lb = QLabel("")
        self.stats_lb.setObjectName("CardHint")
        hl.addWidget(self.stats_lb)
        hl.addStretch(1)
        self.btn_exp = QPushButton("导出 CSV")
        self.btn_exp.clicked.connect(self.export)
        hl.addWidget(self.btn_exp)
        self.btn_open_a = QPushButton("打开 A")
        self.btn_open_a.clicked.connect(lambda: self.open_side(0))
        hl.addWidget(self.btn_open_a)
        self.btn_open_b = QPushButton("打开 B")
        self.btn_open_b.clicked.connect(lambda: self.open_side(1))
        hl.addWidget(self.btn_open_b)
        self.btn_detail = QPushButton("比对详情")
        self.btn_detail.setCursor(Qt.PointingHandCursor)
        self.btn_detail.setToolTip(
            "选中聚束标题行 → 弹窗按文件夹汇总这一束（去除重复的候选对）；"
            "选中明细行 → 把这一对送进功能二看逐文件比对")
        self.btn_detail.clicked.connect(self.detail)
        hl.addWidget(self.btn_detail)

        self.empty = EmptyState("扫描结果会显示在这里",
                                "点「开始扫描」后会按票数从高到低列出。")
        self.c_res.body().addWidget(self.empty)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(9)
        self.tree.setHeaderLabels(["票数", "A 覆盖", "B 覆盖", "A/B 比例", "置信",
                                   "A 文件夹", "文件数", "B 文件夹", "文件数"])
        h = self.tree.header()
        # 列宽（用户第四轮反馈）：
        #  · 「票数默认也略窄」→ 58 → 68
        #  · 「结果列表显示没有给文件夹 A/B 高的显示比例 —— 是做错了，是 A/B 文件夹列太窄」
        #    用户要的不是新增一列比例，而是**把 A/B 文件夹列加宽**（原来没有设宽度，
        #    被 Stretch 均摊后挤成窄条，文件夹名全被省略号吃掉）。
        #    这里给 A/B 文件夹列设足够宽度（260），文字才看得见。
        self.tree.setColumnWidth(0, 68)
        self.tree.setColumnWidth(1, 72)
        self.tree.setColumnWidth(2, 72)
        self.tree.setColumnWidth(3, 76)
        self.tree.setColumnWidth(4, 58)
        self.tree.setColumnWidth(6, 76)
        self.tree.setColumnWidth(8, 76)
        # 文件夹列用 Interactive（可拖拽）+ 兜底宽度 260：窗口够宽就是 260，
        # 窗口不够宽时用户可以横向滚动 / 手动拖动，不会被 Stretch 摊成窄条。
        h.setSectionResizeMode(5, QHeaderView.Interactive)
        h.setSectionResizeMode(7, QHeaderView.Interactive)
        for c in (0, 1, 2, 3, 4, 6, 8):
            h.setSectionResizeMode(c, QHeaderView.Fixed)
        self.tree.setColumnWidth(5, 260)
        self.tree.setColumnWidth(7, 260)
        h.setStretchLastSection(False)
        self.tree.setIndentation(14)
        self.tree.setRootIsDecorated(True)
        self.tree.setAlternatingRowColors(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setMinimumHeight(400)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.itemDoubleClicked.connect(self._dbl)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.hide()
        self.c_res.body().addWidget(self.tree)
        # 结果区右上角的全屏图标（第十八轮）：点一下 → 这张卡占满整个标签页。
        self.btn_fs = attach_card_fullscreen(self, self.c_res, self.tree)
        self.add(self.c_res)

        # ---- prefs ----
        ctx.prefs.bind("dupes_path", lambda: str(self.path or ""),
                       lambda v: self.path_edit.setText(str(v)))
        ctx.prefs.bind("dupes_score", lambda: float(self.sp_score.value()),
                       lambda v: self.sp_score.setValue(float(v)))
        ctx.prefs.bind("dupes_vote", lambda: int(self.sp_vote.value()),
                       lambda v: self.sp_vote.setValue(int(v)))
        ctx.prefs.bind("dupes_limit", lambda: int(self.sp_limit.value()),
                       lambda v: self.sp_limit.setValue(int(v)))
        ctx.prefs.bind("dupes_lowdim", lambda: int(self.sp_lowdim.value()),
                       lambda v: self.sp_lowdim.setValue(int(v)))
        ctx.prefs.bind("dupes_kind", lambda: self.seg_kind.value(),
                       lambda v: self.seg_kind.select(str(v), emit=False))
        ctx.prefs.bind("dupes_group", lambda: self.cb_group.isChecked(),
                       self.cb_group.setChecked)
        ctx.prefs.bind("dupes_gpu", lambda: self.cb_gpu.isChecked(),
                       self.cb_gpu.setChecked)
        ctx.prefs.watch(self.sp_score.valueChanged, self.sp_vote.valueChanged,
                        self.sp_limit.valueChanged, self.sp_lowdim.valueChanged,
                        self.seg_kind.changed, self.cb_group.toggled,
                        self.cb_gpu.toggled)

        # 启动即探一次显卡（旧版是构造后调，漏了就成了「检测中…」永远不动）
        QTimer.singleShot(120, self.probe_gpu)

    def _on_group_toggled(self, on: bool) -> None:
        """切换聚束：已有结果立即重绘（否则勾选框像没反应）。"""
        if self.items:
            self.render()
        else:
            self.stats_lb.setText("")
        self.ctx.log("按文件夹聚束：" + ("已开启" if on else "已关闭"))

    def stop(self) -> None:
        """停止轮询（后端任务可能仍在跑，这里只是不再等它）。"""
        if not self._busy:
            return
        self._closing = True
        self.ctx.log("已停止等待扫描结果（后端任务可能仍在跑）")
        self._fail()

    def _lbl(self, t: str) -> QLabel:
        lb = QLabel(t)
        lb.setObjectName("FieldLabel")
        return lb

    # ============================================================
    # 范围
    # ============================================================
    def _pick(self):
        p = QFileDialog.getExistingDirectory(self, "限定扫描目录")
        if p:
            self.path = Path(p)
            self.path_edit.setText(p)

    def _reset_path(self):
        self.path = None
        self.path_edit.clear()

    def _on_drop(self, paths: list[str]):
        for raw in paths:
            p = Path(raw)
            if p.is_dir():
                self.path = p
                self.path_edit.setText(str(p))
                self.start()
                return
        self.ctx.log("请拖入文件夹")

    # ============================================================
    # 扫描
    # ============================================================
    def start(self):
        if self._busy:
            self.ctx.log("已在扫描中，请稍候")
            return
        ctx = self.ctx
        self._busy = True
        self._closing = False
        self.btn_run.setEnabled(False)
        self.btn_run.setText("扫描中…")
        self.btn_stop.setEnabled(True)
        self.bar.setValue(0)
        ctx.busy.set(True)
        ctx.status("正在扫描…")
        self.desc.setText("本次查询：已提交，等待后端…")

        body = {
            "kind": {"都看": "", "只看图片": "image",
                     "只看视频": "video"}[self.seg_kind.value()],
            "min_score": float(self.sp_score.value()),
            "min_vote": int(self.sp_vote.value()),
            "low_dim": int(self.sp_lowdim.value()),
            "root_child_max": int(self.sp_rootchild.value()),
            "root_files_max": int(self.sp_rootfiles.value()),
            "broadcast_max": int(self.sp_bcast.value()),
            "max_dir_pairs": int(self.sp_limit.value()),
            "refresh": bool(self.cb_refresh.isChecked()),
            "use_gpu": bool(self.cb_gpu.isChecked()),
        }
        # 查询范围（空项不注入）
        body.update(self.scope.scope_args())
        if self.path:
            body["path"] = str(self.path)

        t0 = time.perf_counter()

        def task():
            try:
                res = A.api_find_dupes(ctx.api_url(), body, timeout=120)
            except Exception as e:
                ctx.log(f"扫描失败：{e}")
                ctx.ui.post(self._fail)
                return
            if res.get("state") == "done" and res.get("result"):
                dt = (time.perf_counter() - t0) * 1000
                ctx.ui.post(lambda: self._done(res["result"], dt))
                return
            token = res.get("token")
            if not token:
                ctx.log("后端没有返回 token，无法跟踪进度")
                ctx.ui.post(self._fail)
                return
            ctx.log("扫描已提交，等待后端…")
            self._poll(token, t0)

        threading.Thread(target=task, daemon=True).start()

    def _poll(self, token: str, t0: float):
        api = self.ctx.api_url()
        while not self._closing:
            time.sleep(POLL_INTERVAL)
            try:
                p2 = A.api_find_dupes_poll(api, token, timeout=60)
            except Exception as e:
                self.ctx.log(f"读取进度失败：{e}")
                continue
            if self._closing:
                return          # 用户点了停止 / 正在关窗：别再排回调
            state = p2.get("state")
            if state == "done":
                dt = (time.perf_counter() - t0) * 1000
                self.ctx.ui.post(lambda: self._done(p2.get("result") or {}, dt))
                return
            if state == "error":
                self.ctx.log(f"扫描出错：{p2.get('error') or '未知错误'}")
                self.ctx.ui.post(self._fail)
                return
            pct = int(p2.get("pct") or 0)
            stage = p2.get("stage") or ""
            msg = p2.get("message") or stage
            self.ctx.ui.post(lambda: self._progress(pct, msg))
        # 走到这里说明是被 _closing 打断的：状态已由 stop()/shutdown() 收过尾

    def _progress(self, pct: int, msg: str):
        self.bar.setValue(max(0, min(100, pct)))
        self.hint.setText(f"{pct}% · {msg}")
        self.ctx.status(f"扫描 {pct}% · {msg}"[:70])

    def _fail(self):
        self._busy = False
        self.btn_run.setEnabled(True)
        self.btn_run.setText("开始扫描")
        self.btn_stop.setEnabled(False)
        self.ctx.busy.set(False)
        self.ctx.status("扫描失败")

    # ============================================================
    # 完成
    # ============================================================
    def _done(self, res: dict, dt: float):
        self._busy = False
        self._closing = False
        self.btn_run.setEnabled(True)
        self.btn_run.setText("开始扫描")
        self.btn_stop.setEnabled(False)
        self.ctx.busy.set(False)
        self.bar.setValue(100)
        self.result = res
        self.items = list(res.get("items") or [])

        cached = "命中缓存" if res.get("cached") else "新算"
        dev = res.get("device") or res.get("backend") or "?"
        self.ctx.log(
            f"扫描完成（{cached} · {dev}）：{len(self.items)} 对 · "
            f"{res.get('dirs', 0)} 夹 / {res.get('files', 0)} 文件 · "
            f"{res.get('dir_pairs', 0)} 目录对 · {dt:.0f} ms")

        # 「开始扫描」下方 = 本次查询的**接口信息**（用户第五轮要求放这里）。
        # 第六轮用户说「查询信息不齐全，我截图对比了」→ 按旧版 sortFile.py:5733
        # `_build_tab5` 原文口径**逐项补齐**：共 N 个文件夹对（范围内 X 文件 /
        # Y 文件夹；本页显示 Z 条）· 新的/缓存 · 后端耗时 s · 算力 · 分档 · 已剔除。
        be = str(res.get("backend") or "")
        if res.get("cached"):
            how = "缓存"
        elif be.startswith("gpu"):
            how = "GPU 重算"
        elif be:
            how = "CPU 重算"
        else:
            how = "本次重算"
        shown = min(len(self.items), 500)
        line = (f"共 {res.get('dir_pairs', 0)} 个文件夹对"
                f"（范围内 {res.get('files', 0)} 文件 / {res.get('dirs', 0)} 文件夹；"
                f"本页显示 {shown} 条）· {how} · "
                f"{float(res.get('elapsed_ms') or 0) / 1000:.1f}s")
        dev = res.get("device") or be
        if dev:
            line += f"\n算力：{dev}"
        bk = res.get("bucket") or {}
        bktxt = " · ".join(f"{k} 票 {bk[k]}"
                           for k in ("101+", "30~100", "10~29", "4~9", "2~3", "1")
                           if bk.get(k))
        if bktxt:
            line += f"\n分档：{bktxt}"
        dr = res.get("dropped") or {}
        if dr:
            line += (f"\n已剔除：同文件夹 {dr.get('same_dir', 0)} · "
                     f"大型根目录 {dr.get('big_root', 0)} · "
                     f"通用素材 {dr.get('broadcast', 0)} 对"
                     f"（{res.get('broadcast_files', 0)} 个文件） · "
                     f"直接父子 {dr.get('parent_child', 0)} 对")
        self.desc.setText(line)
        self.desc.setToolTip("本次扫描的接口返回信息（规模 / 算法 / 耗时 / 算力 / 分档 / 剔除）")

        dropped = res.get("dropped") or {}
        if dropped:
            self.ctx.log(
                "剔除：同夹 {} · 父子 {} · 大根 {} · 广播 {}".format(
                    dropped.get("same_dir", 0), dropped.get("parent_child", 0),
                    dropped.get("big_root", 0), dropped.get("broadcast", 0)))

        self.render()

    def render(self):
        self.tree.clear()
        self.iid_map.clear()
        self.gid_map.clear()
        if not self.items:
            self.tree.hide()
            self.empty.show()
            self.stats_lb.setText("")
            return
        self.empty.hide()
        self.tree.show()

        if self.cb_group.isChecked():
            blocks = block_items(self.items)
        else:
            blocks = [{"dirs": 0, "items": [it], "best": int(it["vote"]),
                       "grouped": False} for it in self.items]

        mono = QFont("Consolas")
        mono.setPointSizeF(9.0)
        n_row = 0
        for bi, b in enumerate(blocks):
            parent = None
            if b["grouped"]:
                parent = QTreeWidgetItem(self.tree)
                # 聚束行加文字描述。**踩过的坑**：上一轮把文字放第 4 列 +
                # `setFirstColumnSpanned(True)`，结果那行一个字都看不见 ——
                # 因为 spanned 之后 Qt 用**第 0 列**的宽度当整行的绘制区间，
                # 而第 0 列只有 68px（还是居中对齐），文字全被裁在外面。
                # 正确做法：文字放**第 0 列**（span 行的真实起点），
                # 并且显式左对齐 + 给足 tooltip。
                dirs = b.get("dirs", 0)
                cnt = len(b["items"])
                vote = int(b.get("best", 0))
                tip = self._block_desc(dirs, cnt, vote)
                txt = (f"▾ 聚束：{dirs} 个文件夹互相相似 · {cnt} 对候选 · "
                       f"最高 {vote} 票")
                parent.setText(0, txt)
                parent.setToolTip(0, tip)
                for col in range(9):
                    parent.setForeground(col, QColor(C["accent"]))
                parent.setTextAlignment(0, Qt.AlignLeft | Qt.AlignVCenter)
                parent.setExpanded(True)
                parent.setFirstColumnSpanned(True)
                # 聚束行本身也带一个「组 id」，点它 → 弹聚束详情窗
                # （g 前缀区别于明细行的 rNNNNN，两者共用第 0 列 UserRole）
                gid = f"g{bi:04d}"
                parent.setData(0, Qt.UserRole, gid)
                self.gid_map[gid] = b
                # 聚束行要有辨识度：给个略亮的背景（否则夹在一堆行里看不出来）
                try:
                    from PySide6.QtGui import QBrush
                    parent.setBackground(0, QBrush(cq("soft")))
                except Exception:
                    pass
            for it in b["items"]:
                row = QTreeWidgetItem(parent or self.tree)
                fg = self._fill(row, it, mono)
                n_row += 1
                iid = f"r{n_row:05d}"
                self.iid_map[iid] = it
                row.setData(0, Qt.UserRole, iid)

        best = max((int(i["vote"]) for i in self.items), default=0)
        self.stats_lb.setText(
            f"{len(self.items)} 对 · 最高 {best} 票 · 上表 "
            f"{'已聚束' if self.cb_group.isChecked() else '未聚束'}")
        self.ctx.status(f"{len(self.items)} 对候选")

    @staticmethod
    def _block_desc(dirs: int, cnt: int, vote: int) -> str:
        """聚束行的悬浮说明：告诉用户「这一束意味着什么、下一步做什么」。"""
        if dirs <= 1:
            return "这一束只有 1 个文件夹 —— 说明是同一目录内部的重复。"
        return (f"以下 {dirs} 个文件夹被判定为互相相似（并查集聚成一束），"
                f"共 {cnt} 对候选，最高 {vote} 票。\n"
                f"双击本行（或点「比对详情」）= 弹窗列出这一束里的每个文件夹，"
                f"按投票总和排序、合并掉重复的候选对，还能复制路径 / 打开。\n"
                f"双击组里的任意一行 = 进「相似资源·文件夹」看那两个文件夹的逐文件比对；"
                f"展开/折叠本行可收起这一束。")

    def _fill(self, row: QTreeWidgetItem, it: dict, mono: QFont) -> None:
        conf = str(it.get("conf") or "low")
        ca = float(it["cover_a"])
        cb = float(it["cover_b"])
        # A/B 比例：把「哪边覆盖得更全」做成一个可比的数（>1 A 大，<1 B 大）。
        # 用户报「结果列表显示没有给文件夹 ab 高的显示比例」→ 补上这一列。
        ratio = (ca / cb) if cb > 0 else (float("inf") if ca > 0 else 1.0)
        ratio_txt = "A 更大" if ratio == float("inf") else (
            f"{ratio:.2f}×" if ratio != 1.0 else "持平")
        vals = [
            str(int(it["vote"])),
            f"{ca * 100:.1f}%",
            f"{cb * 100:.1f}%",
            ratio_txt,
            CONF_TXT.get(conf, conf),
            mid_elide(it["a"].get("name") or it["a"]["path"], 38),
            str(it["a"].get("files", "")),
            mid_elide(it["b"].get("name") or it["b"]["path"], 38),
            str(it["b"].get("files", "")),
        ]
        for c, v in enumerate(vals):
            row.setText(c, v)
        row.setFont(0, mono)
        row.setForeground(0, QColor(C["ok"] if conf == "high" else (
            C["warn"] if conf == "mid" else C["fg2"])))
        row.setForeground(3, QColor(C["accent"] if ratio >= 1 else C["warn"]))
        row.setForeground(4, QColor(C["fg2"]))
        row.setForeground(5, QColor(C["fg"]))
        row.setForeground(7, QColor(C["fg"]))
        for c in (0, 1, 2, 3, 4):
            row.setTextAlignment(c, Qt.AlignCenter)
        row.setTextAlignment(1, Qt.AlignRight | Qt.AlignVCenter)
        row.setToolTip(3, f"A 覆盖 {ca * 100:.1f}% ÷ B 覆盖 {cb * 100:.1f}%"
                          f" = {ratio_txt}\n"
                          f"比例 > 1 表示 A 比 B 更完整（更可能该留 A）")

    # ============================================================
    # 选中项
    # ============================================================
    def _current(self) -> dict | None:
        it = self.tree.currentItem()
        if it is None:
            self.ctx.log("请先在结果列表里点一行")
            return None
        iid = it.data(0, Qt.UserRole)
        rec = self.iid_map.get(str(iid))
        if rec is None:
            if str(iid) in self.gid_map:
                self.ctx.log("这行是聚束标题 —— 点「比对详情」看这一束的文件夹汇总")
            else:
                self.ctx.log("这行是分组标题，请点具体的一行")
            return None
        return rec

    def _current_block(self) -> dict | None:
        """当前行若是聚束标题行，返回那一束；否则 None。"""
        it = self.tree.currentItem()
        if it is None:
            return None
        return self.gid_map.get(str(it.data(0, Qt.UserRole)))

    def _dbl(self, item: QTreeWidgetItem, _col: int = 0):
        """双击 = 看这一行。

        · 聚束标题行 → 弹「聚束详情」窗（每个文件夹一行、按投票总和排序）
        · 明细行     → 进「相似资源·文件夹」看逐文件比对

        用户第二轮说「双击没有跳转比对详情」，第三轮又报仍未生效。根因有两处：
          1. 原来只连了 `itemDoubleClicked` 的 `(item, col)` 两参签名 —— 用 lambda
             吞了第二参没问题，但 `_dbl` 里靠 `iid_map` 反查，**聚束行/子行都可能取不到**；
          2. 更关键的是 `to_match` 里 `get_match_page()` 在页序调整后索引会变。
        修法：直接拿 item 上的 `Qt.UserRole` 反查（gNNN 是聚束、rNNNNN 是明细行），
        并且不再依赖行号，跳页也改成按「相似资源·文件夹」的实际索引走。
        """
        key = str(item.data(0, Qt.UserRole))
        blk = self.gid_map.get(key)
        if blk is not None:
            self.open_cluster(blk)
            return
        rec = self.iid_map.get(key)
        if rec is None:
            self.ctx.log("这行是聚束标题 —— 双击它看这一束的文件夹汇总")
            return
        self.to_match(rec, 0)

    # ============================================================
    # 聚束详情弹窗
    # ============================================================
    def detail(self):
        """「比对详情」按钮：聚束行开弹窗，明细行走功能二。"""
        blk = self._current_block()
        if blk is not None:
            self.open_cluster(blk)
            return
        self.to_match(None, 0)

    def open_cluster(self, block: dict):
        """弹出这一束的文件夹汇总窗。

        冗余在哪：主表一束是「11 对候选」11 行，6 个文件夹互相重复出现。
        这里折叠成 6 行 —— 每行一个文件夹，投票总和降序，
        谁是一套的正主、谁只是搭个边一眼可见；顺手能复制目录路径 / 打开 / 定位。
        """
        from ..ui.dlg_cluster import ClusterDialog
        rows = cluster_dirs(block)
        if not rows:
            self.ctx.log("这一束里没有可显示的文件夹")
            return
        dlg = ClusterDialog(
            self.tree, rows,
            summary=cluster_summary(block, rows),
            hint=("按每个文件夹的投票总和排序（同一文件夹在主表里出现多次，"
                  "这里已合并）。双击一行 = 把它与「票数最高的搭档」送进"
                  "「相似资源·文件夹」看逐文件比对。"),
            on_compare=self._cluster_compare,
            log=self.ctx.log,
        )
        # 非模态：必须留引用，否则 Python 侧回收后窗口会被 Qt 关掉
        self._cluster_dlg = dlg
        dlg.destroyed.connect(lambda _=None: setattr(self, "_cluster_dlg", None))
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        self.ctx.log(
            f"聚束详情：{len(rows)} 个文件夹 · "
            f"{len(block.get('items') or [])} 对候选 · "
            f"票数最高 {rows[0]['name']}（{rows[0]['votes']} 票）")
        return dlg

    def _cluster_compare(self, row: dict):
        """弹窗里点「比对」：拿这一行 + 它票数最高的搭档送进功能二。"""
        me = row.get("path") or ""
        peer = row.get("best_peer") or ""
        if not me or not peer:
            self.ctx.log("这一行没有可比对的对象")
            return
        rec = self._find_pair(me, peer)
        if rec is None:
            self.ctx.log("没找到这一对的候选记录，请重新扫描")
            return
        # A/B 方向按「谁票数高谁是查询源」摆正，to_match 内部还能再对调
        which = 0 if rec["a"]["path"] == me else 1
        self.to_match(rec, which)

    def _find_pair(self, p1: str, p2: str) -> dict | None:
        """在全部结果里找 (p1, p2) 这一对（不分方向）。"""
        for it in self.items:
            a, b = (it.get("a") or {}).get("path"), (it.get("b") or {}).get("path")
            if {a, b} == {p1, p2}:
                return it
        return None

    def open_side(self, which: int, rec: dict | None = None):
        rec = rec or self._current()
        if not rec:
            return
        side = rec["a"] if which == 0 else rec["b"]
        try:
            from ..core.util import open_path
            open_path(side["path"])
        except Exception as e:
            self.ctx.log(f"打开失败：{e}")

    def _menu(self, pos):
        # 右键先把被点的那行选上 —— 否则菜单作用于「上一次选中的行」，
        # 用户看到的和操作的会不是同一行。
        item = self.tree.itemAt(pos)
        if item is not None:
            self.tree.setCurrentItem(item)

        # 聚束标题行：给聚束专属菜单（明细菜单在这里全都不适用）
        blk = self._current_block()
        if blk is not None:
            self._block_menu(blk, pos)
            return

        rec = self._current()
        if not rec:
            return
        a, b = rec["a"]["path"], rec["b"]["path"]
        m = make_menu(self)
        add_head(m, f"📁 {dir_name(a) if a else 'A'} → {dir_name(b) if b else 'B'}")
        add_sep(m)
        a1 = m.addAction("进「相似资源·文件夹」看比对详情（A → B）")
        a2 = m.addAction("对调方向再比对（B → A）")
        add_sep(m)
        a3 = m.addAction("打开 A")
        a4 = m.addAction("打开 B")
        a_ra = m.addAction("定位 A")
        a_rb = m.addAction("定位 B")
        add_sep(m)
        a5 = m.addAction("复制 A 路径")
        a6 = m.addAction("复制 B 路径")
        a7 = m.addAction("复制两个路径")
        act = m.exec(self.tree.viewport().mapToGlobal(pos))
        if act is None:
            return
        from PySide6.QtWidgets import QApplication
        if act == a1:
            self.to_match(rec, 0)
        elif act == a2:
            self.to_match(rec, 1)
        elif act == a3:
            self.open_side(0, rec)
        elif act == a4:
            self.open_side(1, rec)
        elif act == a_ra:
            self._reveal(a)
        elif act == a_rb:
            self._reveal(b)
        elif act in (a5, a6, a7):
            txt = {a5: a, a6: b, a7: f"{a}\n{b}"}[act]
            QApplication.clipboard().setText(txt)
            self.ctx.log("已复制路径")

    def _block_menu(self, block: dict, pos) -> None:
        """聚束标题行的右键菜单。"""
        rows = cluster_dirs(block)
        if not rows:
            self.ctx.log("这一束里没有可显示的文件夹")
            return
        summary = cluster_summary(block, rows)
        m = make_menu(self)
        add_head(m, f"🧩 {summary}")
        add_sep(m)
        a1 = m.addAction(f"看这一束的文件夹汇总（{len(rows)} 个）…")
        add_sep(m)
        top = rows[0]
        a2 = m.addAction(f"比对票数最高的一对（{top['name']} ↔ "
                         f"{top.get('best_peer_name') or '?'}）")
        a3 = m.addAction("打开票数最高的那个文件夹")
        add_sep(m)
        a4 = m.addAction(f"复制这一束全部路径（{len(rows)} 条 · 按票数排序）")
        a5 = m.addAction("复制这一束的文件夹名清单")
        act = m.exec(self.tree.viewport().mapToGlobal(pos))
        if act is None:
            return
        from PySide6.QtWidgets import QApplication
        if act == a1:
            self.open_cluster(block)
        elif act == a2:
            self._cluster_compare(top)
        elif act == a3:
            try:
                from ..core.util import open_path
                open_path(top["path"])
            except Exception as e:                              # noqa: BLE001
                self.ctx.log(f"打开失败：{e}")
        elif act == a4:
            QApplication.clipboard().setText(
                "\n".join(r["path"] for r in rows))
            self.ctx.log(f"已复制 {len(rows)} 个文件夹的路径（按票数从高到低）")
        elif act == a5:
            QApplication.clipboard().setText(
                "\n".join(r["name"] for r in rows))
            self.ctx.log(f"已复制 {len(rows)} 个文件夹名")

    def _reveal(self, path: str) -> None:
        try:
            from ..core.util import reveal_path
            reveal_path(path)
        except Exception as e:                                  # noqa: BLE001
            self.ctx.log(f"定位失败：{e}")

    # ============================================================
    # 送进功能二
    # ============================================================
    def to_match(self, rec: dict | None = None, which: int = 0):
        """把一对文件夹送到功能二，直接看明细比对。

        旧版这里是「造一张空卡 + 手工展开」，问题是明细要用户自己再点一次才出来。
        新版做成和普通比对同一条路：出卡 → 展开 → 自动触发一次「加载更多」，
        后端用 max_q=q_max + per_file_best，把那对文件夹的逐文件最像列出来。
        """
        rec = rec or self._current()
        if not rec:
            return
        a = Path(rec["a"]["path"])
        b = Path(rec["b"]["path"])
        if which == 1:
            a, b = b, a
        if not a.is_dir() or not b.is_dir():
            self.ctx.log("文件夹不在了，无法比对")
            return

        mp = None
        try:
            from . import get_match_page
            mp = get_match_page()
        except Exception:
            mp = None
        if mp is None:
            self.ctx.log("找不到功能二页面")
            return

        mp.folder = a
        mp.path_edit.setText(str(a))
        # 从功能五过来 = 明确的单夹定点对（a→b），必须清掉功能二里
        # 可能残留的「双夹 / 自查」状态，否则点「开始比对」会重跑旧的那一对，
        # 看起来像没反应。
        # ⚠️ 第二十二轮：模式从两个变成三个，清状态时**三个都要清**，
        # 并且把胶囊拨回「文件夹:全库」—— 这里来的是功能五挑好的 a→b，
        # 不该把用户留在「文件夹:文件夹」或「文件夹自查」那一档。
        from .match import MODE_ALL as _MODE_ALL
        mp.pair = None
        mp.want_pair = False
        mp.want_self = False
        if getattr(mp, "_mode_label", "") != _MODE_ALL:
            mp._stash_opts()                 # 先把原来那档的选项存好
            mp._mode_label = _MODE_ALL
            mp._mode_id = "all"
        if getattr(mp, "peer_edit", None) is not None:
            mp.peer_edit.clear()
        seg = getattr(mp, "seg_mode", None)
        if seg is not None:
            try:
                seg.select(_MODE_ALL, emit=False)
            except Exception:
                pass
        if getattr(mp, "_sync_pair_ui", None) is not None:
            mp._sync_pair_ui()
        if getattr(mp, "_sync_mode_ui", None) is not None:
            mp._sync_mode_ui()
        mp.boxes["swap"].setChecked(False)
        mp.ctx.status(f"来源：功能五 · 查询源 A = {a.name}")

        # 造卡：这一趟要的是**全量审核**，所以 q_max 按源夹文件数走、
        # 不设 dur 门槛（时长趟直接用空结果跳过，避免用户还要再点一次）。
        from ..core.models import MatchGroup
        qmax = max(64, min(2000, int(rec["a"].get("files") or 64)))
        g = MatchGroup(
            gid=str(b), folder=str(b), title=f"{b.name}  ←  {a.name}",
            score=float(rec.get("best") or 0.0),
            total=int(rec.get("vote") or 0), q_max=qmax,
            thr=float(mp.min_score), thr_base=float(mp.min_score),
            dur_done=True, dur_skipped=True,
        )
        mp.empty.hide()
        mp.tree.show()
        mp.tree.set_groups([g])
        mp._from_dupes = (a, b, rec)
        self.ctx.log(f"已送入功能二：{a.name} → {b.name}（{qmax} 个查询文件）")

        # 切页后再发请求：保证用户看到的就是「正在加载明细」。
        # 目标索引**不能写死 1** —— 页序会随导航调整（第四轮就把功能五挪到了功能三位置上），
        # 写死会在页序变化后跳到别的页面（用户报「双击没有跳转」的根因之一）。
        try:
            from . import match_page_index
            idx = match_page_index()
        except Exception:
            idx = 1
        # `self.window()` 对没走完构造的 Qt 对象会抛 RuntimeError。
        # 上面卡已经造好了，这一步崩掉等于白忙 —— 包起来，
        # 切页失败也照样把明细请求发出去（结果会显示在当前页）。
        try:
            win = self.window()
        except RuntimeError:
            win = None
        if win is not None and hasattr(win, "switch"):
            win.switch(idx)
        elif win is not None and hasattr(win, "nav") and hasattr(win, "stack"):
            win.nav.pick(idx, emit=False)
            win.stack.setCurrentIndex(idx)

        item = mp.tree.topLevelItem(0)
        if item is not None:
            item.setExpanded(True)
        mp.tree.load_more(0)

    # ============================================================
    # 导出 / 清缓存
    # ============================================================
    def export(self):
        if not self.items:
            self.ctx.log("没有可导出的结果")
            return
        from ..core.const import ROOT
        default = str(ROOT / "相似资源·全库互查.csv")
        p, _ = QFileDialog.getSaveFileName(self, "导出结果", default,
                                           "CSV (*.csv)")
        if not p:
            return
        try:
            with open(p, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["票数", "A 覆盖", "B 覆盖", "较小侧覆盖", "置信",
                            "A 文件夹", "A 文件数", "B 文件夹", "B 文件数"])
                for it in self.items:
                    w.writerow([
                        int(it["vote"]),
                        f"{float(it['cover_a']):.4f}",
                        f"{float(it['cover_b']):.4f}",
                        f"{float(it.get('ratio') or 0):.4f}",
                        CONF_TXT.get(str(it.get("conf")), str(it.get("conf"))),
                        it["a"]["path"], it["a"].get("files", ""),
                        it["b"]["path"], it["b"].get("files", ""),
                    ])
            self.ctx.log(f"已导出 {len(self.items)} 行 → {p}")
        except OSError as e:
            self.ctx.log(f"导出失败：{e}")

    def clear_cache(self):
        from ..ui.menu import ask_yes_no
        if not ask_yes_no(self, "确认清空缓存",
                          "清空后端缓存？下次扫描要重算（会慢一些，不影响已扫描结果）。",
                          danger=False):
            return
        ctx = self.ctx

        def task():
            try:
                res = A.api_find_dupes_clear(ctx.api_url(), timeout=60)
                ctx.log(f"缓存已清空：{res.get('cleared', 0)} 个文件 · "
                        f"{res.get('tasks', 0)} 个内存结果")
            except Exception as e:
                ctx.log(f"清空失败：{e}")

        threading.Thread(target=task, daemon=True).start()

    # ============================================================
    # GPU 探测
    # ============================================================
    def probe_gpu(self):
        self._gpu_tries = 0
        self._gpu_step()

    def _gpu_step(self):
        ctx = self.ctx

        def task():
            try:
                st = A.api_stats(ctx.api_url(), timeout=8)
                gpu = (st or {}).get("gpu")
            except Exception:
                gpu = None
            ctx.ui.post(lambda: self._gpu_apply(gpu))

        threading.Thread(target=task, daemon=True).start()

    def _set_gpu_tone(self, tone: str) -> None:
        """显卡信息的配色：可用 → 亮绿（ok），不可用/未知 → 灰暗（off）。

        用户第五轮：「显卡信息亮绿色」。
        QSS 里 tone 属性选择器只在属性**变化**时才重算，所以设完要 polish 一下。
        """
        self.gpu_lb.setProperty("tone", tone)
        st = self.gpu_lb.style()
        st.unpolish(self.gpu_lb)
        st.polish(self.gpu_lb)
        self.gpu_lb.update()

    def _gpu_apply(self, gpu):
        if gpu is None:
            self.cb_gpu.setChecked(False)
            self.cb_gpu.setEnabled(False)
            self.gpu_lb.setText("（后端连不上，无法检测显卡）")
            self._set_gpu_tone("off")
            return
        if gpu.get("pending") and self._gpu_tries < GPU_MAX_TRIES:
            self._gpu_tries += 1
            self.gpu_lb.setText("检测中…")
            self._set_gpu_tone("off")
            QTimer.singleShot(GPU_RETRY_MS, self._gpu_step)
            return
        if gpu.get("ok"):
            self.cb_gpu.setEnabled(True)
            name = gpu.get("name") or "GPU"
            # 后端字段名是 vram_total_gb（早期版本写作 vram，两个都认）
            vram = gpu.get("vram_total_gb")
            if vram is None:
                vram = gpu.get("vram")
            v = f" {vram:g}GB" if isinstance(vram, (int, float)) else ""
            self.gpu_lb.setText(f"{name}{v} · 快约 9 倍")
            self._set_gpu_tone("ok")        # 可用 → 亮绿
            return
        self.cb_gpu.setChecked(False)
        self.cb_gpu.setEnabled(False)
        reason = gpu.get("reason") or "未检测到 CUDA 设备"
        self.gpu_lb.setText(f"不可用：{reason}")
        self._set_gpu_tone("off")

    # ---- 崩溃复位（CrashLog.add_resetter）----
    # ---- 首次显示时懒加载查询范围列表 ----
    def showEvent(self, ev):
        super().showEvent(ev)
        try:
            self.scope.load()
        except Exception:
            pass

    def reset_busy(self):
        """后台线程炸了之后把忙状态解开，别让按钮永久灰着。"""
        try:
            self._busy = False
            self.btn_run.setEnabled(True)
            self.btn_run.setText("开始扫描")
            self.btn_stop.setEnabled(False)
            self.ctx.busy.set(False)
        except Exception:
            pass

    # ---- 关窗 ----
    def shutdown(self):
        self._closing = True
        # 关掉还开着的聚束弹窗：否则它作为顶层窗口会留在桌面上，
        # 而主窗口的 scan 线程/页面已经被销毁，点它会打到已删的父对象。
        dlg = self._cluster_dlg
        self._cluster_dlg = None
        if dlg is not None:
            try:
                dlg.close()
                dlg.deleteLater()
            except RuntimeError:
                pass
