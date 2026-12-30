# -*- coding: utf-8 -*-
"""MP4 关键帧索引直读（移植自 ffm-modern/Services/Mp4KeyframeIndex.cs，并加了样本直读）。

为什么需要它（2026-10-14 在 4.61GB/1826s 的真实片子上实测）：
  现行「关键帧采样」（-skip_frame nokey）虽然只解关键帧，但仍要把整片**解复用**一遍
  —— 实测 6.89s，其中 5.05s 是「把全片读一遍」的物理下限，调 ffmpeg 参数榨不动。
  本模块换一种读法：
    stss            → 关键帧的样本号（不用解码、不用扫包）
    stts/ctts/elst  → 样本号 → 显示时间（语义同 ffprobe pts_time，实测逐值一致）
    stsz/stsc/stco  → 直接 seek 读出这些样本的字节（4.61GB 的片子只有 41.4MB）
    avcC/hvcC       → Annex-B 前缀 + 按 length-prefix 拆 NAL，拼成裸流
    → 一条 ffmpeg 从管道解码出图
  同一素材端到端 6.89s → 1.15s，出图与全片扫描逐张一致（phash 全等）。

适用范围（其余一律由调用方回退现行方案，见 video.py）：
  容器 MP4/MOV（有 moov/stbl 结构）、编码 h264/hevc 且带 avcC/hvcC。
  任何解析异常 / 缺盒子 / 不认识的样本条目类型 → 一律返回 None，不抛。

纯标准库，不依赖 ffmpeg/ffprobe（只在末尾拼流解码时才用 ffmpeg）。
"""

from __future__ import annotations

import bisect
import math
import struct
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# 需要下潜查找的容器盒（其它盒子一律当叶子，不递归）
_CONTAINERS = {"moov", "trak", "mdia", "minf", "stbl", "edts", "dinf", "udta"}

# 单个盒子读进内存的上限（stco/stsz 都可能几 MB；再大说明文件异常，直接放弃）
_MAX_BOX_BYTES = 64 * 1024 * 1024

# 样本条目类型 → 编码（也决定了 ffmpeg 的 -f 参数与配置盒名）
_CODEC_BY_ENTRY = {"avc1": "h264", "avc3": "h264", "hvc1": "hevc", "hev1": "hevc"}
_CONF_BOX = {"h264": "avcC", "hevc": "hvcC"}

# 读元信息时用的「样本条目类型 → ffprobe 的 codec_name」映射：比 _CODEC_BY_ENTRY 宽，
# 因为探时长/分辨率不需要 avcC/hvcC，其它编码也认得出来（名字与 ffprobe 保持一致）。
_CODEC_NAME = dict(_CODEC_BY_ENTRY)
_CODEC_NAME.update({
    "av01": "av1", "vp08": "vp8", "vp09": "vp9", "mp4v": "mpeg4",
    "ap4h": "prores", "ap4x": "prores", "apch": "prores", "apcn": "prores",
    "apcs": "prores", "apco": "prores", "s263": "h263", "cvid": "cinepak",
})

# 元信息只认这几种「视频轨」容器：其余（纯音频 trak / 字幕 trak）跳过
_VIDEO_ENTRY_EXCLUDE = {"text", "tx3g", "sbtl", "subt", "mp4s", "meta"}
# VisualSampleEntry 的固定头长度（含 8 字节盒头：6 reserved + 2 data_ref_idx + 70）
_VISUAL_ENTRY_HEADER = 78


# ---------------- 盒子解析 ----------------

def _read_boxes(f, start: int, end: int) -> List[Tuple[str, int, int]]:
    """读 [start,end) 内的同级盒子 → [(type, payload_start, box_end)]。"""
    out: List[Tuple[str, int, int]] = []
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        hdr = f.read(8)
        if len(hdr) < 8:
            break
        size = struct.unpack(">I", hdr[:4])[0]
        try:
            typ = hdr[4:8].decode("latin1")
        except Exception:
            break
        header = 8
        if size == 1:                      # 64 位长度
            ext = f.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            header = 16
        elif size == 0:                    # 一直到父盒末尾
            size = end - pos
        if size < header:
            break
        box_end = min(pos + size, end)
        out.append((typ, pos + header, box_end))
        pos = box_end
    return out


