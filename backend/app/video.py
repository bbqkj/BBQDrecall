"""视频抽帧：按时长均匀采样 + 目标帧提取。

只用 ffmpeg / ffprobe，不引入 opencv、PySceneDetect：
  1) probe()          取时长/帧率/分辨率/编码（2026-10-14 起先直读 MP4 头，秒掉 ffprobe 进程；
                      不是 MP4/MOV 或读不到时静默回退 ffprobe）
  2) target_times()   按时长均摊：间隔 = video.interval（默认 0.5s），点数上限 max_frames
  3) extract_frames() 默认「关键帧采样」：只解关键帧（-skip_frame nokey），每个目标
                      点认领离它最近的关键帧——解码量从整片降到几十~几百帧，
                      长视频快一个数量级（2026-09-28 实测）；每批还带 -ss/-t 把读取
                      范围限在本批窗口覆盖的那段时间，不再整片扫包（2026-09-29）。
                      短视频（<30s）关键帧太密、大概率凑不够帧数，直连全量路径；
                      关键帧太少或解码失败时同样回退旧的全量抽帧
  4) phash 去重       同一个视频里汉明距离 ≤ 阈值的帧只留第一张

为什么默认走关键帧采样 vs「直读关键帧样本」（2026-10-14 新增快路径）：
  关键帧采样只解关键帧，但仍要把整片**解复用**一遍——4.61GB/1826s 的片子实测 6.89s，
  其中 5.05s 是「把全片读一遍」的物理下限，调 ffmpeg 参数榨不动。所以补了一条
  「直读」快路径（见 _extract_key_direct / mp4kf.py）：读 MP4 索引拿到关键帧的样本号，
  只 seek 读这些样本的字节（同一素材共 41.4MB）拼成 Annex-B 裸流，交一条 ffmpeg 解码，
  端到端 6.89s → 1.15s，出图与全片扫描逐张一致（phash 全等）。
  代价是有一条硬性前提：容器必须是 MP4/MOV、编码必须是 h264/hevc 且带 avcC/hvcC。
  所以它只是**快路径**：时长不够（小视频收益为负）、格式不支持、解析/解码任何一步出问题、
  或出图数对不上，都会静默回退到下面这条通用路径，覆盖不退化。

为什么移除场景切点检测（2026-09-28 实测后删除）：
  本库是「帧级向量检索」，只关心抽到的帧覆盖了多少不同画面，与帧是否卡在镜头边界上
  无关。实测长视频切点检测占单视频耗时 ~55%，却只找到 0~1 个切点，还会把均匀兜底
  关掉（63min 的片只入库 5 帧）；短视频切点正常，但均匀采样 + phash 去重的帧数/覆盖
  与它相当且更便宜。故整条链路改为均匀采样。

为什么默认走关键帧采样（2026-09-28 实测后启用）：
  关键帧本身就是完整画面，跳过 P/B 帧不影响「取到的画面」。待索引队列实测：大文件
  （>100MB）关键帧间隔中位 4~10s、全片只有 50~408 个关键帧，只解关键帧把「1.5GB/34min」
  文件从 ~60-70s 降到 ~5s；小视频关键帧密（0.5~2s）收益小但不亏。采样点取「离目标最近的
  关键帧」（偏差几秒），对帧级检索（找画面出现过）等价——均匀铺满全片的性质不变。

显存纪律：抽帧阶段只跑 nvdec，抽完交回 CLIP 编码，两者不并发（4GB 显存不够同时开）。
"""

from __future__ import annotations

import bisect
import json
import logging
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from PIL import Image

from . import mp4kf
from .embed import hamming, phash

log = logging.getLogger("drecall.video")

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_FRAME_SIDE = 224
_FRAME_BYTES = _FRAME_SIDE * _FRAME_SIDE * 3
_DEFAULT_FPS = 25.0

_PTS_RE = re.compile(r"pts_time:(-?[0-9]+(?:\.[0-9]+)?)")


# ---------------- 进程小工具 ----------------

def _hw_args(hwaccel: str) -> List[str]:
    hw = str(hwaccel or "").strip().lower()
    if hw in ("", "none", "off", "cpu"):
        return []
    return ["-hwaccel", hw]


