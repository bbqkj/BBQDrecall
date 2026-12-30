# -*- coding: utf-8 -*-
"""功能四 · 更新索引

**这一页现在是与网页版同一套口径的两个按钮**：建立索引 / 全量重扫。

为什么砍掉旧流程（用户第二十二轮）
--------------------------------
旧版的「更新索引」是「把一个文件夹拖进来 → POST /api/job/folder →
只同步这一个夹相关的部分」：认改名、认挪位置、把删掉的标成「失效」、
等目标夹被同步时再「认领」回来。那是**淘汰方案**（先把记录标失效、
以后再看要不要清），规则多、状态多、用户还得记「哪个夹同步过」。

用户要求：不要淘汰方案，直接照网页版来 ——
  · 建立索引：只扫「动过的目录」（按目录 mtime 判断），日常增量几秒
  · 全量重扫：忽略目录缓存、逐文件真比对（机械盘约 2 分钟），
              用来发现「文件内容被原地改写」这类 mtime 看不出来的变化
两者都是整库任务（`POST /api/job/index {"full": bool}`），后端同一时间
只跑一个，不存在「拖几个夹排队」这回事了。

页面结构
--------
  卡片1 索引概况：文件/已索引/待处理/失效 计数 + 两个按钮 + 口径说明
  卡片2 任务进度：状态灯 + 总进度条 + 阶段明细（模型/扫描/图片/视频）
  卡片3 连接：后端地址 + 测试连接 + 能力条

进度靠一个**只在页面显示时活着**的轮询线程（1.5 秒一次 GET /api/job）：
后端任务可能被网页端或别的窗口拉起来，所以不能只在「我点了按钮」时跟。
"""
from __future__ import annotations

import threading
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QLineEdit, QProgressBar,
                               QPushButton, QVBoxLayout, QWidget)

from ..core import api as A
from ..core.util import human_dur
from ..ui.backend_row import SCRIPT, BackendRow
from ..ui.menu import ask_yes_no
from ..ui.theme import C, SP_S
from ..ui.widgets import Card, HLine, ScrollPage

POLL_INTERVAL = 1.5      # 轮询间隔（秒）
POLL_TIMEOUT = 8         # 单次 GET /api/job 超时
STATS_TTL = 8            # /api/stats 缓存秒数（仅用于「刷新概况」去重）

# 阶段显示顺序（与后端 STAGE_LABELS 对应；表里没有的阶段按原 key 显示）
STAGE_ORDER = ["model", "scan", "image", "video", "index"]
STAGE_LABELS = {
    "model": "加载模型", "scan": "扫描目录", "image": "图片编码",
    "video": "视频索引", "index": "总进度", "retry": "重试失败",
    "incr": "增量复查", "folder": "更新文件夹",
}