def _find_box(f, parent: Tuple[str, int, int], typ: str, depth: int = 0):
    """深度优先找第一个 typ 盒子（只在 _CONTAINERS 里下潜）。"""
    if depth > 10:
        return None
    for t, p, e in _read_boxes(f, parent[1], parent[2]):
        if t == typ:
            return (t, p, e)
        if t in _CONTAINERS:
            hit = _find_box(f, (t, p, e), typ, depth + 1)
            if hit:
                return hit
    return None


def _payload(f, box) -> Optional[bytes]:
    if box is None:
        return None
    size = box[2] - box[1]
    if size <= 0 or size > _MAX_BOX_BYTES:
        return None
    f.seek(box[1])
    return f.read(size)


def _read_rotation(f, trak) -> Optional[int]:
    """tkhd 的显示矩阵 → ffmpeg autorotate 要转的角度（0/90/180/270）。

    手机竖拍的片子把画面转 90° 存在 tkhd 矩阵里，ffmpeg 读文件时会自动转正（autorotate）。
    直读路径喂的是裸流、没有容器头，**不补这一步就会取到完全不同的画面**
    （2026-10-14 实测：3840x2160 + matrix 转 90° 的片子，不补旋转时与旧路径 phash
    距离约 30/64，即两张不相干的图）。

    角度按 ffmpeg 的算法算（等价 av_display_rotation_get 取负）：
    theta = atan2(b, a)。实测 theta=90 对应 `transpose=1`(clock)、180 对应 hflip,vflip、
    270 对应 `transpose=2`(cclock)——已在带 -90° 矩阵的真实片子上验证到逐像素全等。
    解析不出来一律返回 None，调用方据此放弃直读、回退旧方案（绝不猜）。
    """
    d = _payload(f, _find_box(f, trak, "tkhd"))
    if not d or len(d) < 4:
        return None
    base = 4 + (32 if d[0] == 1 else 20) + 16      # ver/flags + 时长等字段 + 8+2+2+2+2
    if len(d) < base + 8:
        return None

    def fp(off: int) -> float:                     # 16.16 定点 → 浮点
        return struct.unpack(">i", d[off:off + 4])[0] / 65536.0

    a, b = fp(base), fp(base + 4)
    if a == 0.0 and b == 0.0:
        return None                                # 退化矩阵：不敢当 0° 处理
    theta = math.degrees(math.atan2(b, a))
    for deg in (0, 90, 180, 270):
        if abs(((theta - deg + 180) % 360) - 180) < 0.5:
            return deg
    # 非 90° 整数倍（斜切/翻转组合）：直读路径没有对应的简单滤镜，交回旧方案
    return None


def _min_pts_shift(stts: List[Tuple[int, int]], ctts: Optional[List[Tuple[int, int]]]) -> int:
    """整轨最早的显示时间（= min(dts + ctts)）。

    ffmpeg 会把时间轴整体平移，让最早一帧落在 0；带 B 帧前导的片子（ctts 全是非零偏移）
    不补这一步就会整体偏几十毫秒，跨到目标点窗口边界上时会选到相邻的关键帧
    （2026-10-14 实测：ctts 前导 1999 tick / 60000 = 0.0333s，导致 120 个采样点里
    有 4 个取到了旁边一帧；减掉后与 ffprobe 逐值一致，误差 1e-6）。

    没有 ctts 时 dts 从 0 开始，最早必然为 0，直接返回 0。
    """
    if not ctts:
        return 0
    best: Optional[int] = None
    ri = run_start = run_time = 0
    cstart = 0
    for cnt, off in ctts:
        while ri < len(stts) and cstart >= run_start + stts[ri][0]:
            run_start += stts[ri][0]
            run_time += stts[ri][0] * stts[ri][1]
            ri += 1
        if ri >= len(stts):
            break
        # 同一个 ctts 段内 dts 递增，最早的一帧就在段首
        v = run_time + (cstart - run_start) * stts[ri][1] + off
        best = v if best is None else min(best, v)
        cstart += cnt
    return int(best or 0)