def _popen_read(cmd: Sequence[str], timeout: float) -> Tuple[int, bytes, bytes]:
    """跑一个进程并把 stdout/stderr 都用线程读完，避免管道写满互相卡死。"""
    p = subprocess.Popen(
        list(cmd), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=_CREATE_NO_WINDOW,
    )
    buf_out = bytearray()
    buf_err = bytearray()

    def reader(stream, buf: bytearray) -> None:
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                buf += chunk
        except Exception:  # 进程被杀时读管道会抛，忽略
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=reader, args=(p.stdout, buf_out), daemon=True)
    t_err = threading.Thread(target=reader, args=(p.stderr, buf_err), daemon=True)
    t_out.start()
    t_err.start()
    try:
        p.wait(timeout=max(5.0, float(timeout)))
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
        raise RuntimeError(f"ffmpeg 超时（>{timeout:.0f}s）")
    t_out.join(10)
    t_err.join(10)
    return p.returncode, bytes(buf_out), bytes(buf_err)


def _popen_feed(cmd: Sequence[str], data: bytes, timeout: float) -> Tuple[int, bytes, bytes]:
    """跑一个进程、把 data 从 stdin 喂进去，同时用线程读完 stdout/stderr。

    给「直读关键帧样本」的快路径用：拼好的 Annex-B 裸流是几十 MB，直接 write 到管道
    会堵（ffmpeg 那边同时在吐 rawvideo），所以写和读各占一个线程。
    """
    p = subprocess.Popen(
        list(cmd), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=_CREATE_NO_WINDOW,
    )

    def pump(stream, buf: bytearray) -> None:
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                buf += chunk
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def feed() -> None:
        try:
            p.stdin.write(data)
        except Exception:
            pass
        finally:
            try:
                p.stdin.close()
            except Exception:
                pass

    buf_out = bytearray()
    buf_err = bytearray()
    t_out = threading.Thread(target=pump, args=(p.stdout, buf_out), daemon=True)
    t_err = threading.Thread(target=pump, args=(p.stderr, buf_err), daemon=True)
    t_in = threading.Thread(target=feed, daemon=True)
    t_out.start()
    t_err.start()
    t_in.start()
    try:
        p.wait(timeout=max(5.0, float(timeout)))
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
        raise RuntimeError(f"ffmpeg 超时（>{timeout:.0f}s）")
    t_out.join(10)
    t_err.join(10)
    t_in.join(5)
    return p.returncode, bytes(buf_out), bytes(buf_err)


def _decode(choices: Sequence[str], make_cmd: Callable[[str], Sequence[str]], timeout: float) -> Tuple[bytes, bytes]:
    """先按配置的硬解跑；硬解失败（编码不支持/驱动拒绝）再退一次软解。"""
    last = ""
    for hw in choices:
        rc, out, err = _popen_read(make_cmd(hw), timeout)
        if rc == 0:
            return out, err
        last = err.decode("utf-8", "ignore")[-400:].strip()
        if hw and hw not in ("none", "cpu"):
            log.warning("硬件解码失败，回退软解：%s", last.replace("\n", " ")[:200])
    raise RuntimeError(f"ffmpeg 退出异常：{last}")


def _hw_choices(hwaccel: str) -> List[str]:
    hw = str(hwaccel or "").strip().lower()
    if hw in ("", "none", "off", "cpu"):
        return [""]
    return [hw, ""]


# ---------------- 探测 ----------------

def _parse_ratio(v: Any) -> Optional[float]:
    try:
        s = str(v or "")
        if "/" in s:
            a, b = s.split("/", 1)
            fa, fb = float(a), float(b)
            return fa / fb if fb else None
        f = float(s)
        return f if f > 0 else None
    except Exception:
        return None