class _StageRow(QWidget):
    """一行阶段进度：名称 · 细进度条 · 「done/total · 预计还需 …」。"""

    def __init__(self, label: str, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(SP_S)
        self.name = QLabel(label)
        self.name.setObjectName("FieldLabel")
        self.name.setFixedWidth(72)
        lay.addWidget(self.name)

        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.bar.setRange(0, 1000)
        self.bar.setValue(0)
        lay.addWidget(self.bar, 1)

        self.info = QLabel("")
        self.info.setObjectName("FieldHint")
        self.info.setMinimumWidth(150)
        lay.addWidget(self.info)

    def update_rec(self, rec: dict) -> None:
        done = int(rec.get("done") or 0)
        total = int(rec.get("total") or 0)
        fin = rec.get("state") == "done"
        if total > 0:
            self.bar.setRange(0, total)
            self.bar.setValue(min(done, total))
        elif fin:
            self.bar.setRange(0, 1)
            self.bar.setValue(1)
        else:
            # 分母还没算出来（扫描期）→ 不确定态
            self.bar.setRange(0, 0)
        pct = f"（{done / total * 100:.0f}%）" if total > 0 else ""
        eta = rec.get("eta")
        eta_txt = ""
        if eta and not fin:
            eta_txt = f" · 预计还需 {human_dur(eta)}"
        num = f"{done:,}/{total:,}{pct}" if total > 0 else (f"{done:,}" if done else "")
        self.info.setText(("✓ " if fin else "") + (num + eta_txt))
        txt = rec.get("message") or ""
        self.setToolTip(txt)


class SyncPage(ScrollPage):
    """功能四页面（建立索引 / 全量重扫）。"""

    def __init__(self, ctx, parent=None):
        super().__init__("更新索引", "建立索引 / 全量重扫 —— 与网页版同一套口径")
        self.ctx = ctx
        self._closing = False
        self._poller = None
        self._stats_cache: dict = {}
        self._stats_at = 0.0
        self._caps: dict = {}
        self._stage_rows: dict[str, _StageRow] = {}
        self._last_state = ""
        self._last_label = ""
        self._build()

    # ============================================================
    # 构建
    # ============================================================
    def _build(self):
        ctx = self.ctx

        # ---- 卡片1：索引概况 + 两个按钮 ----
        c1 = Card("索引概况")
        self.lbl_stats = QLabel("—")
        self.lbl_stats.setObjectName("CardTitle")
        self.lbl_stats.setWordWrap(True)
        c1.body().addWidget(self.lbl_stats)

        row = QHBoxLayout()
        row.setSpacing(SP_S)
        self.btn_index = QPushButton("建立索引")
        self.btn_index.setObjectName("Primary")
        self.btn_index.setCursor(Qt.PointingHandCursor)
        self.btn_index.setToolTip(
            "只扫「动过的目录」（按目录时间戳判断），没动过的目录直接跳过。\n"
            "日常增量只要几秒。代价：看不到「文件内容被原地改写」。")
        self.btn_index.clicked.connect(lambda: self.start(full=False))
        row.addWidget(self.btn_index)

        self.btn_full = QPushButton("全量重扫")
        self.btn_full.setCursor(Qt.PointingHandCursor)
        self.btn_full.setToolTip(
            "忽略目录缓存、逐文件真比对：慢一次（机械盘约 2 分钟），\n"
            "但能发现「文件内容被原地改写」——平时扫描靠目录时间戳跳过没动过的目录，\n"
            "看不到这类改动。")
        self.btn_full.clicked.connect(lambda: self.start(full=True))
        row.addWidget(self.btn_full)

        self.btn_refresh = QPushButton("刷新概况")
        self.btn_refresh.setCursor(Qt.PointingHandCursor)
        self.btn_refresh.setToolTip("重新读一次索引统计与后端能力")
        self.btn_refresh.clicked.connect(self.refresh_stats)
        row.addWidget(self.btn_refresh)
        row.addStretch(1)
        c1.body().addLayout(row)

        hint = QLabel(
            "「建立索引」只扫「动过的目录」——没动过的目录按目录时间戳跳过，"
            "所以日常增量只要几秒；代价是看不到「文件内容被原地改写」。\n"
            "「全量重扫」忽略目录缓存、逐文件真比对：慢一次（机械盘约 2 分钟），"
            "用于怀疑文件被原地改写过（重编码 / 覆盖保存）时。")
        hint.setObjectName("CardHint")
        hint.setWordWrap(True)
        c1.body().addWidget(hint)
        self.add(c1)

        # ---- 卡片2：任务进度 ----
        c2 = Card("任务进度")
        self.lbl_state = QLabel("● 空闲")
        self.lbl_state.setObjectName("CardTitle")
        c2.body().addWidget(self.lbl_state)

        self.bar_all = QProgressBar()
        self.bar_all.setTextVisible(False)
        self.bar_all.setFixedHeight(8)
        self.bar_all.setRange(0, 1)
        self.bar_all.setValue(0)
        c2.body().addWidget(self.bar_all)

        self.lbl_msg = QLabel("没有正在进行的任务。点上面的「建立索引」或「全量重扫」开始。")
        self.lbl_msg.setObjectName("FieldHint")
        self.lbl_msg.setWordWrap(True)
        c2.body().addWidget(self.lbl_msg)

        c2.body().addWidget(HLine())
        self.grid_box = QVBoxLayout()
        self.grid_box.setSpacing(4)
        c2.body().addLayout(self.grid_box)
        self.add(c2)

        # ---- 卡片3：连接 ----
        c3 = Card("后端连接")
        srow = QHBoxLayout()
        srow.setSpacing(SP_S)
        lb = QLabel("Drecall 地址")
        lb.setObjectName("FieldLabel")
        srow.addWidget(lb)
        self.api_edit = QLineEdit("http://127.0.0.1:8787")
        srow.addWidget(self.api_edit, 1)
        self.btn_test = QPushButton("测试连接")
        self.btn_test.setCursor(Qt.PointingHandCursor)
        self.btn_test.clicked.connect(self._test)
        srow.addWidget(self.btn_test)
        c3.body().addLayout(srow)

        # 地址下面：启动脚本 + 「启动后端」（第三十三轮）
        # 就绪后顺手刷一次概况，省得用户再点「刷新概况」
        self.backend_row = BackendRow(ctx, self._api, on_ready=self.refresh_stats)
        self.backend_row.align_to(lb)          # 标签对齐上面那个输入框的起点
        c3.body().addWidget(self.backend_row)

        self.caps_lb = QLabel("能力：未检测")
        self.caps_lb.setObjectName("FieldHint")
        self.caps_lb.setWordWrap(True)
        c3.body().addWidget(self.caps_lb)
        self.add(c3)

        ctx.prefs.bind("backend_script", SCRIPT.path, SCRIPT.set_path)
        ctx.prefs.bind("sync_api", lambda: self.api_edit.text(),
                       self.api_edit.setText)

    # ============================================================
    # 统计 / 能力
    # ============================================================
    def _api(self) -> str:
        return self.api_edit.text().strip() or self.ctx.api_url()

    def refresh_stats(self):
        """强制重读 /api/stats 并刷新概况与能力条（按钮 / 任务结束后调）。"""
        self.ctx.status("正在读取索引概况…")

        def task():
            st = self._stats(force=True)
            self.ctx.ui.post(lambda: self.ctx.status(
                "概况已刷新" if st is not None else "连不上后端"))

        threading.Thread(target=task, daemon=True).start()

    def _stats(self, force: bool = False) -> dict | None:
        now = time.time()
        if not force and self._stats_cache and now - self._stats_at < STATS_TTL:
            return self._stats_cache
        try:
            st = A.api_stats(self._api(), timeout=POLL_TIMEOUT)
        except Exception as e:
            self.ctx.ui.post(lambda: self.ctx.log(
                f"连不上 {self._api()}（{e}）—— 请确认 Drecall 已启动"))
            self.ctx.ui.post(self._show_offline)
            return None
        self._stats_cache = st or {}
        self._stats_at = now
        self._caps = self._stats_cache.get("caps") or {}
        self.ctx.ui.post(self._show_caps)
        return self._stats_cache

    def _show_offline(self):
        self.lbl_stats.setText("连不上后端")
        self.lbl_stats.setStyleSheet(f"color: {C['danger']};")
        self.caps_lb.setText("能力：未检测（后端未就绪）")

    def _show_caps(self):
        st = self._stats_cache
        if not st:
            return
        files = int(st.get("files") or 0)
        done = int(st.get("done") or 0)
        pending = int(st.get("pending") or 0)
        missing = int(st.get("missing") or 0)
        err = int(st.get("error") or 0)
        ns = len(st.get("sources") or [])
        txt = (f"文件 {files:,} · 已建索引 {done:,} · 待处理 {pending:,}"
               f" · 失效 {missing:,}")
        if err:
            txt += f" · 失败 {err:,}"
        txt += f" · 来源 {ns} 个"
        self.lbl_stats.setText(txt)
        self.lbl_stats.setStyleSheet("")

        caps = self._caps
        model = "模型就绪" if st.get("model_ready") else "模型缺失"
        gpu = st.get("gpu") or {}
        self.caps_lb.setText(
            f"能力：/api/job/index=是 · {model} · "
            f"GPU {'可用' if gpu.get('ok') else '不可用'}"
            + ("" if caps.get("folder_match_self") else
               "  ⚠️ 后端缺 exclude_self（自查会全是自配对，重启 Drecall 后可用）")
            + ("" if caps.get("file_match") else
               "  ⚠️ 后端缺 file_match（「相似资源·视频」用不了，重启 Drecall 后可用）"))

    # ============================================================
    # 起任务
    # ============================================================
    def start(self, full: bool):
        name = "全量重扫" if full else "建立索引"
        if full and not ask_yes_no(
                self, "全量重扫",
                "全量重扫：忽略目录缓存、逐文件真比对。\n"
                "机械盘上约 2 分钟（平时增量只要几秒）。\n"
                "用于怀疑「文件内容被原地改写」时。\n\n继续？"):
            return
        api = self._api()
        self.ctx.log(f"提交任务：{name}")
        self.ctx.status(f"正在提交「{name}」…")

        def task():
            try:
                res = A.api_job_start(api, "index", {"full": bool(full)})
            except Exception as e:
                msg = str(e)
                def report(m=msg):
                    if "409" in m:
                        self.ctx.log(f"后端已有任务在跑，「{name}」没提交 —— "
                                     f"等当前任务结束后再点一次")
                        self.ctx.status("后端忙")
                    elif "404" in m:
                        self.ctx.log("后端版本过旧：缺 POST /api/job/index，"
                                     "重启一次 Drecall 后可用")
                        self.ctx.status("后端版本过旧")
                    else:
                        self.ctx.log(f"提交「{name}」失败：{m}")
                        self.ctx.status("提交失败")
                self.ctx.ui.post(report)
                return
            state = (res or {}).get("state")
            self.ctx.ui.post(lambda: self.ctx.log(
                f"「{name}」已提交（{state or 'started'}）"))
            self.ctx.ui.post(self._ensure_polling)

        threading.Thread(target=task, daemon=True).start()

    # ============================================================
    # 轮询 /api/job
    # ============================================================
    def _ensure_polling(self):
        if self._poller is not None and self._poller.is_alive():
            return
        self._poller = threading.Thread(target=self._poll_loop, daemon=True)
        self._poller.start()

    def _poll_loop(self):
        while not self._closing:
            try:
                job = A.api_job(self._api(), timeout=POLL_TIMEOUT)
            except Exception:
                # 后端没起 / 正在重启：静默，不要把日志刷满
                time.sleep(POLL_INTERVAL)
                continue
            self.ctx.ui.post(lambda j=job: self._paint(j))
            time.sleep(POLL_INTERVAL)

    def _paint(self, job: dict):
        state = str(job.get("state") or "idle")
        label = str(job.get("label") or "")
        kind = str(job.get("kind") or "")
        done = int(job.get("done") or 0)
        total = int(job.get("total") or 0)
        msg = str(job.get("message") or "")

        if state == "running":
            self.lbl_state.setText(f"● {label or '任务进行中'}")
            self.lbl_state.setStyleSheet(f"color: {C['accent']};")
            if total > 0:
                self.bar_all.setRange(0, total)
                self.bar_all.setValue(min(done, total))
            else:
                self.bar_all.setRange(0, 0)
            eta = ""
            stages = job.get("stages") or {}
            rec = stages.get(job.get("stage") or "") or {}
            if rec.get("eta"):
                eta = f"，预计还需 {human_dur(rec['eta'])}"
            self.lbl_msg.setText((msg or "处理中…") + eta)
            self._sync_buttons(True)
        elif state == "done":
            self.lbl_state.setText(f"● 完成 · {label or kind}")
            self.lbl_state.setStyleSheet(f"color: {C['ok']};")
            self.bar_all.setRange(0, 1)
            self.bar_all.setValue(1)
            used = ""
            try:
                if job.get("started") and job.get("finished"):
                    used = f"，用时 {human_dur(job['finished'] - job['started'])}"
            except (TypeError, ValueError):
                used = ""
            self.lbl_msg.setText(f"{label or kind} 完成{used}")
            self._sync_buttons(False)
        elif state == "error":
            self.lbl_state.setText(f"● 失败 · {label or kind}")
            self.lbl_state.setStyleSheet(f"color: {C['danger']};")
            self.bar_all.setRange(0, 1)
            self.bar_all.setValue(0)
            self.lbl_msg.setText(str(job.get("error") or msg or "未知错误"))
            self._sync_buttons(False)
        else:
            self.lbl_state.setText("● 空闲")
            self.lbl_state.setStyleSheet(f"color: {C['fg2']};")
            self.bar_all.setRange(0, 1)
            self.bar_all.setValue(0)
            self.lbl_msg.setText("没有正在进行的任务。点上面的「建立索引」或「全量重扫」开始。")
            self._sync_buttons(False)

        self._paint_stages(job.get("stages") or {})

        # 只在「状态/任务名真的变了」时写一条日志，别每 1.5 秒刷一行
        if (state, label) != (self._last_state, self._last_label):
            self._last_state, self._last_label = state, label
            if state == "done":
                self.ctx.log(f"✔ {label or kind} 完成{msg and '：' + msg or ''}")
                self.refresh_stats()
                self.ctx.status(f"{label or kind} 完成")
            elif state == "error":
                self.ctx.log(f"✘ {label or kind} 失败：{job.get('error') or msg}")
                self.ctx.status("任务失败")
            elif state == "running":
                self.ctx.log(f"【功能四】开始：{label or kind}")
                self.ctx.status(f"正在{label or kind}…")

    def _sync_buttons(self, busy: bool):
        self.btn_index.setEnabled(not busy)
        self.btn_full.setEnabled(not busy)

    def _paint_stages(self, stages: dict):
        """阶段明细：有就露出来，按 STAGE_ORDER 排；没有就把整块清空。"""
        keys = [k for k in STAGE_ORDER if k in stages]
        keys += [k for k in stages if k not in keys]
        # 「总进度」那条与上面的总进度条重复，不单独画
        keys = [k for k in keys if k != "index"]
        if not keys:
            for row in self._stage_rows.values():
                row.hide()
            return
        for i, k in enumerate(keys):
            rec = stages.get(k) or {}
            row = self._stage_rows.get(k)
            if row is None:
                row = _StageRow(STAGE_LABELS.get(k, str(rec.get("label") or k)))
                self._stage_rows[k] = row
                self.grid_box.addWidget(row)
            row.update_rec(rec)
            row.show()

    # ============================================================
    # 连接测试
    # ============================================================
    def _test(self):
        api = self._api()
        self.ctx.status("正在测试连接…")

        def task():
            st = self._stats(force=True)
            ok = st is not None
            self.ctx.ui.post(lambda: self.ctx.log(
                f"Drecall 连接{'正常' if ok else '失败'}：{api}"))
            self.ctx.ui.post(lambda: self.ctx.status(
                f"连接{'正常' if ok else '失败'}"))
            if ok:
                self.ctx.ui.post(self._refresh_after_test)

        threading.Thread(target=task, daemon=True).start()

    def _refresh_after_test(self):
        """连接成功后把本页与后端相关的状态统一刷一遍（不抛异常）。

        `_stats(force=True)` 已经刷新了概况/能力条，这里补上轮询线程 ——
        否则「测试连接成功」之后页面不会开始跟任务进度，用户点按钮才动。
        """
        try:
            self._show_caps()
        except Exception:
            pass
        self._ensure_polling()

    # ---- 页面首次显示：拉一次概况 + 开始轮询 ----
    def showEvent(self, ev):
        super().showEvent(ev)
        self._ensure_polling()
        self.refresh_stats()

    # ---- 崩溃复位（CrashLog.add_resetter）----
    def reset_busy(self):
        try:
            self._sync_buttons(False)
            self.ctx.busy.set(False)
        except Exception:
            pass

    # ---- 关窗 ----
    def shutdown(self):
        self._closing = True