def _hdlr_type(f, trak) -> Optional[str]:
    d = _payload(f, _find_box(f, trak, "hdlr"))
    if not d or len(d) < 12:
        return None
    return d[8:12].decode("latin1", "replace")


def _timescale(d: Optional[bytes]) -> int:
    if not d or len(d) < 4:
        return 0
    if d[0] == 1:
        return struct.unpack(">I", d[20:24])[0] if len(d) >= 24 else 0
    return struct.unpack(">I", d[12:16])[0] if len(d) >= 16 else 0


def _mvhd_duration(d: Optional[bytes]) -> Tuple[int, int]:
    """mvhd → (timescale, duration)。时长单位是 timescale，与 ffprobe 的
    `format.duration` 同源（ffprobe 在 MP4 上就是拿 mvhd）。

    v1 版字段更长：ver/flags(4) + created(8) + modified(8) → timescale@20、duration@24；
    v0：ver/flags(4) + created(4) + modified(4) → timescale@12、duration@16。
    duration 为 0 或 0xFFFFFFFF（fragmented MP4 的「未知」）一律当拿不到，交回 ffprobe。
    """
    if not d or len(d) < 20:
        return 0, 0
    if d[0] == 1:
        if len(d) < 32:
            return 0, 0
        ts = struct.unpack(">I", d[20:24])[0]
        dur = struct.unpack(">Q", d[24:32])[0]
    else:
        ts = struct.unpack(">I", d[12:16])[0]
        dur = struct.unpack(">I", d[16:20])[0]
    return int(ts), int(dur)


def _fps_from_stts(stts: List[Tuple[int, int]], timescale: int) -> float:
    """平均帧率 = 样本数 / (总时长/时基)，等价 ffprobe 的 avg_frame_rate。

    取不到（stts 空 / mdhd 时基为 0）返回 0，调用方回落到默认帧率。
    """
    if not stts or timescale <= 0:
        return 0.0
    n = sum(c for c, _ in stts)
    ticks = sum(c * d for c, d in stts)
    if n <= 0 or ticks <= 0:
        return 0.0
    return n * timescale / ticks


def _read_elst(d: Optional[bytes]) -> Tuple[int, int]:
    """→ (media_time, empty_delay)：空编辑段（media_time<0）要算进时间偏移。"""
    if not d or len(d) < 8:
        return 0, 0
    v1 = d[0] == 1
    count = struct.unpack(">I", d[4:8])[0]
    entry = 20 if v1 else 12
    o = 8
    empty = 0
    for _ in range(count):
        if o + entry > len(d):
            break
        if v1:
            segdur = struct.unpack(">Q", d[o:o + 8])[0]
            mt = struct.unpack(">q", d[o + 8:o + 16])[0]
        else:
            segdur = struct.unpack(">I", d[o:o + 4])[0]
            mt = struct.unpack(">i", d[o + 4:o + 8])[0]
        if mt < 0:
            empty += segdur
        else:
            return mt, empty
        o += entry
    return 0, empty


def _read_stts(d: Optional[bytes]) -> Optional[List[Tuple[int, int]]]:
    if not d or len(d) < 8:
        return None
    count = struct.unpack(">I", d[4:8])[0]
    if count > (len(d) - 8) // 8:
        return None
    return [struct.unpack(">II", d[8 + i * 8:16 + i * 8]) for i in range(count)]


def _read_ctts(d: Optional[bytes]) -> Optional[List[Tuple[int, int]]]:
    if not d or len(d) < 8:
        return None
    count = struct.unpack(">I", d[4:8])[0]
    if count > (len(d) - 8) // 8:
        return None
    signed = d[0] == 1
    return [
        struct.unpack(">Ii" if signed else ">II", d[8 + i * 8:16 + i * 8])
        for i in range(count)
    ]


