"""Chinese-CLIP 编码 + 感知哈希。

编码入口全部返回 L2 归一化后的 float32 向量（这样点积 = 余弦相似度）。
torch 是延迟导入的，没装好也能先起服务看报错。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence

import numpy as np
from PIL import Image, ImageOps

log = logging.getLogger("drecall.embed")

# ---------------- 感知哈希（用于抽帧去重，不依赖 scipy） ----------------

def _dct_matrix(n: int = 32) -> np.ndarray:
    k = np.arange(n, dtype=np.float32)
    m = np.cos(np.pi * (2.0 * k[None, :] + 1.0) * k[:, None] / (2.0 * n))
    m[0] *= np.sqrt(1.0 / n)
    m[1:] *= np.sqrt(2.0 / n)
    return m.astype(np.float32)


_DCT = _dct_matrix(32)


def phash(img: Image.Image, hash_size: int = 8) -> str:
    """32x32 灰度 → 二维 DCT → 左上 8x8 → 去掉直流后按中位数二值化 → 8 字节 hex。"""
    small = img.convert("L").resize((32, 32), Image.BILINEAR)
    a = np.asarray(small, dtype=np.float32)
    d = _DCT @ a @ _DCT.T
    low = d[:hash_size, :hash_size]
    med = float(np.median(low.ravel()[1:]))
    bits = (low > med).astype(np.uint8).ravel()
    return np.packbits(bits).tobytes().hex()


def hamming(a: str, b: str) -> int:
    """两个 phash 的汉明距离。"""
    if not a or not b or len(a) != len(b):
        return 64
    return (int(a, 16) ^ int(b, 16)).bit_count()


# ---------------- 图片读取 ----------------

# 草稿解码目标：JPEG 可以在解码阶段直接按 1/2、1/4、1/8 缩放输出（DCT 域），
# 实测 1920x1001 的图解码 16ms → 7ms，phash 与全解码完全一致（汉明距离 0）。
# 取 (448,448)：Pillow 只在「缩放后两维仍 ≥448」时才缩，非 JPEG / 小图自动不缩。
# 处理器把图压到 224x224，448 的余量足够（实测处理器输入张量 cos ≥0.9998）。
_DRAFT_SIZE = (448, 448)


def load_image(path: Path) -> Image.Image:
    """打开图片并按 EXIF 摆正；动图只取第一帧。JPEG 走草稿解码提速。"""
    with Image.open(path) as im:
        try:
            im.draft("RGB", _DRAFT_SIZE)  # 必须在 load 之前调用才有效
        except Exception:
            pass  # 非 JPEG 或异常格式：忽略，按原样读
        im = ImageOps.exif_transpose(im)
        if getattr(im, "is_animated", False):
            im.seek(0)
        return im.convert("RGB")


# ---------------- CLIP 编码 ----------------

# 编码前的降采样：长边压到 512 再交给 CLIP 处理器。
# 处理器本来就要缩到 224，但那时图还是原尺寸 —— 实测整库图片编码侧 3.08h → 1.36h
# （省 1.71h，2.25x；大图档 2.0x、小图档 2.9x）。JPEG 在解码阶段已被 load_image
# 的 draft 缩过一遍，这里基本是空操作。
#
# 重采样核选 LANCZOS：多一次重采样必然让向量轻微偏移（dupe.py 的去重阈值是余弦
# 0.99 绝对值，不能乱动）。32 张分层实测的漂移（1-cos）：
#   BILINEAR 最差 0.0037（6/32 超 0.002） · BICUBIC 0.0016 · BOX 0.0066
#   LANCZOS  最差 0.0011（0/32 超 0.002，均值 0.00016） ← 选它，离阈值还有 0.03 的余量
#
# 两条保险：① 只缩不放；② 缩完短边仍 ≥ CLIP 的 224（否则极端长条图会与原来的
# 上采样路径不一致），不满足就原样返回 —— 宁可不省这点，也不改画面。
_CLIP_MAX_SIDE = 512
_CLIP_MIN_EDGE = 224


def fit_for_clip(im: Image.Image, max_side: int = _CLIP_MAX_SIDE) -> Image.Image:
    """把长图降到长边 ≤ max_side（仅用于喂 CLIP；phash 仍按原图算）。失败原样返回。"""
    try:
        w, h = im.size
        m = max(w, h)
        if m <= max_side or m <= 0 or min(w, h) <= 0:
            return im
        s = float(max_side) / m
        nw, nh = max(1, round(w * s)), max(1, round(h * s))
        if min(nw, nh) < _CLIP_MIN_EDGE:
            return im                      # 缩短边后太小：不上这个采样，免得与旧路径不一致
        return im.resize((nw, nh), Image.LANCZOS)
    except Exception:
        return im


class Encoder:
    def __init__(self, model_dir: Path, device: str = "cuda", batch_size: int = 16):
        import torch  # 延迟导入

        self.torch = torch
        self.model_dir = Path(model_dir)
        if not self.model_dir.exists():
            raise FileNotFoundError(
                f"模型目录不存在：{self.model_dir}\n先运行：python -m app.fetch_model"
            )

        want_cuda = str(device).lower().startswith("cuda")
        if want_cuda and not torch.cuda.is_available():
            log.warning("CUDA 不可用，回退到 CPU")
            want_cuda = False
        self.device = "cuda" if want_cuda else "cpu"
        self.batch_size = max(1, int(batch_size))

        from transformers import ChineseCLIPModel, ChineseCLIPProcessor

        self.processor = ChineseCLIPProcessor.from_pretrained(str(self.model_dir))
        self.model = (
            ChineseCLIPModel.from_pretrained(str(self.model_dir)).to(self.device).eval()
        )
        self.dim = int(self.model.config.projection_dim)
        self.model_name = self.model_dir.name
        if self.device == "cuda":
            torch.backends.cudnn.benchmark = True
        log.info("编码器就绪：%s on %s, dim=%d", self.model_name, self.device, self.dim)

    def gpu_mem(self) -> str:
        if self.device != "cuda":
            return "cpu"
        t = self.torch
        free, total = t.cuda.mem_get_info()
        return f"{free / 2**20:.0f}MB free / {total / 2**20:.0f}MB total"

    @property
    def torch_module(self):
        return self.torch

    def encode_images(self, images: Sequence[Image.Image]) -> np.ndarray:
        """一批 PIL 图片 → (N, dim) 归一化向量。

        进来先统一降采样（fit_for_clip）：**检索时上传的查询图走的也是这一个口**，
        所以库里库外一视同仁，不会出现「两边预处理不一样」的偏差。
        """
        if not images:
            return np.zeros((0, self.dim), dtype=np.float32)
        images = [fit_for_clip(im) for im in images]
        t = self.torch
        with t.no_grad():
            inputs = self.processor(images=list(images), return_tensors="pt")
            px = inputs["pixel_values"].to(self.device, non_blocking=True)
            feats = self.model.get_image_features(pixel_values=px)
            feats = feats / feats.norm(dim=-1, keepdim=True).clamp_min(1e-12)
            return feats.detach().float().cpu().numpy().astype(np.float32)

    def encode_paths(
        self,
        paths: Sequence[Path],
        on_batch: Optional[Callable[[int, int, List[np.ndarray], List[str]], None]] = None,
    ) -> None:
        """批量编码并回调。

        on_batch(已处理数, 总数, [本批向量...], [本批 phash...])，向量与 phash 一一对应，
        读取失败的图片在向量列表里是 None（保持位置对应）。
        """
        total = len(paths)
        done = 0
        for start in range(0, total, self.batch_size):
            chunk = paths[start : start + self.batch_size]
            imgs: List[Image.Image] = []
            hashes: List[Optional[str]] = []
            slots: List[int] = []
            for i, p in enumerate(chunk):
                try:
                    im = load_image(Path(p))
                except Exception as e:  # 损坏/不支持的文件不该拖垮整批
                    log.warning("读图失败 %s: %s", p, e)
                    hashes.append(None)
                    continue
                hashes.append(phash(im))          # phash 按原图算，不受降采样影响
                imgs.append(im)                   # 降采样统一在 encode_images 里做
                slots.append(i)

            vecs = self.encode_images(imgs) if imgs else np.zeros((0, self.dim), dtype=np.float32)

            batch_vecs: List[Optional[np.ndarray]] = [None] * len(chunk)
            batch_hash: List[Optional[str]] = list(hashes)
            for j, i in enumerate(slots):
                batch_vecs[i] = vecs[j]

            done += len(chunk)
            if on_batch:
                on_batch(done, total, batch_vecs, batch_hash)

    def encode_text(self, texts: Iterable[str]) -> np.ndarray:
        """文字搜图留的接口（阶段3 用）。"""
        t = self.torch
        texts = list(texts)
        with t.no_grad():
            inputs = self.processor(
                text=texts, return_tensors="pt", padding=True, truncation=True, max_length=52
            )
            inputs = {k: v.to(self.device) for k, v in inputs.items()}
            feats = self.model.get_text_features(**inputs)
            feats = feats / feats.norm(dim=-1, keepdim=True).clamp_min(1e-12)
            return feats.detach().float().cpu().numpy().astype(np.float32)