def probe(path: Path, timeout: float = 60.0) -> Dict[str, Any]:
    """读时长/帧率/分辨率/编码。

    先试「直读 MP4 头」（mp4kf.open_media_info，毫秒级、不启进程，见 mp4kf）；不是
    MP4/MOV、缺头盒、编码不认得时静默回退 ffprobe。时长取不到时返回 0，交给上层兜底。
    """
    p = Path(path)
    info = mp4kf.open_media_info(p)
    if info is not None:
        return {
            "duration": float(info.duration),
            "fps": float(info.fps) or _DEFAULT_FPS,
            "width": int(info.width),
            "height": int(info.height),
            "codec": str(info.codec),
            "container": "",
        }
    cmd = [
        FFPROBE, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,width,height,avg_frame_rate,r_frame_rate,duration",
        "-show_entries", "format=duration,format_name",
        "-of", "json", str(p),
    ]
    pr = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=max(5.0, float(timeout)), creationflags=_CREATE_NO_WINDOW,
    )
    if pr.returncode != 0:
        raise RuntimeError(f"ffprobe 失败：{pr.stderr.decode('utf-8', 'ignore')[-300:].strip()}")
    data: Dict[str, Any] = json.loads(pr.stdout.decode("utf-8", "ignore") or "{}")
    st = (data.get("streams") or [{}])[0]
    fmt = data.get("format") or {}
    dur = 0.0
    for v in (fmt.get("duration"), st.get("duration")):
        try:
            if v and float(v) > 0:
                dur = float(v)
                break
        except Exception:
            continue
    fps = _parse_ratio(st.get("avg_frame_rate")) or _parse_ratio(st.get("r_frame_rate")) or _DEFAULT_FPS
    return {
        "duration": dur,
        "fps": fps,
        "width": int(st.get("width") or 0),
        "height": int(st.get("height") or 0),
        "codec": str(st.get("codec_name") or ""),
        "container": str(fmt.get("format_name") or ""),
    }


# ---------------- 目标时间点 ----------------

def target_times(duration: float, opts: Dict[str, Any], fps: float = _DEFAULT_FPS) -> List[float]:
    """按时长均匀铺点：间隔 = video.interval（默认 0.5s），点数上限 max_frames。

    短视频（15s）→ 每 0.5s 一帧；长视频（63min）→ 点数封顶后自动均摊（约 31s 一帧）。
    """
    dur = max(0.0, float(duration or 0.0))
    if dur <= 0:
        return []
    max_frames = max(1, int(opts.get("max_frames", 120)))
    interval = float(opts.get("interval", 0.5))
    n = 1 if interval <= 0 else min(max_frames, max(1, int(round(dur / interval)) or 1))
    times = [dur * (i + 0.5) / n for i in range(n)]

    # 太近的点合并（与帧率挂钩的保险）
    gap = max(0.08, 1.0 / max(1.0, float(fps)))
    out: List[float] = []
    for t in sorted(times):
        t = min(max(t, gap * 0.5), dur - gap * 0.5)
        if out and t - out[-1] < gap:
            continue
        out.append(t)
    return [round(t, 3) for t in out]


# ---------------- 取帧 ----------------

def _parse_pts(text: str) -> List[float]:
    return [float(m.group(1)) for m in _PTS_RE.finditer(text)]


# select 表达式里 between() 一多就解析失败（实测本机 ffmpeg：100 个能过、110 个报
# "Error while parsing expression ... Cannot allocate memory"），所以目标点分批跑。
# 60 是实测阈值的六折，给不同编码/帧率留余量。
_MAX_WINDOWS = 60
# 批次起点往前回退一点再 seek（seek 要落回关键帧，回退量只影响速度不影响结果）
_SEEK_PREROLL = 1.5
# 短视频（<30s）目标点距只有 0.5s、关键帧密度又高，关键帧采样大概率凑不够帧数
# （实测 15~30s 有 68%、3~15s 有 70% 回退），直接走全量路径，省掉白试一趟的 0.5~0.8s
_KEYFRAME_MIN_DURATION = 30.0


def _window_expr(targets: Sequence[float], half: float) -> str:
    return "+".join(
        "between(t,{:.3f},{:.3f})".format(max(0.0, t - half), t + half) for t in targets
    )