def _read_stss(d: Optional[bytes]) -> Optional[List[int]]:
    if not d or len(d) < 8:
        return None
    count = struct.unpack(">I", d[4:8])[0]
    if count > (len(d) - 8) // 4:
        return None
    return list(struct.unpack(">%dI" % count, d[8:8 + count * 4]))


# ---------------- 配置盒 → Annex-B 前缀 ----------------

def _avcc_prefix(conf: bytes) -> Tuple[Optional[bytes], int]:
    """avcC → (SPS+PPS 的 Annex-B 前缀, NAL 长度字段字节数)。"""
    if len(conf) < 7:
        return None, 0
    lensize = (conf[4] & 0x03) + 1
    o = 5
    num_sps = conf[o] & 0x1F
    o += 1
    out = bytearray()
    for _ in range(num_sps):
        if o + 2 > len(conf):
            return None, 0
        l = struct.unpack(">H", conf[o:o + 2])[0]
        out += b"\x00\x00\x00\x01" + conf[o + 2:o + 2 + l]
        o += 2 + l
    if o >= len(conf):
        return None, 0
    num_pps = conf[o]
    o += 1
    for _ in range(num_pps):
        if o + 2 > len(conf):
            return None, 0
        l = struct.unpack(">H", conf[o:o + 2])[0]
        out += b"\x00\x00\x00\x01" + conf[o + 2:o + 2 + l]
        o += 2 + l
    return (bytes(out) or None), lensize


def _hvcc_prefix(conf: bytes) -> Tuple[Optional[bytes], int]:
    """hvcC → (VPS+SPS+PPS 的 Annex-B 前缀, NAL 长度字段字节数)。"""
    if len(conf) < 23:
        return None, 0
    lensize = (conf[21] & 0x03) + 1
    num_arrays = conf[22]
    o = 23
    out = bytearray()
    for _ in range(num_arrays):
        if o + 3 > len(conf):
            return None, 0
        o += 1                                        # array_completeness + nal_unit_type
        n = struct.unpack(">H", conf[o:o + 2])[0]
        o += 2
        for _ in range(n):
            if o + 2 > len(conf):
                return None, 0
            l = struct.unpack(">H", conf[o:o + 2])[0]
            out += b"\x00\x00\x00\x01" + conf[o + 2:o + 2 + l]
            o += 2 + l
    return (bytes(out) or None), lensize


# ---------------- 对外：关键帧索引 ----------------

class Mp4KeyIndex:
    """一个 MP4/MOV 视频轨的关键帧索引，解析一次即可反复用。

    times/samples 一一对应，按时间升序：第 i 个关键帧在 samples[i] 号样本、
    times[i] 秒（显示时间，语义同 ffprobe pts_time）。
    """

    __slots__ = ("path", "codec", "times", "samples", "prefix", "length_size",
                 "rotate", "_sizes", "_chunks", "_starts")

    def __init__(self, path, codec, times, samples, prefix, length_size,
                 sizes, chunks, starts, rotate=0):
        self.path = path
        self.codec = codec
        self.times = times
        self.samples = samples
        self.prefix = prefix
        self.length_size = length_size
        self.rotate = rotate
        self._sizes = sizes
        self._chunks = chunks
        self._starts = starts

    # -- 样本号 → 样本在文件里的绝对偏移 --
    def _offset_of(self, sample_no: int) -> Optional[int]:
        idx = sample_no - 1
        if idx < 0 or idx >= len(self._sizes):
            return None
        ci = bisect.bisect_right(self._starts, idx) - 1
        if ci < 0 or ci >= len(self._chunks):
            return None
        off = self._chunks[ci]
        for k in range(self._starts[ci], idx):
            off += self._sizes[k]
        return off

    def bytes_of(self, sample_numbers: Sequence[int]) -> int:
        """这些样本的原始字节合计（用于决定值不值得直读，不真的读盘）。"""
        tot = 0
        for sn in sample_numbers:
            if sn < 1 or sn > len(self._sizes):
                return -1
            tot += self._sizes[sn - 1]
        return tot

    def annexb_for(self, sample_numbers: Sequence[int]) -> Optional[bytes]:
        """把指定样本按 Annex-B（每帧前带 SPS/PPS）拼成一条裸流。"""
        stream = bytearray()
        lensize = self.length_size
        f = None
        try:
            f = open(self.path, "rb")
            for sn in sample_numbers:
                off = self._offset_of(sn)
                if off is None:
                    return None
                size = self._sizes[sn - 1]
                f.seek(off)
                sample = f.read(size)
                if len(sample) != size:
                    return None
                stream += self.prefix
                p = 0
                while p + lensize <= len(sample):
                    l = int.from_bytes(sample[p:p + lensize], "big")
                    p += lensize
                    if l <= 0 or p + l > len(sample):
                        break
                    stream += b"\x00\x00\x00\x01" + sample[p:p + l]
                    p += l
        except OSError:
            return None
        finally:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass
        return bytes(stream) or None

