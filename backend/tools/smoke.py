"""离线冒烟测试：不经网页，直接跑 扫描 → 编码 → 索引 → 检索 并校验结果。

合成语料，避免依赖真实照片：
  sandbox/gen/   12 张底图 + 6 张亮度/裁切变体   → 进索引
  data/smoke/    6 张查询图（底图再加工，不入库）→ 用来查

校验点：
  1) 用底图查它自己，top1 必须是它自己且 score ≥ 0.99
  2) 用查询图查，top1 必须是它对应的底图或该底图的变体
  3) 打印耗时与 GPU 占用，确认走的是 GPU

视频沙盒（--video）：data/smoke_video/ 下自造 6 段带硬切镜头的短视频，
用独立 DB 与独立向量库跑，不动主索引。校验点：
  1) 抽帧覆盖每个镜头（均匀采样，每个镜头至少 1 帧）
  2) 静态镜头去重后每个镜头只留 1 帧（证明 phash 去重生效）
  3) 拿镜头内容做的查询图，top1 必须是这段视频，且返回的时间点落在该镜头区间内
  4) 从视频里现抓一帧（动态镜头）当查询，同样要求时间点落在对应镜头

用法：
    python -m tools.smoke            # 增量跑（已有的不重复编码）
    python -m tools.smoke --fresh    # 清空 DB 与向量库后重跑
    python -m tools.smoke --video    # 只跑视频沙盒（独立数据目录）
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config as cfgmod  # noqa: E402
from app import db, embed, ingest, video  # noqa: E402
from app.index import VectorStore  # noqa: E402
from app.search import Searcher  # noqa: E402

N_BASE = 12
VARIANT_OF = list(range(6))  # 前 6 张底图各出一个变体进库


# ---------------- 合成图片 ----------------

def _shape(draw: ImageDraw.ImageDraw, i: int, box, color):
    x0, y0, x1, y1 = (int(v) for v in box)
    box = (x0, y0, x1, y1)
    kind = i % 5
    if kind == 0:
        draw.ellipse(box, fill=color)
    elif kind == 1:
        draw.rectangle(box, fill=color)
    elif kind == 2:
        draw.polygon([(x0, y1), ((x0 + x1) // 2, y0), (x1, y1)], fill=color)
    elif kind == 3:
        step = max(2, (x1 - x0) // 5)
        for k in range(x0, x1, step * 2):
            draw.rectangle([k, y0, min(k + step, x1), y1], fill=color)
    else:
        r = max(2, min(x1 - x0, y1 - y0) // 2)
        draw.regular_polygon(((x0 + x1) // 2, (y0 + y1) // 2, r), 6, fill=color)


def make_base(i: int, size=(320, 240)) -> Image.Image:
    bg_hue = int(i / N_BASE * 255)
    img = Image.new("HSV", size, (bg_hue, 150, 235)).convert("RGB")
    d = ImageDraw.Draw(img)
    fg_hue = (bg_hue + 128) % 256
    fg = Image.new("HSV", (1, 1), (fg_hue, 210, 250)).convert("RGB").getpixel((0, 0))
    w, h = size
    d.rectangle([0, 0, w - 1, h - 1], outline=fg, width=6)
    _shape(d, i, (w * 0.18, h * 0.18, w * 0.82, h * 0.82), fg)
    rng = np.random.RandomState(1000 + i)
    for _ in range(14 + i):
        x = int(rng.randint(10, w - 30))
        y = int(rng.randint(10, h - 30))
        s = int(rng.randint(6, 20))
        c = tuple(int(v) for v in rng.randint(0, 255, 3))
        d.ellipse([x, y, x + s, y + s], fill=c)
    return img


def make_variant(base: Image.Image, i: int) -> Image.Image:
    img = ImageEnhance.Brightness(base).enhance(1.18)
    w, h = img.size
    img = img.crop((int(w * 0.08), int(h * 0.08), int(w * 0.92), int(h * 0.92)))
    return img.resize((w, h))


def make_query(base: Image.Image, i: int) -> Image.Image:
    img = ImageEnhance.Brightness(base).enhance(0.88)
    img = ImageEnhance.Color(img).enhance(1.25)
    img = img.rotate(7, expand=False, fillcolor=(30, 30, 30))
    w, h = img.size
    return img.crop((int(w * 0.12), int(h * 0.12), int(w * 0.9), int(h * 0.9))).resize((w, h))


def ensure_corpus(gen_dir: Path, query_dir: Path) -> None:
    gen_dir.mkdir(parents=True, exist_ok=True)
    query_dir.mkdir(parents=True, exist_ok=True)
    for i in range(N_BASE):
        base = make_base(i)
        f = gen_dir / f"base_{i:02d}.png"
        if not f.exists():
            base.save(f)
        if i in VARIANT_OF:
            v = gen_dir / f"base_{i:02d}_variant.png"
            if not v.exists():
                make_variant(base, i).save(v)
        q = query_dir / f"query_{i:02d}.png"
        if not q.exists():
            make_query(base, i).save(q)
    print(f"语料：{gen_dir}  查询图：{query_dir}")


# ---------------- 视频沙盒（阶段2） ----------------

VID_SCENES = 16  # 镜头底图数量（16:9，视频与查询图共用同一张）

# (片段名, [(类型, 参数, 秒)...])：img=底图序号（静帧循环），lavfi=动态测试源
VID_SPECS = [
    ("clip_a", [("img", 0, 2.0), ("img", 1, 2.0), ("img", 2, 2.0)]),
    ("clip_b", [("img", 3, 2.0), ("img", 4, 2.5), ("img", 5, 2.0)]),
    ("clip_c", [("img", 6, 2.0), ("img", 7, 2.0), ("img", 8, 2.0), ("img", 9, 1.5)]),
    ("clip_d", [("lavfi", "testsrc2=size=640x360:rate=25", 4.0), ("img", 10, 2.0), ("img", 11, 2.0)]),
    ("clip_e", [("img", 12, 8.0)]),  # 单镜头长静态段（去重后只留 1 帧）
    ("clip_f", [("img", 13, 2.5), ("img", 14, 2.0), ("img", 15, 2.0)]),
]

# 每段视频验证哪个镜头（尽量取中间/靠后的，避免「永远命中第一帧」的假通过）
VID_TEST_SCENE = {"clip_a": 1, "clip_b": 1, "clip_c": 2, "clip_d": 1, "clip_e": 0, "clip_f": 1}

_FFMPEG = "ffmpeg"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def make_scene(i: int, size=(640, 360)) -> Image.Image:
    """视频镜头底图：16 张互不相同的 16:9 合成图。

    三件事同时拉开差异：色相（黄金角铺开）、明暗（交替，场景检测基于亮度 SAD）、
    以及几何图案（条纹/棋盘/同心圆/三角/交叉），否则 CLIP 对这些合成图区分度不够。
    """
    bg_hue = int(i * 137.5) % 256
    sat = 150 + (i % 3) * 45
    bright = 235 if i % 2 == 0 else 70
    img = Image.new("HSV", size, (bg_hue, sat, bright)).convert("RGB")
    d = ImageDraw.Draw(img)
    fg_hue = (bg_hue + 128) % 256
    fg = Image.new("HSV", (1, 1), (fg_hue, 220, 250 if bright < 128 else 30)).convert("RGB").getpixel((0, 0))
    w, h = size
    kind = i % 6
    if kind == 0:  # 横向条纹
        step = max(12, h // 6)
        for k in range(0, h, step):
            d.rectangle([0, k, w, k + step // 2], fill=fg)
    elif kind == 1:  # 棋盘格
        step = max(20, w // 8)
        for r in range(0, h, step):
            for c in range(0, w, step):
                if (r // step + c // step) % 2 == 0:
                    d.rectangle([c, r, c + step, r + step], fill=fg)
    elif kind == 2:  # 同心圆
        cx, cy = w // 2, h // 2
        r = min(w, h) // 2
        while r > 12:
            d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=fg, width=max(6, r // 6))
            r -= max(14, r // 4)
    elif kind == 3:  # 大三角
        d.polygon([(w // 2, h // 10), (w // 10, h - h // 10), (w - w // 10, h - h // 10)], fill=fg)
    elif kind == 4:  # 斜向交叉
        d.line([(0, 0), (w, h)], fill=fg, width=max(20, w // 16))
        d.line([(w, 0), (0, h)], fill=fg, width=max(20, w // 16))
    else:  # 竖向条纹
        step = max(20, w // 10)
        for k in range(0, w, step * 2):
            d.rectangle([k, 0, k + step, h], fill=fg)
    d.rectangle([0, 0, w - 1, h - 1], outline=fg, width=8)
    # 每个镜头再压一条独有的色带：位置和颜色都随序号变，避免「图案/明暗相同只剩色相不同」的近似重复
    band_c = Image.new("HSV", (1, 1), ((bg_hue + 64) % 256, 255, 255 if bright < 128 else 128)).convert("RGB").getpixel((0, 0))
    band_y = int(h * ((i * 37) % 100) / 100)
    d.rectangle([0, band_y, w, min(h - 1, band_y + max(10, h // 12))], fill=band_c)
    rng = np.random.RandomState(2000 + i)
    for _ in range(6):
        x = int(rng.randint(10, w - 40))
        y = int(rng.randint(10, h - 40))
        s = int(rng.randint(10, 30))
        c = tuple(int(v) for v in rng.randint(0, 255, 3))
        d.ellipse([x, y, x + s, y + s], fill=c)
    return img


def make_video_query(base: Image.Image) -> Image.Image:
    """模拟用户截屏：轻微亮度/色彩调整 + 小幅裁切。

    不旋转：旋转会带入大片黑角，对 CLIP 来说是很大的分布外扰动，
    比真实截屏夸张得多（真实截屏与帧内容的差别主要就是压缩和缩放）。
    """
    img = ImageEnhance.Brightness(base).enhance(1.12)
    img = ImageEnhance.Color(img).enhance(1.15)
    w, h = img.size
    img = img.crop((int(w * 0.06), int(h * 0.06), int(w * 0.94), int(h * 0.94)))
    return img.resize((w, h))


def scene_bounds(scenes) -> list:
    """每个镜头的起止时间：len(scenes)+1 个边界。"""
    b = [0.0]
    for _k, _p, d in scenes:
        b.append(round(b[-1] + float(d), 3))
    return b


def _build_clip(path: Path, scenes, scenes_dir: Path) -> None:
    """把若干镜头拼成一段带硬切镜头的 mp4（静帧循环 + lavfi 动态源混用）。"""
    cmd = [_FFMPEG, "-y", "-hide_banner", "-loglevel", "error"]
    for kind, param, dur in scenes:
        if kind == "img":
            cmd += [
                "-loop", "1", "-framerate", "25", "-t", f"{float(dur):.2f}",
                "-i", str(scenes_dir / f"scene_{int(param):02d}.png"),
            ]
        else:
            cmd += ["-f", "lavfi", "-i", f"{param}:duration={float(dur):.2f}"]
    n = len(scenes)
    chain = "".join(f"[{i}:v]" for i in range(n)) + f"concat=n={n}:v=1:a=0,format=yuv420p[out]"
    cmd += [
        "-filter_complex", chain, "-map", "[out]", "-r", "25",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-g", "25",
        "-an", "-movflags", "+faststart", str(path),
    ]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=_CREATE_NO_WINDOW)
    if p.returncode != 0:
        raise RuntimeError(f"造视频失败 {path.name}：{p.stderr.decode('utf-8', 'ignore')[-400:]}")


def grab_clip_frame(clip: Path, ts: float, out_png: Path) -> None:
    """从视频里现抓一帧当查询图（模拟用户截屏）。"""
    cmd = [
        _FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{float(ts):.2f}", "-i", str(clip), "-frames:v", "1", "-an", "-sn", str(out_png),
    ]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=_CREATE_NO_WINDOW)
    if p.returncode != 0 or not out_png.exists():
        raise RuntimeError(f"抓帧失败 {clip.name}@{ts}s：{p.stderr.decode('utf-8', 'ignore')[-300:]}")


def ensure_vid_material(base: Path, fresh: bool):
    """准备镜头底图 / 查询图 / 6 段测试视频。"""
    scenes_dir = base / "scenes"
    clips_dir = base / "clips"
    q_dir = base / "queries"
    for d in (scenes_dir, clips_dir, q_dir):
        d.mkdir(parents=True, exist_ok=True)
    for i in range(VID_SCENES):
        sp = scenes_dir / f"scene_{i:02d}.png"
        qp = q_dir / f"query_scene_{i:02d}.png"
        if fresh or not sp.exists() or not qp.exists():
            img = make_scene(i)
            img.save(sp)
            make_video_query(img).save(qp)
    for name, scenes in VID_SPECS:
        clip = clips_dir / f"{name}.mp4"
        if fresh or not clip.exists():
            _build_clip(clip, scenes, scenes_dir)
    return scenes_dir, clips_dir, q_dir


def top_ts(top) -> float:
    """命中视频的第一个帧时间点（命中结构里 ts 在 frames 列表内）。"""
    frames = (top or {}).get("frames") or []
    if not frames:
        return None
    return frames[0].get("ts")


def video_smoke(fresh: bool) -> int:
    base = cfgmod.ROOT / "data" / "smoke_video"
    _scenes_dir, clips_dir, q_dir = ensure_vid_material(base, fresh)
    print(f"视频语料：{clips_dir}")

    cfg = cfgmod.load()
    cfg["ingest"] = {**cfg["ingest"], "video_enabled": True}
    cfg["sources"] = [{"name": "vid_sandbox", "path": str(clips_dir), "enabled": True, "kind": "auto"}]

    if fresh:
        shutil.rmtree(base / "index", ignore_errors=True)
        for p in base.glob("drecall.db*"):
            p.unlink()
        print("已清空视频沙盒的 DB 与向量库")

    con = db.connect(base / "drecall.db")
    t0 = time.time()
    enc = embed.Encoder(cfgmod.model_dir(cfg), cfg["model"]["device"], cfg["model"]["batch_size"])
    print(f"模型：{enc.model_name}  device={enc.device}  dim={enc.dim}  {enc.gpu_mem()}")

    store = VectorStore(base / "index", enc.dim)
    store.check_model(enc.model_name)

    msgs = []
    stats = ingest.run(con, cfg, store, enc, on_progress=lambda *a: msgs.append(a[3]))
    print(f"扫描：{stats['scan']}")
    print(f"视频：{stats['video']}")
    for m in msgs:
        print("  ", m)

    searcher = Searcher(con, store)
    print(f"\n索引帧数：{searcher.count()}   向量容量：{store.info()['capacity']}")
    s = cfg["search"]
    ok = True
    misses = []

    print("\n--- 逐段校验（抽帧数量 / 时间点定位）---")
    for name, scenes in VID_SPECS:
        clip = clips_dir / f"{name}.mp4"
        bounds = scene_bounds(scenes)
        n_scene = len(scenes)
        all_static = all(k == "img" for k, _p, _d in scenes)
        row = con.execute("SELECT id, status, n_frames FROM files WHERE path LIKE ?", (f"%{name}.mp4",)).fetchone()
        tss = [
            float(r["ts"])
            for r in con.execute("SELECT ts FROM frames WHERE file_id=? ORDER BY ts", (row["id"],))
        ]
        si = VID_TEST_SCENE[name]
        _k, still, _d = scenes[si]
        q = q_dir / f"query_scene_{int(still):02d}.png"
        vec = enc.encode_images([embed.load_image(q)])[0]
        res = searcher.search(vec, top_k=s["top_k"], max_per_file=s["max_per_file"],
                              min_score=0.0, limit=3, kind="video")
        top = res["hits"][0] if res["hits"] else None
        ts_top = top_ts(top)
        lo, hi = bounds[si] - 0.35, bounds[si + 1] + 0.35
        hit_path = top is not None and Path(top["path"]).resolve() == clip.resolve()
        hit_ts = ts_top is not None and lo <= float(ts_top) <= hi

        problems = []
        if row["status"] != "done":
            problems.append(f"状态={row['status']}")
        if len(tss) < n_scene:
            problems.append(f"帧太少({len(tss)}<{n_scene})")
        if all_static and len(tss) != n_scene:
            problems.append(f"静态镜头去重异常({len(tss)}≠{n_scene})")
        if not hit_path:
            problems.append(f"top1 不是本视频({top['name'] if top else '-'})")
        if not hit_ts:
            problems.append(f"时间点 {ts_top} 不在镜头{si}[{lo:.2f},{hi:.2f}]")
        mark = "OK " if not problems else "FAIL"
        if problems:
            ok = False
            misses.append(f"{name}: " + "；".join(problems))
        print(
            f"  {mark} {name}  镜头{n_scene}个  帧{len(tss)}  "
            f"查镜头{si} → top1={top['name'] if top else '-'} ts={ts_top} "
            f"score={top['score'] if top else '-'}  {res['elapsed_ms']}ms"
        )

    # 动态镜头：从视频里现抓一帧（和入库帧不是同一时刻）
    clip_d = clips_dir / "clip_d.mp4"
    bounds_d = scene_bounds(VID_SPECS[3][1])
    live = q_dir / "query_live_clip_d.png"
    if fresh or not live.exists():
        grab_clip_frame(clip_d, 2.5, live)
    vec = enc.encode_images([embed.load_image(live)])[0]
    res = searcher.search(vec, top_k=s["top_k"], max_per_file=s["max_per_file"],
                          min_score=0.0, limit=3, kind="video")
    top = res["hits"][0] if res["hits"] else None
    ts_live = top_ts(top)
    ok_live = (
        top is not None
        and ts_live is not None
        and Path(top["path"]).resolve() == clip_d.resolve()
        and bounds_d[0] - 0.35 <= float(ts_live) <= bounds_d[1] + 0.35
    )
    print(
        f"  {'OK ' if ok_live else 'FAIL'} clip_d 动态镜头现抓帧@2.5s → "
        f"top1={top['name'] if top else '-'} ts={ts_live} "
        f"score={top['score'] if top else '-'}"
    )
    if not ok_live:
        ok = False
        misses.append("clip_d 动态镜头定位失败")

    v = stats["video"]
    frames = int(v.get("frames", 0))
    total_s = float(v.get("decode_seconds", 0)) + float(v.get("encode_seconds", 0))
    print(
        f"\n合计：{v.get('videos', 0)} 个视频 / {frames} 帧；"
        f"抽帧 {v.get('decode_seconds', 0)}s，编码 {v.get('encode_seconds', 0)}s"
        + (f"（{frames / total_s:.1f} 帧/秒）" if total_s > 0 else "")
        + f"；总耗时 {time.time() - t0:.1f}s  {enc.gpu_mem()}"
    )
    try:
        torch = enc.torch_module
        print(f"显存峰值：{torch.cuda.max_memory_allocated() / 2**20:.0f}MB（已分配）")
    except Exception:
        pass

    if ok:
        print("视频冒烟测试通过")
        return 0
    print("视频冒烟测试失败：")
    for m in misses:
        print("  -", m)
    return 1


# ---------------- 主流程 ----------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fresh", action="store_true", help="清空 DB 与向量库后重跑")
    ap.add_argument("--video", action="store_true", help="只跑视频沙盒（独立 DB 与向量库）")
    args = ap.parse_args()

    if args.video:
        return video_smoke(args.fresh)

    root = Path(__file__).resolve().parent.parent
    cfg = cfgmod.load()
    cfgmod.ensure_dirs(cfg)

    gen_dir = cfgmod.ROOT / "sandbox" / "gen"
    query_dir = cfgmod.ROOT / "data" / "smoke"
    ensure_corpus(gen_dir, query_dir)

    if args.fresh:
        for p in (cfgmod.ROOT / "data").glob("drecall.db*"):
            p.unlink()
        shutil.rmtree(cfgmod.store_dir(cfg), ignore_errors=True)
        cfgmod.ensure_dirs(cfg)
        print("已清空 DB 与向量库")

    con = db.connect(cfgmod.db_path(cfg))

    t0 = time.time()
    enc = embed.Encoder(cfgmod.model_dir(cfg), cfg["model"]["device"], cfg["model"]["batch_size"])
    print(f"模型：{enc.model_name}  device={enc.device}  dim={enc.dim}  {enc.gpu_mem()}")

    store = VectorStore(cfgmod.store_dir(cfg), enc.dim)
    store.check_model(enc.model_name)

    def prog(stage, done, total, msg, eta=None, finished=False, note=""):
        print("  ", msg)

    stats = ingest.run(con, cfg, store, enc, on_progress=prog)
    print("扫描:", stats["scan"])
    print("编码:", stats["encode"])

    searcher = Searcher(con, store)
    print(f"索引帧数：{searcher.count()}   向量库容量：{store.info()['capacity']}")

    s = cfg["search"]
    ok = True
    misses = []

    print("\n--- 1) 底图查自己 ---")
    for i in range(N_BASE):
        base_path = gen_dir / f"base_{i:02d}.png"
        vec = enc.encode_images([embed.load_image(base_path)])[0]
        res = searcher.search(vec, top_k=s["top_k"], max_per_file=s["max_per_file"],
                              min_score=0.0, limit=3)
        top = res["hits"][0] if res["hits"] else None
        hit_self = top is not None and Path(top["path"]) == base_path
        mark = "OK " if (hit_self and top["score"] >= 0.99) else "FAIL"
        if mark == "FAIL":
            ok = False
            misses.append(f"base_{i:02d}")
        print(f"  {mark} base_{i:02d}  top1={top['name'] if top else '-'} "
              f"score={top['score'] if top else '-'}  {res['elapsed_ms']}ms")

    print("\n--- 2) 查询图（未入库）找来源 ---")
    for i in VARIANT_OF:
        q_path = query_dir / f"query_{i:02d}.png"
        base_name = f"base_{i:02d}"
        vec = enc.encode_images([embed.load_image(q_path)])[0]
        res = searcher.search(vec, top_k=s["top_k"], max_per_file=s["max_per_file"],
                              min_score=0.0, limit=3)
        top = res["hits"][0] if res["hits"] else None
        hit = top is not None and base_name in top["name"]
        mark = "OK " if hit else "FAIL"
        if not hit:
            ok = False
            misses.append(f"query_{i:02d}")
        print(f"  {mark} query_{i:02d} → top1={top['name'] if top else '-'} "
              f"score={top['score'] if top else '-'}  "
              f"次选={res['hits'][1]['name'] if len(res['hits']) > 1 else '-'}")

    print(f"\n总耗时 {time.time() - t0:.1f}s   {enc.gpu_mem()}")
    if ok:
        print("冒烟测试通过")
        return 0
    print("冒烟测试失败：" + ", ".join(misses))
    return 1


if __name__ == "__main__":
    sys.exit(main())