def _extract_batch(
    path: Path,
    targets: Sequence[float],
    half: float,
    hwaccel: str,
    timeout: float,
) -> Tuple[bytes, List[float]]:
    """跑一批目标点，返回 (rawvideo 字节, 每帧时间戳)。

    -ss/-t 把解码范围限制在这批目标点所在的时间段（否则每批都会解码到文件末尾）；
    -copyts 必须配着 -ss 用：保证 filter 里的 t 仍是绝对时间，时间戳不需要再换算。
    """
    vf = (
        f"select='{_window_expr(targets, half)}',"
        f"scale={_FRAME_SIDE}:{_FRAME_SIDE}:force_original_aspect_ratio=increase,"
        f"crop={_FRAME_SIDE}:{_FRAME_SIDE},showinfo"
    )
    base = max(0.0, float(targets[0]) - _SEEK_PREROLL)
    span = float(targets[-1]) + half + 0.5 - base

    def make_cmd(hw: str) -> List[str]:
        cmd = [FFMPEG, "-hide_banner", "-nostdin", *_hw_args(hw)]
        if base > 1.0:
            cmd += ["-ss", f"{base:.3f}"]
        # -t 一直带：批首就在文件开头时也要在批尾停住，否则会一路解到文件末尾
        cmd += ["-t", f"{span:.3f}", "-copyts"]
        return cmd + [
            "-i", str(path), "-an", "-sn", "-dn",
            "-vf", vf, "-fps_mode", "passthrough",
            "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
        ]

    raw, err = _decode(_hw_choices(hwaccel), make_cmd, timeout)
    return raw, _parse_pts(err.decode("utf-8", "ignore"))


def _extract_key_batch(
    path: Path,
    targets: Sequence[float],
    half: float,
    hwaccel: str,
    timeout: float,
) -> Tuple[bytes, List[float]]:
    """只解关键帧（-skip_frame nokey）：跳过 P/B 帧，非关键帧不进解码器。

    批内目标点是连续的一段，用 -ss/-t 把读取范围限在「本批窗口覆盖的那段时间」：
    批间是首尾相接的，不限制的话每一批都要把整个文件的包过一遍（长视频分两批＝
    整片读两遍，几 GB 的文件在机械盘上就是白白多读几十秒）。-ss 落点取
    「批首窗口左沿 - 1.5s」保证窗口内的关键帧一个都不漏；-copyts 保持容器原始
    时间戳，select 里的 t 仍是绝对时间，认领逻辑与旧路径完全一致。
    """
    vf = (
        f"select='{_window_expr(targets, half)}',"
        f"scale={_FRAME_SIDE}:{_FRAME_SIDE}:force_original_aspect_ratio=increase,"
        f"crop={_FRAME_SIDE}:{_FRAME_SIDE},showinfo"
    )
    base = max(0.0, float(targets[0]) - half - _SEEK_PREROLL)
    span = float(targets[-1]) + half + 0.5 - base

    def make_cmd(hw: str) -> List[str]:
        cmd = [FFMPEG, "-hide_banner", "-nostdin", *_hw_args(hw)]
        if base > 1.0:
            cmd += ["-ss", f"{base:.3f}"]
        # -t 一直带：批首就在文件开头时也要在批尾停住，否则会一路读到文件末尾
        cmd += ["-t", f"{span:.3f}"]
        return cmd + [
            "-skip_frame", "nokey", "-copyts",
            "-i", str(path), "-an", "-sn", "-dn",
            "-vf", vf, "-fps_mode", "passthrough",
            "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
        ]

    raw, err = _decode(_hw_choices(hwaccel), make_cmd, timeout)
    return raw, _parse_pts(err.decode("utf-8", "ignore"))


