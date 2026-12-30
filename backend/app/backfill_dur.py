"""一次性补齐 files.dur（视频时长）—— 「找出时长相同」这个功能的数据前提。

为什么要它：时长落库是**后加的**（`files.dur` 列 + `ingest.py` 里的 `db.set_duration`），
老库里那十几万个视频是加列之前索引进来的，`dur` 一直是 NULL。没时长就筛不出
「时长相同的对」，界面第一下「加载更多」只能干瞪眼。

策略（**只补缺的、可中断、可断点续跑**）：
  · 只挑 `kind='video' AND (dur IS NULL OR dur<=0)`，已有时长的一个都不碰；
  · 多进程 ffprobe（默认 8 个工人）：单次 ~0.8s，但并发起来整体快得多；
  · 每 BACKFILL_COMMIT 个提交一次 —— 中途 Ctrl-C 也保住已探到的那部分，
    下次再跑自动跳过（因为 dur 已有值）；
  · 磁盘上已不存在的文件打标跳过（记到 `dur=-1`，避免每次都白试一遍）。

用法：
    venv\\Scripts\\python.exe -m app.backfill_dur                # 全部补齐
    venv\\Scripts\\python.exe -m app.backfill_dur --limit 2000   # 只补 2000 个（先试水）
    venv\\Scripts\\python.exe -m app.backfill_dur --workers 12
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config as cfgmod  # noqa: E402
from app import db  # noqa: E402

# 时长未知的哨兵：探过但拿不到（文件没了/解码不了），别每次都重试
DUR_BAD = -1.0


def _ffprobe_dur(path: Path, timeout: float = 20.0):
    """返回时长（秒）；拿不到给 None。不依赖项目内的 video 模块，纯 ffprobe。

    先试「直读 MP4 头」（毫秒级、不启进程）；不是 MP4/MOV 或读不到再走 ffprobe。
    """
    try:
        if not path.is_file():
            return DUR_BAD
    except OSError:
        return DUR_BAD
    try:
        from . import mp4kf  # 延迟导入，单独跑脚本时也少一层依赖
        info = mp4kf.open_media_info(path)
        if info is not None and info.duration > 0:
            return float(info.duration)
    except Exception:
        pass
    exe = os.environ.get("FFPROBE") or "ffprobe"
    cmd = [exe, "-v", "error", "-show_entries", "format=duration",
           "-of", "default=nw=1:nk=1", str(path)]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    if out.returncode != 0:
        return None
    try:
        d = float((out.stdout or "").strip())
    except (TypeError, ValueError):
        return None
    if d > 0:
        return d
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="补齐 files.dur（视频时长）")
    ap.add_argument("--limit", type=int, default=0, help="最多补多少个（0=不限）")
    ap.add_argument("--workers", type=int, default=8, help="ffprobe 并发数")
    ap.add_argument("--commit", type=int, default=200, help="每多少个提交一次")
    args = ap.parse_args()

    cfg = cfgmod.load()
    db_path = Path(cfgmod.ROOT) / "data" / "drecall.db"
    con = db.connect(db_path)

    todo = con.execute(
        "SELECT id, path FROM files WHERE kind='video' AND (dur IS NULL OR dur<=0) "
        "ORDER BY id"
    ).fetchall()
    if args.limit > 0:
        todo = todo[: args.limit]
    total = len(todo)
    if not total:
        print("没有需要补时长的视频 —— 全都已经有了。（files.dur 已就绪）")
        return 0

    print(f"待补时长：{total} 个视频 · {args.workers} 个 ffprobe 工人 · 每 {args.commit} 个提交一次")
    print("（可随时 Ctrl-C 中断，已探到的会保住，下次跑自动跳过）")

    t0 = time.time()
    done = ok = bad = fail = 0
    pending: list = []

    def flush():
        nonlocal pending, ok, bad
        if not pending:
            return
        for fid, d in pending:
            if d == DUR_BAD:
                # 探过拿不到：写 -1 打标，别每次重试
                con.execute("UPDATE files SET dur=? WHERE id=?", (DUR_BAD, fid))
                bad += 1
            else:
                con.execute("UPDATE files SET dur=? WHERE id=?", (float(d), fid))
                ok += 1
        con.commit()
        pending = []

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = [(r["id"], ex.submit(_ffprobe_dur, Path(str(r["path"])))) for r in todo]
        for fid, fu in futs:
            done += 1
            try:
                d = fu.result()
            except Exception:
                d = None
            if d is None:
                fail += 1          # 这次没探到但**不**写 -1：下次还能重试（可能只是临时占用）
            else:
                pending.append((fid, d))
            if len(pending) >= args.commit:
                flush()
            if done % 500 == 0 or done == total:
                el = time.time() - t0
                rate = done / el if el > 0 else 0
                eta = (total - done) / rate if rate > 0 else 0
                pct = 100.0 * done / total
                print(f"  {done}/{total} ({pct:.1f}%) · 成功 {ok} 跳过 {bad} 暂失败 {fail} · "
                      f"{rate:.1f} 个/秒 · 剩余约 {eta/60:.1f} 分钟", flush=True)
    flush()
    el = time.time() - t0
    print(f"\n完成：成功 {ok} · 打标跳过 {bad} · 暂失败（可重跑）{fail} · 共 {total} 个 · 耗时 {el/60:.1f} 分钟")
    left = con.execute(
        "SELECT COUNT(*) c FROM files WHERE kind='video' AND (dur IS NULL OR dur<=0)"
    ).fetchone()["c"]
    print(f"仍缺时长的视频：{left}（再跑一次可以继续补剩下的）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
