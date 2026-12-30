# -*- coding: utf-8 -*-
"""功能七 · 相似资源·视频（单视频查库）。

拖**一个视频**进来，用它的所有帧去库里找「这个视频是哪个 / 有没有同一段」。

和「相似资源·文件夹」的分工（别再混）：
  · 文件夹:全库 —— 一个**文件夹**里的多个文件，去库里找「哪个文件夹像它」；
  · 视频        —— **一个视频**，去库里找「哪个文件名」。
结果单位不同：那边一张卡是一个候选**文件夹**，这边一张卡是一个候选**视频**。

为什么能这么便宜：库里每个视频本来就是多帧（`config.video.max_frames`，
默认 120 帧 / 0.5s 铺满全片），向量早就在索引里。这里只要把查询视频也拆成
同样多的帧（没建索引就现场抽帧编码，**不入库**），一次 `search_many` 扫全库，
再按**文件**聚合 —— 后端见 `Drecall/app/main.py: api_file_match`。

界面复用了功能二的 `MatchTree`：卡片 / 明细行 / 缩略图 / 删除 / 方向键定位 /
全屏全都不用重写，只是数据源换成 `/api/file_match`。
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QWidget)

from ..core import api as A
from ..core.const import IMAGE_EXT, VIDEO_EXT
from ..core.models import MatchGroup, mk_ev
from ..core.thumbs import ThumbEngine
from ..core.util import (delete_to_bin, dir_name, open_path, quicklook_open,
                         reveal_path, size_text)
from ..ui.menu import add_head, add_sep, add_danger, make_menu
from ..ui.theme import SP_M, SP_S
from ..ui.widgets import (Card, DropArea, EmptyState, ScopeBar, ScrollPage,
                          Segmented, attach_card_fullscreen, make_dspin,
                          make_spin)
from .match import NAV_HINT_IDLE, THUMB_SIZES, MatchTree

TITLE = "相似资源·视频"
SUB = "拖一个视频，用它的全部帧去库里找「这个视频是哪个」"

# 默认值（也在 prefs 里记住）
DEF_MIN_SCORE = 0.80
DEF_MAX_FRAMES = 120
DEF_LIMIT = 30


class VideoPage(ScrollPage):
    """单视频查库页面。"""

    def __init__(self, ctx, parent=None):
        super().__init__(TITLE, SUB)
        self.ctx = ctx
        self.qpath: str = ""
        self.min_score = DEF_MIN_SCORE
        self.max_frames = DEF_MAX_FRAMES
        self.limit = DEF_LIMIT
        self._busy = False
        self._preview_path = ""
        self._engine = ThumbEngine(self._load_thumb, parent=self)
        self._build()
        self._sync_buttons()

    # ---------------- 缩略图 loader（工作线程里跑）----------------
    def _load_thumb(self, key: str, box: int) -> QPixmap | None:
        from PySide6.QtGui import QImage
        kind, _, val = key.partition(":")
        if kind == "fid" and val:
            try:
                raw = A.api_bytes(f"{self.ctx.api_url()}/api/thumb/{val}"
                                  f"?size={box}", 20)
            except Exception:                                # noqa: BLE001
                return None
            img = QImage()
            if not img.loadFromData(raw):
                return None
            if img.width() > box or img.height() > box:
                img = img.scaled(box, box, Qt.KeepAspectRatio,
                                 Qt.SmoothTransformation)
            return QPixmap.fromImage(img)
        # 本地路径兜底：图片能读；查询视频本身读不出帧（视频没有"封面"概念），
        # 这里失败就显示「无预览」，不折腾 ffmpeg 进程。
        try:
            from PIL import Image
            im = Image.open(val)
            im.thumbnail((box, box))
            im = im.convert("RGBA")
            data = im.tobytes("raw", "RGBA")
            img = QImage(data, im.width, im.height, QImage.Format_RGBA8888)
            return QPixmap.fromImage(img.copy())
        except Exception:                                    # noqa: BLE001
            return None

    # ---------------- 构建 ----------------
    def _build(self) -> None:
        ctx = self.ctx

        # ---- 卡片1：来源 ----
        c1 = Card("来源")
        self.drop = DropArea("把一个视频拖到这里",
                             "拖 1 个 = 用它的全部帧去库里找「是哪个」。",
                             accept_dirs=False, accept_files=True)
        self.drop.setToolTip("只收**单个**媒体文件（视频优先，图片也行）。\n"
                             "视频没建索引也能查：会现场抽帧编码，几秒钟，"
                             "结果只留内存、不写库。")
        self.drop.dropped.connect(self._on_drop)
        c1.body().addWidget(self.drop)

        row = QHBoxLayout()
        row.setSpacing(SP_S)
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("待查视频…")
        self.path_edit.setReadOnly(True)
        self.path_edit.setToolTip("当前选定的待查视频（只读）")
        row.addWidget(self.path_edit, 1)
        self.btn_pick = QPushButton("选择视频")
        self.btn_pick.setCursor(Qt.PointingHandCursor)
        self.btn_pick.setToolTip("选一个视频文件作为查询源")
        self.btn_pick.clicked.connect(self._pick)
        row.addWidget(self.btn_pick)
        self.btn_clear = QPushButton("清空")
        self.btn_clear.setCursor(Qt.PointingHandCursor)
        self.btn_clear.setToolTip("清掉当前选定的视频和结果")
        self.btn_clear.clicked.connect(self._clear)
        row.addWidget(self.btn_clear)
        c1.body().addLayout(row)

        # 查询视频自己的封面（后端 cover_frame_id 只有入过库才有；
        # 现场编码的没有，界面就摆一句"未建索引"，别留一块莫名其妙的空白）
        self.lbl_cover = QLabel("选中视频后显示封面")
        self.lbl_cover.setObjectName("CardHint")
        self.lbl_cover.setFixedHeight(76)
        self.lbl_cover.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        c1.body().addWidget(self.lbl_cover)

        hint = QLabel(
            "· 拖进来就查，不用先建索引（没索引的一次要几秒，因为要现场抽帧）\n"
            "· 结果按**视频**列，不是按帧列：一张卡 = 一个候选视频，"
            "展开看是哪几帧对上的\n"
            "· 卡片状态列的「覆盖率」= 你的视频有多少帧在它那里找到了对应；"
            "短视频帧数很少，覆盖率会偏高，这时看「最高分」更靠谱")
        hint.setObjectName("CardHint")
        hint.setWordWrap(True)
        c1.body().addWidget(hint)
        self.add(c1)

        # ---- 卡片2：选项 ----
        c2 = Card("查找选项")
        srow = QHBoxLayout()
        srow.setSpacing(SP_M)
        srow.addWidget(self._lbl("缩略图"))
        self.seg_size = Segmented([k for k, _ in THUMB_SIZES], "中")
        self.seg_size.changed.connect(self._on_size)
        self.seg_size.tip("明细行对比缩略图的大小，看不清时调大。")
        srow.addWidget(self.seg_size)
        srow.addStretch(1)
        c2.body().addLayout(srow)

        prow = QHBoxLayout()
        prow.setSpacing(SP_M)
        prow.addWidget(self._lbl("最低相似度"))
        self.sp_minscore = make_dspin(self.min_score, 0.50, 1.0, 2, 92)
        self.sp_minscore.setToolTip("单帧相似度下限（0.50~1.00）。\n"
                                    "越小捞得越多、越杂；0.85 以上基本是同一段画面。")
        self.sp_minscore.valueChanged.connect(self._on_score)
        prow.addWidget(self.sp_minscore)

        prow.addWidget(self._lbl("最多取多少帧"))
        self.sp_frames = make_spin(self.max_frames, 12, 600, 92)
        self.sp_frames.setToolTip("查询视频拆成多少帧去比。\n"
                                  "库里每个视频默认 120 帧；查长视频时调大更准，代价是慢一点。")
        self.sp_frames.valueChanged.connect(self._on_frames)
        prow.addWidget(self.sp_frames)

        prow.addWidget(self._lbl("最多几个候选"))
        self.sp_limit = make_spin(self.limit, 5, 200, 92)
        self.sp_limit.setToolTip("最多列出多少个候选视频（按覆盖率排）。")
        self.sp_limit.valueChanged.connect(self._on_limit)
        prow.addWidget(self.sp_limit)
        prow.addStretch(1)
        c2.body().addLayout(prow)

        # 查询范围（查询集 / 目录 / 去除集）—— 和功能二/三同一套语义
        self.scope = ScopeBar(ctx, key="scope_video")
        c2.body().addWidget(self.scope)
        self.scope.bind_prefs()

        brow = QHBoxLayout()
        brow.setSpacing(SP_S)
        self.btn_run = QPushButton("开始查找")
        self.btn_run.setObjectName("Primary")
        self.btn_run.setCursor(Qt.PointingHandCursor)
        self.btn_run.setToolTip("拿这个视频的全部帧去库里比对")
        self.btn_run.clicked.connect(self.start)
        brow.addWidget(self.btn_run)
        self.hint = QLabel("还没有选择视频")
        self.hint.setObjectName("CardHint")
        brow.addWidget(self.hint)
        brow.addStretch(1)
        c2.body().addLayout(brow)
        self.add(c2)

        ctx.prefs.bind("video_min", lambda: self.sp_minscore.value(),
                       self.sp_minscore.setValue)
        ctx.prefs.bind("video_frames", lambda: self.sp_frames.value(),
                       self.sp_frames.setValue)
        ctx.prefs.bind("video_limit", lambda: self.sp_limit.value(),
                       self.sp_limit.setValue)

        # ---- 卡片3：结果 ----
        self.c_res = Card("查找结果",
                          "一张卡 = 一个候选视频 · 展开看是哪几帧对上的")
        self.empty = EmptyState("结果会显示在这里",
                                "选好一个视频后点「开始查找」。")
        self.c_res.body().addWidget(self.empty)

        self.tree = MatchTree(self._engine)
        self.tree.hide()
        self.tree.open_req.connect(self._open)
        self.tree.reveal_req.connect(self._reveal)
        self.tree.preview_req.connect(self._preview_now)
        self.tree.preview_nav.connect(self._on_nav_moved)
        self.tree.preview_leave.connect(self._on_preview_leave)
        self.tree.preview_toggle.connect(self._on_preview_toggle)
        self.tree.delete_nav_req.connect(self._on_delete_at_nav)
        self.tree.delete_req.connect(self._delete_now)
        self.tree.deletes_req.connect(self._delete_many)
        self.tree.menu_req.connect(self._popup_menu)
        self.c_res.body().addWidget(self.tree)

        self.lbl_nav = QLabel(NAV_HINT_IDLE)
        self.lbl_nav.setObjectName("CardHint")
        self.lbl_nav.setWordWrap(True)
        self.c_res.body().addWidget(self.lbl_nav)

        self.btn_fs = attach_card_fullscreen(self, self.c_res, self.tree)
        self.add(self.c_res)

        ctx.busy.add(self.btn_run, self.btn_pick, self.btn_clear)
        self._on_size("中")

    def _lbl(self, t: str) -> QLabel:
        lb = QLabel(t)
        lb.setObjectName("FieldLabel")
        return lb

    # ---------------- 选择 / 拖入 ----------------
    def _pick(self):
        from PySide6.QtWidgets import QFileDialog
        exts = " ".join(f"*{e}" for e in sorted(VIDEO_EXT | IMAGE_EXT))
        p, _f = QFileDialog.getOpenFileName(
            self, "选择要查库的视频（图片也行）", "", f"媒体文件 ({exts})")
        if p:
            self._set_path(p)

    def _on_drop(self, paths: list[str]):
        if self._busy:
            self.ctx.log("正在查找中，请稍后再拖")
            return
        ps = [Path(p) for p in paths if Path(p).is_file()]
        if not ps:
            self.ctx.log("请拖**一个视频文件**过来（不是文件夹）")
            return
        if len(ps) > 1:
            self.ctx.log(f"一次只查一个：已取第一个「{ps[0].name}」，"
                         f"其余 {len(ps) - 1} 个忽略")
        self._set_path(str(ps[0]))
        self.start()

    def _set_path(self, p: str):
        self.qpath = p
        self.path_edit.setText(p)
        self.hint.setText(f"待查：{Path(p).name}")
        self.ctx.status(f"已选择：{Path(p).name}")
        self._sync_buttons()

    def _clear(self):
        if self._busy:
            return
        self.qpath = ""
        self.path_edit.clear()
        self.hint.setText("还没有选择视频")
        self.lbl_cover.clear()
        self.lbl_cover.setText("选中视频后显示封面")
        self.tree.set_groups([])
        self.tree.hide()
        self.empty.show()
        self.ctx.status("就绪")
        self._sync_buttons()

    def _sync_buttons(self):
        ok = bool(self.qpath) and Path(self.qpath).is_file()
        self.btn_run.setEnabled(ok and not self._busy)
        self.btn_clear.setEnabled(bool(self.qpath) and not self._busy)

    # ---------------- 选项 ----------------
    def _on_size(self, label: str):
        box = dict(THUMB_SIZES).get(label, 34)
        self.tree.set_box(int(box))
        self.ctx.prefs.touch()

    def _on_score(self, v: float):
        self.min_score = float(v)
        self.ctx.prefs.touch()

    def _on_frames(self, v: int):
        self.max_frames = int(v)
        self.ctx.prefs.touch()

    def _on_limit(self, v: int):
        self.limit = int(v)
        self.ctx.prefs.touch()

    # ---------------- 开始查找 ----------------
    def start(self):
        if self._busy:
            self.ctx.log("已有查找在进行中")
            return
        if not self.qpath or not Path(self.qpath).is_file():
            self.ctx.log("请先选一个视频")
            return
        self._busy = True
        self.btn_run.setEnabled(False)
        self.btn_run.setText("查找中…")
        self.btn_pick.setEnabled(False)
        self.ctx.busy.set(True)
        self.ctx.status("查找中：先用这个视频的全部帧扫一遍库…")
        self.ctx.log(f"开始查找：{Path(self.qpath).name}"
                     f"（最多 {self.max_frames} 帧 · 相似度 ≥ "
                     f"{self.min_score:.2f}）")

        body = {
            "path": self.qpath,
            "min_score": self.min_score,
            "max_frames": self.max_frames,
            "limit": self.limit,
            "topk": 12,
            "evidence_per_file": 24,
        }
        try:
            body.update(self.scope.scope_args())
        except Exception:                                    # noqa: BLE001
            pass

        def task():
            try:
                res = A.api_file_match(self.ctx.api_url(), **{
                    "path": body["path"],
                    "min_score": body["min_score"],
                    "max_frames": body["max_frames"],
                    "limit": body["limit"],
                    "topk": body["topk"],
                    "evidence_per_file": body["evidence_per_file"],
                    "collection": body.get("collection"),
                    "source": body.get("source"),
                    "exclude": body.get("exclude"),
                })
            except Exception as e:                           # noqa: BLE001
                msg = str(e)
                if "404" in msg:
                    msg += ("（这个后端还没有 /api/file_match，"
                            "重启一次 Drecall 后再试）")
                self.ctx.log(f"查找失败：{msg}")
                self.ctx.ui.post(lambda: self._finish(None))
                return
            self.ctx.ui.post(lambda: self._finish(res))

        import threading
        threading.Thread(target=task, daemon=True).start()

    def _finish(self, res):
        self._busy = False
        self.btn_run.setText("开始查找")
        self.btn_pick.setEnabled(True)
        self.ctx.busy.set(False)
        self._sync_buttons()
        if res is None:
            self.ctx.status("就绪")
            return
        self._show(res)

    def _show(self, res: dict):
        cands = res.get("candidates") or []
        frames = int(res.get("frames") or 0)
        reused = int(res.get("reused") or 0)
        encoded = int(res.get("encoded") or 0)
        how = (f"复用索引 {reused} 帧" if encoded == 0
               else f"现场编码 {encoded} 帧（未入库）")
        self.ctx.log(f"查到 {len(cands)} 个候选 · 用 {frames} 帧比对 · {how} · "
                     f"扫描 {res.get('scan_ms', 0)} ms · "
                     f"总耗时 {res.get('elapsed_ms', 0)} ms")

        groups = []
        # 查询视频自己的封面（入过库才有 frame id；没有就提示一句）
        self._load_cover(res.get("cover_frame_id"))
        if not res.get("cover_frame_id"):
            self.lbl_cover.setText("这个视频不在索引里：查询帧没有预览图"
                                   "（不影响比对，想有图就先建索引）")

        for c in cands:
            items = [mk_ev(e) for e in (c.get("evidence") or [])]
            cov = float(c.get("coverage") or 0.0)
            covered = int(c.get("covered") or 0)
            g = MatchGroup(
                gid=str(c.get("path") or ""),
                title=str(c.get("name") or ""),
                folder=str(Path(str(c.get("path") or "")).parent),
                kind=str(c.get("kind") or "video"),
                score=float(c.get("best") or 0.0),
                items=items,
                total=len(items),
                # 卡片封面：优先 cover_frame_id，退回第一条证据的命中帧
                head_show=True,
                head_path=str(c.get("path") or ""),
                head_fid=str(c.get("cover_frame_id") or
                             (items[0].fid if items else "")),
                head_duration=float(c.get("dur") or 0.0),
                q_max=frames,
                # thr 留 0（= 已经到地板）：这个数据源一次给全，没有「加载更多」
                # 降阈值翻页的概念。不这么设，_sync_more_row 会在每张卡末尾
                # 多挂一行「加载更多」，点了也没反应。
                thr=0.0, thr_base=None,
                dur_done=True, dur_skipped=True,
                sub=f"覆盖率 {cov * 100:.0f}% · {covered}/{frames} 帧",
            )
            g.shown = 0
            groups.append(g)

        if not groups:
            # 0 个候选也要把空态摆回来，否则是一片空白（树是空的、空态又是隐藏的）
            self.tree.set_groups([])
            self.tree.hide()
            self.empty.show()
            self.ctx.log("一个候选都没有：可能相似度下限太高，"
                         "或者库里确实没有这一段")
            self.ctx.status("没有找到相似的视频")
            return
        self.empty.hide()
        self.tree.show()
        self.tree.set_groups(groups)
        if groups:
            it = self.tree.topLevelItem(0)
            it.setExpanded(True)
            # ⚠️ 程序化 setExpanded **不会**触发 itemExpanded 的信号槽，
            # 明细行要靠它铺出来 —— 必须手动叫一次（第二十四轮截图踩过）。
            self.tree._on_expand(it)
        self.ctx.status(f"找到 {len(groups)} 个候选视频")

    # ---------------- 查询视频封面 ----------------
    def _load_cover(self, fid):
        """拉查询视频的封面帧（/api/thumb）。没有 fid 就摆占位文字。"""
        if not fid:
            self.lbl_cover.clear()
            return
        base = self.ctx.api_url()

        def task():
            try:
                raw = A.api_bytes(f"{base}/api/thumb/{fid}?size=320", 30)
            except Exception:                                # noqa: BLE001
                raw = b""
            self.ctx.ui.post(lambda: self._set_cover(raw))

        import threading
        threading.Thread(target=task, daemon=True).start()

    def _set_cover(self, raw: bytes):
        if not raw:
            self.lbl_cover.setText("封面加载失败（后端没返回这张帧）")
            return
        pm = QPixmap()
        if not pm.loadFromData(raw):
            self.lbl_cover.setText("封面解码失败")
            return
        self.lbl_cover.setPixmap(pm.scaledToHeight(72, Qt.SmoothTransformation))
        self.lbl_cover.setText("")

    # ---------------- 交互（与功能二同口径）----------------
    def _open(self, path: str):
        try:
            open_path(path)
        except Exception as e:                               # noqa: BLE001
            self.ctx.log(f"打开失败：{e}")

    def _reveal(self, path: str):
        try:
            reveal_path(path)
        except Exception as e:                               # noqa: BLE001
            self.ctx.log(f"定位失败：{e}")

    def _preview_now(self, path: str):
        quicklook_open(path, self.ctx.log)
        self._preview_path = path
        self.ctx.status(f"{dir_name(path)}  ·  {size_text(path)}")

    def _on_nav_moved(self, path: str):
        if self._preview_path:
            self._preview_now(path)
            return
        side_cn = "查询帧" if self.tree.current_nav_side() == "q" else "命中帧"
        self.ctx.status(f"已定位：{side_cn} · {dir_name(path)}  ·  "
                        f"{size_text(path)}　（空格预览 / Delete 删除）")

    def _on_preview_toggle(self):
        if self._preview_path:
            quicklook_open(self._preview_path, self.ctx.log)   # 同一文件再调 = 关掉
            self._preview_path = ""
            self.ctx.status("已退出预览")
            return
        path = self.tree.current_preview_path()
        if path:
            self._preview_now(path)

    def _on_preview_leave(self):
        self._preview_path = ""

    def _on_delete_at_nav(self):
        path = self.tree.current_preview_path()
        if not path:
            self.ctx.log("没有可删除的资源（还没有结果）")
            return
        if self._delete_now(path):
            self.tree.preview_step(1, 0)

    def _delete_now(self, path: str) -> bool:
        if not path:
            return False
        p = Path(path)
        if not p.exists():
            self.ctx.log(f"文件已经不在了：{dir_name(path)}")
            return False
        if p.is_dir():
            self.ctx.log("这是文件夹，不删（避免误删整夹）")
            return False
        if delete_to_bin(path, self.ctx.log):
            self.tree.mark_deleted(path)
            self.ctx.status(f"已移入回收站：{dir_name(path)}")
            return True
        return False

    def _delete_many(self, paths: list):
        n = 0
        for p in paths or []:
            if self._delete_now(p):
                n += 1
        if n:
            self.ctx.log(f"已把 {n} 个文件移入回收站")

    def _popup_menu(self, global_pos, path: str, kind: str):
        from PySide6.QtCore import QPoint
        from pathlib import Path as _P
        if not path:
            return
        is_dir = _P(path).is_dir()
        side_cn = "查询帧" if self.tree.is_query_side(path) else "命中帧"
        m = make_menu(self)
        add_head(m, f"{'📁 ' if is_dir else '📄 '}{side_cn}："
                    f"{dir_name(path) or str(path)}")
        add_sep(m)
        a_open = m.addAction("打开" + ("文件夹" if is_dir else ""))
        a_rev = m.addAction("在资源管理器中定位")
        add_sep(m)
        if not is_dir:
            add_danger(m, "移入回收站", lambda _c=False: self._delete_now(path))
        act = m.exec(global_pos if isinstance(global_pos, QPoint) else None)
        if act is None:
            return
        if act == a_open:
            self._open(path)
        elif act == a_rev:
            self._reveal(path)

    # ---------------- 崩溃复位 / 关窗 ----------------
    def reset_busy(self):
        try:
            self._busy = False
            self.btn_run.setText("开始查找")
            self.btn_pick.setEnabled(True)
            self.ctx.busy.set(False)
            self._sync_buttons()
        except Exception:                                    # noqa: BLE001
            pass

    def shutdown(self):
        try:
            self._engine.stop()
        except Exception:                                    # noqa: BLE001
            pass
