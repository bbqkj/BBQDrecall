# -*- coding: utf-8 -*-
"""「直读关键帧样本」快路径的回归测试。

素材是现场用 ffmpeg 生成的合成视频（testsrc），不依赖用户的任何真实文件，
所以走到哪台机器都能跑。覆盖：
  1) 索引解析：h264/hevc 的关键帧时间与 ffprobe -skip_frame nokey 逐值一致
  2) 画面等价：快路径的每一帧与现行关键帧采样**像素全等**（去重后帧集合也一致）
  3) 旋转矩阵：竖拍（tkhd 带 90/180/270°）的片子必须照 ffmpeg 的 autorotate 转正，
     否则取到的是完全不同的画面
  4) 回退：avi/mpeg4、文本文件、不存在的路径、被截断的 mp4 → 一律 None，不抛
  5) 端到端：短视频不碰快路径；字节超限 / 索引炸了都能回退出完整帧

用法（在 Drecall 根目录）：
    venv/Scripts/python.exe tools/test_keyframe_direct.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from app import mp4kf, video as V  # noqa: E402

NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PASS = 0
FAIL = 0

# display_rotation 参数 → 索引里读出来的 autorotate 角度（等价 ffmpeg get_rotation 的取负）
ROT_CASES = [("-90", 90), ("90", 270), ("180", 180)]


def check(name: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}  {extra}")


def ffmpeg(args) -> None:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *args],
                       capture_output=True, creationflags=NO_WIN)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode("utf-8", "ignore")[-400:])


def make_clips(d: Path) -> dict:
    src = ["-f", "lavfi", "-i", "testsrc=size=640x360:rate=25", "-t", "90"]
    # keyint=125@25fps → 每 5s 一个关键帧；scenecut 关掉，免得多出不可预期的关键帧
    x264 = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-x264-params", "scenecut=0:keyint=125:min-keyint=125"]
    out = {}
    out["h264"] = d / "h264.mp4"
    ffmpeg([*src, *x264, "-movflags", "+faststart", str(out["h264"])])
    try:
        out["hevc"] = d / "hevc.mp4"
        ffmpeg([*src, "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-x265-params", "scenecut=0:keyint=125:min-keyint=125", str(out["hevc"])])
    except Exception as e:
        print(f"  （跳过 hevc 用例：{e}）")
    # 竖拍片：把旋转矩阵写进 tkhd（不重编码）
    for arg, deg in ROT_CASES:
        p = d / f"rot{arg}.mp4"
        try:
            ffmpeg(["-display_rotation", arg, "-i", str(out["h264"]), "-c", "copy", str(p)])
            out[f"rot{arg}"] = p
        except Exception as e:
            print(f"  （跳过旋转 {arg} 用例：{e}）")
    out["avi"] = d / "mpeg4.avi"
    ffmpeg([*src, "-c:v", "mpeg4", str(out["avi"])])
    out["txt"] = d / "notavideo.txt"
    out["txt"].write_text("这不是视频" * 100, encoding="utf-8")
    out["missing"] = d / "nope.mp4"
    return out


def ffprobe_keytimes(p: Path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
         "-show_entries", "frame=pts_time", "-of", "csv=p=0", str(p)],
        capture_output=True, creationflags=NO_WIN)
    out = []
    for line in r.stdout.decode("utf-8", "ignore").split("\n"):
        line = line.strip().rstrip(",")
        if line and line not in ("N/A",):
            try:
                out.append(float(line))
            except ValueError:
                pass
    return out


def targets_for(p: Path):
    info = V.probe(p, 60.0)
    times = V.target_times(info["duration"], {"max_frames": 120, "interval": 0.5}, info["fps"])
    gap = (times[-1] - times[0]) / (len(times) - 1) if len(times) > 1 else times[0] * 2.0
    half = max(0.5 / max(info["fps"], 1.0), 0.02)
    return info, times, max(gap / 2.0, half), half


def check_equivalent(p: Path, key: str) -> None:
    """逐像素比 + 去重后集合比。"""
    _info, times, half_kf, _ = targets_for(p)
    new = V._extract_key_direct(p, times, half_kf + 0.05, "cuda", 600.0)
    old = V._extract_planned(p, times, half_kf, half_kf + 0.05, "cuda", 600.0, True)
    if new is None:
        check(f"{key}: 快路径生效", False, "返回 None（不该回退）")
        return
    om = {round(t, 3): i for t, i in old}
    nm = {round(t, 3): i for t, i in new}
    common = set(om) & set(nm)
    same_px = sum(1 for t in common if om[t].tobytes() == nm[t].tobytes())
    check(f"{key}: 共有 {len(common)} 点上像素全等（{len(new)} 帧 vs {len(old)} 帧）",
          same_px == len(common) and len(common) > 0, f"全等={same_px}/{len(common)}")
    dn = {(round(t, 3), h) for t, _, h in V._dedup(new, 4)}
    do = {(round(t, 3), h) for t, _, h in V._dedup(old, 4)}
    check(f"{key}: 去重后帧集合完全一致（{len(dn)} 帧）", dn == do,
          f"仅新={sorted(dn - do)[:2]} 仅旧={sorted(do - dn)[:2]}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="kfdirect_"))
    try:
        print("生成合成素材 …")
        clips = make_clips(tmp)

        print("\n[1] 索引解析")
        for key in ("h264", "hevc"):
            p = clips.get(key)
            if not p:
                continue
            idx = mp4kf.open_index(p)
            check(f"{key}: open_index 成功且 codec 正确",
                  idx is not None and idx.codec == key, f"→ {idx and idx.codec}")
            if idx is None:
                continue
            ref = sorted(ffprobe_keytimes(p))
            same = (len(ref) == len(idx.times)
                    and all(abs(a - b) <= 1e-3 for a, b in zip(ref, idx.times)))
            check(f"{key}: 关键帧 {len(idx.times)} 个，与 ffprobe 逐值一致（{len(ref)} 个）",
                  same, f"ffprobe={ref[:4]} idx={idx.times[:4]}")
            check(f"{key}: 无旋转矩阵 → rotate=0", idx.rotate == 0, f"→ {idx.rotate}")

        print("\n[2] 画面等价（快路径 vs 现行关键帧采样，逐像素）")
        for key in ("h264", "hevc"):
            if clips.get(key):
                check_equivalent(clips[key], key)

        print("\n[3] 旋转矩阵（竖拍片必须转正）")
        for arg, deg in ROT_CASES:
            p = clips.get(f"rot{arg}")
            if not p:
                continue
            idx = mp4kf.open_index(p)
            check(f"display_rotation={arg} → 索引 rotate={deg}",
                  idx is not None and idx.rotate == deg, f"→ {idx and idx.rotate}")
            check_equivalent(p, f"rot{arg}")

        print("\n[4] 不支持 / 异常输入一律回退（返回 None，不抛）")
        check("avi/mpeg4 → None", mp4kf.open_index(clips["avi"]) is None)
        check("文本文件 → None", mp4kf.open_index(clips["txt"]) is None)
        check("不存在的路径 → None", mp4kf.open_index(clips["missing"]) is None)
        check("目录 → None", mp4kf.open_index(tmp) is None)

        trunc = tmp / "trunc.mp4"
        with open(clips["h264"], "rb") as f:
            trunc.write_bytes(f.read(150 * 1024))
        _info, times, half_kf, _ = targets_for(clips["h264"])
        try:
            got = V._extract_key_direct(trunc, times, half_kf + 0.05, "cuda", 300.0)
            check("截断的 mp4 → 返回 None 且不抛异常", got is None, f"→ {type(got).__name__}")
        except Exception as e:
            check("截断的 mp4 → 返回 None 且不抛异常", False, f"{type(e).__name__}: {e}")

        print("\n[5] 端到端回退与门槛")
        p = clips["h264"]
        info, times, _, _ = targets_for(p)

        calls = {"n": 0}
        orig_direct = V._extract_key_direct

        def spy(*a, **kw):
            calls["n"] += 1
            return orig_direct(*a, **kw)

        V._extract_key_direct = spy
        try:
            fr = V.extract_frames(p, times, info["fps"], "cuda", 4, 600.0, 12.0)  # 假装 12s
            check("时长 12s：不尝试快路径，仍出帧", calls["n"] == 0 and len(fr) > 0,
                  f"尝试 {calls['n']} 次，出帧 {len(fr)}")
            calls["n"] = 0
            fr2 = V.extract_frames(p, times, info["fps"], "cuda", 4, 600.0, info["duration"])
            check("时长 90s：确实走了快路径，出帧", calls["n"] == 1 and len(fr2) > 0,
                  f"尝试 {calls['n']} 次，出帧 {len(fr2)}")
        finally:
            V._extract_key_direct = orig_direct

        orig_cap = V._FAST_MAX_BYTES
        V._FAST_MAX_BYTES = 1
        try:
            fr3 = V.extract_frames(p, times, info["fps"], "cuda", 4, 600.0, info["duration"])
            check("关键帧字节超限：回退通用路径，仍出帧", len(fr3) > 0, f"出帧 {len(fr3)}")
        finally:
            V._FAST_MAX_BYTES = orig_cap

        orig_open = mp4kf.open_index

        def boom(*a, **kw):
            raise RuntimeError("模拟解析炸了")

        mp4kf.open_index = boom
        try:
            fr4 = V.extract_frames(p, times, info["fps"], "cuda", 4, 600.0, info["duration"])
            check("索引解析抛异常：回退通用路径，仍出帧", len(fr4) > 0, f"出帧 {len(fr4)}")
        finally:
            mp4kf.open_index = orig_open

        V._FAST_MAX_BYTES = 1
        try:
            a = V.extract_frames(p, times, info["fps"], "cuda", 4, 600.0, info["duration"])
        finally:
            V._FAST_MAX_BYTES = orig_cap
        b = V.extract_frames(p, times, info["fps"], "cuda", 4, 600.0, info["duration"])
        check("回退产物与快路径产物帧集合一致",
              {round(x[0], 3) for x in a} == {round(x[0], 3) for x in b}
              and {x[2] for x in a} == {x[2] for x in b},
              f"{len(a)} 帧 vs {len(b)} 帧")

        print("\n[6] ctts 前导偏移归一化（ffmpeg 会把整轨平移到最早一帧 = 0）")
        check("整段 2000 tick 前导 → 平移 2000",
              mp4kf._min_pts_shift([(1, 1000)] * 3, [(1, 2000)] * 3) == 2000)
        check("多段 ctts 取最早（500）",
              mp4kf._min_pts_shift([(100, 1000)], [(1, 500), (1, 200), (1, 900), (97, 0)]) == 500)
        check("多段 stts 下指针推进正确（100）",
              mp4kf._min_pts_shift([(2, 500), (3, 1000)], [(3, 100), (2, 0)]) == 100)
        check("没有 ctts → 不平移", mp4kf._min_pts_shift([(10, 1000)], None) == 0)

        print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
        return 1 if FAIL else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