def open_index(path) -> Optional[Mp4KeyIndex]:
    """解析 MP4/MOV 的视频轨关键帧索引；不支持或解析失败一律返回 None。"""
    p = Path(path)
    try:
        f = open(p, "rb")
    except OSError:
        return None
    with f:
        try:
            f.seek(0, 2)
            length = f.tell()
            if length < 16:
                return None
            moov = None
            for b in _read_boxes(f, 0, length):
                if b[0] == "moov":
                    moov = b
                    break
            if moov is None:
                return None

            trak = None
            fallback = None
            for child in _read_boxes(f, moov[1], moov[2]):
                if child[0] != "trak":
                    continue
                if (_find_box(f, child, "mdhd") is None
                        or _find_box(f, child, "stts") is None
                        or _find_box(f, child, "stss") is None):
                    continue
                if _hdlr_type(f, child) == "vide":
                    trak = child
                    break
                if fallback is None:
                    fallback = child
            trak = trak or fallback
            if trak is None:
                return None

            # 编码 + 长度字段：从 stsd 的样本条目里拿
            stsd = _find_box(f, trak, "stsd")
            if stsd is None:
                return None
            codec = None
            conf = None
            for t, pp, e in _read_boxes(f, stsd[1] + 8, stsd[2]):   # 跳过 ver/flags + count
                if t not in _CODEC_BY_ENTRY:
                    continue
                conf_type = _CONF_BOX[_CODEC_BY_ENTRY[t]]
                for t2, p2, e2 in _read_boxes(f, pp + _VISUAL_ENTRY_HEADER, e):
                    if t2 == conf_type:
                        codec = _CODEC_BY_ENTRY[t]
                        conf = _payload(f, (t2, p2, e2))
                        break
                if codec:
                    break
            if codec is None or conf is None:
                return None
            if codec == "h264":
                prefix, lensize = _avcc_prefix(conf)
            else:
                prefix, lensize = _hvcc_prefix(conf)
            if not prefix or lensize <= 0:
                return None

            # 关键帧样本号 → 显示时间
            ts = _timescale(_payload(f, _find_box(f, trak, "mdhd")))
            if ts <= 0:
                return None
            mvts = _timescale(_payload(f, _find_box(f, moov, "mvhd"))) or 1000
            media_shift, empty_delay = _read_elst(_payload(f, _find_box(f, trak, "elst")))
            edit_off = empty_delay / mvts
            stts = _read_stts(_payload(f, _find_box(f, trak, "stts")))
            stss = _read_stss(_payload(f, _find_box(f, trak, "stss")))
            if not stts or not stss:
                return None
            ctts = _read_ctts(_payload(f, _find_box(f, trak, "ctts")))
            total = sum(c for c, _ in stts)

            # 编辑列表只管「从媒体的第几秒开始播」，此时不再做归零平移；
            # 没有编辑列表时按 ffmpeg 的做法把整轨平移，让最早一帧落在 0。
            pts_shift = 0 if (media_shift or empty_delay) else _min_pts_shift(stts, ctts)

            pairs: List[Tuple[float, int]] = []
            run_start = run_time = 0
            ri = cstart = ci = 0
            for sn in stss:
                idx = sn - 1
                if idx < 0 or idx >= total:
                    continue
                while ri < len(stts) and idx >= run_start + stts[ri][0]:
                    run_start += stts[ri][0]
                    run_time += stts[ri][0] * stts[ri][1]
                    ri += 1
                if ri >= len(stts):
                    break
                dts = run_time + (idx - run_start) * stts[ri][1]
                off = 0
                if ctts:
                    while ci < len(ctts) and idx >= cstart + ctts[ci][0]:
                        cstart += ctts[ci][0]
                        ci += 1
                    if ci < len(ctts):
                        off = ctts[ci][1]
                pairs.append(
                    (round(edit_off + (dts + off - media_shift - pts_shift) / ts, 6), sn)
                )
            if not pairs:
                return None
            pairs.sort(key=lambda x: x[0])

            # 样本字节读取需要的表（stsz/stsc/stco|co64）
            stsz = _payload(f, _find_box(f, trak, "stsz"))
            if not stsz or len(stsz) < 12:
                return None
            const_size = struct.unpack(">I", stsz[4:8])[0]
            count = struct.unpack(">I", stsz[8:12])[0]
            if const_size:
                sizes = [const_size] * count
            else:
                if count > (len(stsz) - 12) // 4:
                    return None
                sizes = list(struct.unpack(">%dI" % count, stsz[12:12 + count * 4]))
            if not sizes:
                return None

            stsc_p = _payload(f, _find_box(f, trak, "stsc"))
            if not stsc_p or len(stsc_p) < 8:
                return None
            nsc = struct.unpack(">I", stsc_p[4:8])[0]
            if nsc > (len(stsc_p) - 8) // 12:
                return None
            stsc = [struct.unpack(">III", stsc_p[8 + i * 12:20 + i * 12]) for i in range(nsc)]
            if not stsc:
                return None

            stco_p = _payload(f, _find_box(f, trak, "stco"))
            co64_p = None if stco_p else _payload(f, _find_box(f, trak, "co64"))
            if stco_p:
                n = struct.unpack(">I", stco_p[4:8])[0]
                if n > (len(stco_p) - 8) // 4:
                    return None
                chunks = list(struct.unpack(">%dI" % n, stco_p[8:8 + n * 4]))
            elif co64_p:
                n = struct.unpack(">I", co64_p[4:8])[0]
                if n > (len(co64_p) - 8) // 8:
                    return None
                chunks = list(struct.unpack(">%dQ" % n, co64_p[8:8 + n * 8]))
            else:
                return None
            if not chunks:
                return None

            # 每个 chunk 的「chunk 内样本数」→ 样本号 → chunk 号 的映射表
            spc_per_chunk = [1] * len(chunks)
            for k in range(len(stsc)):
                first = stsc[k][0]
                spc = stsc[k][1]
                end = (stsc[k + 1][0] - 1) if k + 1 < len(stsc) else len(chunks)
                if first < 1 or spc < 1:
                    continue
                for ci2 in range(first - 1, min(end, len(chunks))):
                    spc_per_chunk[ci2] = spc
            starts = [0] * (len(chunks) + 1)
            si = 0
            for ci2 in range(len(chunks)):
                starts[ci2] = si
                si += spc_per_chunk[ci2]
            starts[len(chunks)] = si
            if si != len(sizes):
                return None            # 表对不上：宁可回退，不要读错字节

            times = [t for t, _ in pairs]
            samples = [s for _, s in pairs]
            rotate = _read_rotation(f, trak)
            if rotate is None:
                return None            # 旋转算不出来：宁可回退，也不要取错画面
            return Mp4KeyIndex(p, codec, times, samples, prefix, lensize,
                               sizes, chunks, starts, rotate)
        except (struct.error, IndexError, ValueError, UnicodeDecodeError):
            return None