def _extract_planned(
    path: Path,
    targets: List[float],
    half: float,
    tol: float,
    hwaccel: str,
    timeout: float,
    keyframes: bool,
) -> List[Tuple[float, Image.Image]]:
    """按批取帧 → 按时间戳给目标点就近认领（同一目标点只留第一帧）。"""
    picks: List[Tuple[float, Image.Image]] = []
    taken: set = set()
    for start in range(0, len(targets), _MAX_WINDOWS):
        batch = targets[start : start + _MAX_WINDOWS]
        if keyframes:
            raw, pts = _extract_key_batch(path, batch, half, hwaccel, timeout)
        else:
            raw, pts = _extract_batch(path, batch, half, hwaccel, timeout)
        limit = min(len(raw) // _FRAME_BYTES, len(pts))
        for i in range(limit):
            t = pts[i]
            best = min(range(start, start + len(batch)), key=lambda j: abs(targets[j] - t))
            if best in taken or abs(targets[best] - t) > tol:
                continue  # 同一时间点只留第一帧；时间戳对不上的直接丢（VFR）
            taken.add(best)
            img = Image.frombytes(
                "RGB", (_FRAME_SIDE, _FRAME_SIDE), raw[i * _FRAME_BYTES : (i + 1) * _FRAME_BYTES]
            )
            picks.append((targets[best], img))
    return picks


# ============ 快路径：直读关键帧样本（mp4kf） ============

# 只在「读全片」这件事真的贵的时候才用快路径。短视频（<30s）本来就直连全量路径
# （见 _KEYFRAME_MIN_DURATION），这里与它对齐：时长未知（0）也走通用路径。
# 2026-10-14 端到端实测（快路径开 vs 关，帧集合逐张一致）：58s→3.2x、98s→5.1x、
# 129s→6.3x、138s→2.3x、328s→6.1x；8s/28s 因走全量路径两者相同（1.05x，即噪声）。
_FAST_MIN_DURATION = 30.0

# 直读要进内存的字节上限。超过就退回通用路径：全 I 帧/超高码率的片子，关键帧字节和
# 整片是一个量级，直读没有任何便宜可占，还要平白吃掉内存。
# ingest 默认 video_workers=4，最坏情况 4×256MB≈1GB，留得下；实测常见取值：
# 4.6GB/30min 的 h264 只要 41MB、1.6GB 的 hevc 约 149MB。
_FAST_MAX_BYTES = 256 * 1024 * 1024

_RAW_VIDEO_VF = (
    f"scale={_FRAME_SIDE}:{_FRAME_SIDE}:force_original_aspect_ratio=increase,"
    f"crop={_FRAME_SIDE}:{_FRAME_SIDE}"
)

# 旋转 → 滤镜。对应关系与 ffmpeg 读文件时的 autorotate 一致（见 mp4kf._read_rotation）：
# 不补这一步，竖拍手机视频会取到完全不同的画面（实测 phash 距离 30/64）。
_ROTATE_VF = {
    90: "transpose=1",        # 顺时针
    180: "hflip,vflip",
    270: "transpose=2",       # 逆时针
}


def _plan_keyframe_picks(
    kf_times: Sequence[float],
    kf_samples: Sequence[int],
    targets: Sequence[float],
    tol: float,
) -> Dict[int, Tuple[float, int]]:
    """关键帧 → 目标点认领表：{目标点下标: (关键帧时间, 样本号)}。

    与 _extract_planned(keyframes=True) 的规则逐条一致：按时间序走每个关键帧，找最近的
    目标点，同一目标点只留时间最早的那帧，超出容差的丢弃。旧路径用「窗口半宽 = 目标点
    间距一半、首尾相接」实现同一件事，这里直接按最近目标点算，结果等价。

    唯一的差别在**批边界**上：旧路径每批只在批内找最近目标点（_MAX_WINDOWS 个一批），
    于是正好落在两个批共享边界上的关键帧会被前后两批各认领一次——同一个目标点拿到同一
    张图，多出一帧重复画面。这里全程全局找最近点，不会重复认领。多出来的那一帧在
    _dedup 里本来就会被去掉（同图 → 汉明距离 0），所以最终入库的帧完全相同。

    前提：targets 必须是升序（extract_frames 传进来的就是排好序的）。
    """
    taken: Dict[int, Tuple[float, int]] = {}
    n = len(targets)
    if not n:
        return taken
    for t, sn in zip(kf_times, kf_samples):
        i = bisect.bisect_left(targets, t)
        if i <= 0:
            j = 0
        elif i >= n:
            j = n - 1
        else:
            # 等距时取小下标——与旧路径 min(range(...)) 的取法一致
            j = i - 1 if (t - targets[i - 1]) <= (targets[i] - t) else i
        if j in taken or abs(targets[j] - t) > tol:
            continue
        taken[j] = (float(t), int(sn))
    return taken


def _decode_stream(
    codec: str, stream: bytes, want: int, timeout: float, hwaccel: str, rotate: int = 0
) -> Optional[bytes]:
    """Annex-B 裸流从管道喂给 ffmpeg，解成 rgb24 rawvideo。

    硬解只在 **hevc** 上启用。实测（2026-10-14）：
      h264 软解 120 帧只用 0.8s，而 CUDA 初始化本身就要 ~0.3s —— 挂硬解反而更慢
      （4.6GB 的片子：软解 1.24s vs 硬解 1.55s）；
      hevc 软解同样 120 帧要 3.9s，不给硬解就会比现行方案还慢（实测到过 0.8x 的反例）。
    硬解跑挂了照样退一次软解；每次重试都要重发一遍 stream，所以它得一直在内存里。

    rotate 是显示的旋转角（0/90/180/270），必须照 ffmpeg 读文件时的 autorotate 补上，
    否则竖拍视频取到的是没转正的画面。
    """
    vf = _RAW_VIDEO_VF
    if rotate in _ROTATE_VF:
        vf = _ROTATE_VF[rotate] + "," + vf
    choices = _hw_choices(hwaccel) if codec == "hevc" else [""]
    last = ""
    for hw in choices:
        cmd = [FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", *_hw_args(hw),
               "-f", codec, "-i", "pipe:0",
               "-frames:v", str(int(want)), "-an", "-sn", "-dn",
               "-vf", vf, "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
        try:
            rc, out, err = _popen_feed(cmd, stream, timeout)
        except Exception as e:
            log.warning("关键帧直读解码异常，回退：%s", str(e).replace("\n", " ")[:200])
            return None
        if rc == 0:
            return out
        last = err.decode("utf-8", "ignore")[-300:].strip()
        if hw and hw not in ("none", "cpu"):
            log.warning("关键帧直读硬解失败，回退软解：%s", last.replace("\n", " ")[:160])
    log.warning("关键帧直读解码失败，回退通用路径：%s", last.replace("\n", " ")[:200])
    return None


def _extract_key_direct(
    path: Path,
    targets: Sequence[float],
    tol: float,
    hwaccel: str,
    timeout: float,
) -> Optional[List[Tuple[float, Image.Image]]]:
    """快路径：直读关键帧样本 → 一条 ffmpeg 解码。

    任何一步不成立（非 MP4/MOV、非 h264/hevc、缺 avcC/hvcC、表对不上、要读的字节太多、
    解码失败、出图数对不上）都返回 None，由调用方回退通用路径。
    """
    idx = mp4kf.open_index(path)
    if idx is None:
        return None
    plan = _plan_keyframe_picks(idx.times, idx.samples, targets, tol)
    if not plan:
        return None
    order = sorted(plan)                                   # 按目标点下标 == 时间升序
    need = [plan[j][1] for j in order]
    nbytes = idx.bytes_of(need)
    if nbytes < 0:
        return None
    if nbytes > _FAST_MAX_BYTES:
        # 关键帧字节也很大（全 I 帧 / 高码率）时，直读要进内存的量和整片一个量级，
        # 不如按顺序解复用——直接交回通用路径。
        log.info("关键帧样本 %.0f MB 偏大，不走直读", nbytes / 1e6)
        return None
    stream = idx.annexb_for(need)
    if not stream:
        return None
    raw = _decode_stream(idx.codec, stream, len(order), timeout, hwaccel, idx.rotate)
    if not raw:
        return None
    got = len(raw) // _FRAME_BYTES
    if got != len(order):                                  # 出图数对不上就不敢认领
        log.warning("关键帧直读出图 %d 帧（预期 %d），回退通用路径", got, len(order))
        return None
    return [
        (
            float(targets[j]),
            Image.frombytes(
                "RGB", (_FRAME_SIDE, _FRAME_SIDE),
                raw[k * _FRAME_BYTES : (k + 1) * _FRAME_BYTES],
            ),
        )
        for k, j in enumerate(order)
    ]


def _dedup(
    picks: Sequence[Tuple[float, Image.Image]], dedup_hamming: int
) -> List[Tuple[float, Image.Image, str]]:
    """phash 去重：同一个视频里汉明距离 ≤ 阈值的帧只留第一张。"""
    frames: List[Tuple[float, Image.Image, str]] = []
    hashes: List[str] = []
    for ts, img in picks:
        h = phash(img)
        if any(hamming(h, old) <= int(dedup_hamming) for old in hashes):
            continue
        hashes.append(h)
        frames.append((ts, img, h))
    return frames


def extract_frames(
    path: Path,
    times: Sequence[float],
    fps: float = _DEFAULT_FPS,
    hwaccel: str = "cuda",
    dedup_hamming: int = 4,
    timeout: float = 1800.0,
    duration: float = 0.0,
) -> List[Tuple[float, Image.Image, str]]:
    """取出目标时间点附近的帧 → [(时间点, PIL 图, phash)]，已按 phash 去重。

    默认「关键帧采样」：每个目标点认领离它最近的关键帧（窗口宽度取目标点间距的一半，
    首尾相接铺满全片，每个关键帧都落进某个窗口）。取帧时刻有几秒偏差，但采样点仍均匀
    铺满全片，对帧级检索等价，解码量大减。

    时长够（≥ _FAST_MIN_DURATION）时先试「直读关键帧样本」快路径：读 MP4 索引拿到这些
    关键帧的样本号，只 seek 读它们的字节拼成裸流交给一条 ffmpeg（见 _extract_key_direct）。
    它快得多但前提很硬（MP4/MOV + h264/hevc + avcC/hvcC），所以只是**快路径**：
    不支持、解析/解码出岔子、要读的字节过多，都会静默回退到下面的通用路径。
    短视频（< _KEYFRAME_MIN_DURATION）关键帧采样几乎注定凑不够帧数，直接走全量路径；
    关键帧太少（或解码失败）时同样回退全量抽帧，保证覆盖不退化。
    """
    targets = sorted(float(t) for t in times)
    if not targets:
        return []
    half = max(0.5 / max(float(fps), 1.0), 0.02)
    tol = max(half * 3.0, 0.10)

    if len(targets) > 1:
        gap = (targets[-1] - targets[0]) / (len(targets) - 1)
    else:
        gap = targets[0] * 2.0
    half_kf = max(gap / 2.0, half)
    floor = max(2, min(10, len(targets) // 4))
    short = 0.0 < float(duration) < _KEYFRAME_MIN_DURATION

    picks: List[Tuple[float, Image.Image]] = []
    if not short:
        # 快路径：直读关键帧样本（只读关键帧字节 + 一条 ffmpeg）。时长不够、
        # 格式不支持、解析或解码出任何岔子都返回 None，下面照旧走通用路径。
        if float(duration) >= _FAST_MIN_DURATION:
            try:
                picks = _extract_key_direct(path, targets, half_kf + 0.05, hwaccel, timeout) or []
            except Exception as e:
                log.warning("关键帧直读失败，回退关键帧采样：%s", str(e).replace("\n", " ")[:200])
                picks = []
        if not picks:
            try:
                picks = _extract_planned(path, targets, half_kf, half_kf + 0.05, hwaccel, timeout, True)
            except Exception as e:  # 老编码/怪容器解不出关键帧时仍走全量路径
                log.warning("关键帧采样失败，回退全量抽帧：%s", str(e).replace("\n", " ")[:200])
    if len(picks) < floor:
        if picks:
            log.info("关键帧采样仅 %d 帧（目标 %d 个），回退全量抽帧", len(picks), len(targets))
        picks = _extract_planned(path, targets, half, tol, hwaccel, timeout, False)
    return _dedup(picks, dedup_hamming)


# ---------------- 对外主入口 ----------------

def extract(path: Path, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """probe → 均匀目标时间 → 取帧去重。返回结果与各阶段耗时。"""
    v = dict(cfg.get("video") or {})
    timeout = float(v.get("timeout", 1800))
    hwaccel = str(v.get("hwaccel", "cuda"))
    p = Path(path)

    t0 = time.time()
    info = probe(p, min(timeout, 120))
    t_probe = time.time() - t0

    times = target_times(info["duration"], v, info["fps"])

    t1 = time.time()
    frames = extract_frames(
        p, times, info["fps"], hwaccel, v.get("dedup_hamming", 4), timeout, info["duration"]
    )
    t_frames = time.time() - t1

    log.info(
        "%s：%.1fs %dx%d %s，目标 %d 个，入库 %d 帧（取帧 %.1fs）",
        p.name, info["duration"], info["width"], info["height"], info["codec"],
        len(times), len(frames), t_frames,
    )
    return {
        "info": info,
        "times": times,
        "frames": frames,
        "seconds": {
            "probe": round(t_probe, 2),
            "frames": round(t_frames, 2),
            "total": round(time.time() - t0, 2),
        },
    }