# ---------------- 对外：媒体元信息（免 ffprobe） ----------------

def _video_entry(f, stsd):
    """stsd → 第一个视频样本条目 (fourcc, payload_start, box_end)。"""
    for t, pp, e in _read_boxes(f, stsd[1] + 8, stsd[2]):   # 跳过 ver/flags + count
        if t not in _CODEC_NAME:
            continue
        # VisualSampleEntry 固定头里 offset 24/26 是 width/height（各 2 字节），
        # 太短的多半不是视觉条目（text/meta 等），跳过
        if e - pp < 28:
            continue
        return t, pp, e
    return None


def _find_video_trak(f, moov):
    """moov → 视频 trak（按 hdlr==vide 选，退而求其次取第一个有 stsd 的 trak）。"""
    fallback = None
    for child in _read_boxes(f, moov[1], moov[2]):
        if child[0] != "trak":
            continue
        if _find_box(f, child, "stsd") is None:
            continue
        if _hdlr_type(f, child) == "vide":
            return child
        if fallback is None:
            fallback = child
    return fallback


class Mp4Info:
    """一个 MP4/MOV 的「探测结果」，字段与 video.probe() 的返回一一对应。

    只用 moov 里的几个头盒（mvhd/tkhd/mdhd/stsd/stts），不碰样本表，
    所以比 open_index 命中率高得多（不要求有 stss/stsz/stco），也更快。
    """

    __slots__ = ("path", "duration", "fps", "width", "height", "codec", "rotate")

    def __init__(self, path, duration, fps, width, height, codec, rotate=0):
        self.path = path
        self.duration = duration
        self.fps = fps
        self.width = width
        self.height = height
        self.codec = codec
        self.rotate = rotate


def open_media_info(path) -> Optional[Mp4Info]:
    """直读 MP4/MOV 头拿时长/帧率/分辨率/编码（免掉一次 ffprobe 进程）。

    读不到（不是 MP4/MOV、fragmented、缺 mvhd/stsd、编码不认得、解析异常）
    一律返回 None，调用方据此回退 ffprobe —— 绝不猜、绝不编。
    """
    p = Path(path)
    try:
        f = open(p, "rb")
    except OSError:
        return None
    with f:
        try:
            f.seek(0, 2)
            length = f.tell()
            if length < 16:
                return None
            moov = None
            for b in _read_boxes(f, 0, length):
                if b[0] == "moov":
                    moov = b
                    break
            if moov is None:
                return None                       # moov 都不在（fMP4/损坏）：交回 ffprobe

            mvts, mvdur = _mvhd_duration(_payload(f, _find_box(f, moov, "mvhd")))
            if mvts <= 0 or mvdur <= 0 or mvdur == 0xFFFFFFFF:
                return None
            duration = mvdur / mvts

            trak = _find_video_trak(f, moov)
            if trak is None:
                return None

            stsd = _find_box(f, trak, "stsd")
            if stsd is None:
                return None
            entry = _video_entry(f, stsd)
            if entry is None:
                return None
            fourcc, pp, _e = entry
            codec = _CODEC_NAME[fourcc]
            d = _payload(f, (fourcc, pp, _e))
            width = height = 0
            if d and len(d) >= 28:
                width = struct.unpack(">H", d[24:26])[0]
                height = struct.unpack(">H", d[26:28])[0]

            mdts = _timescale(_payload(f, _find_box(f, trak, "mdhd")))
            stts = _read_stts(_payload(f, _find_box(f, trak, "stts")))
            fps = _fps_from_stts(stts or [], mdts)

            # 旋转探不出来不算失败：元信息用不到它（只有直读取帧才需要，那条路自己会判）
            rotate = _read_rotation(f, trak) or 0
            return Mp4Info(p, duration, fps, width, height, codec, rotate)
        except (struct.error, IndexError, ValueError, UnicodeDecodeError):
            return None
