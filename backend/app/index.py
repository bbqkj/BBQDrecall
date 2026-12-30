"""向量存储：fp16 memmap，槽位号 = frames.id。

关于 ANN 的取舍（原文架构打算用 hnswlib）：
  hnswlib 在 Windows 上没有预编译 wheel，装它要本地 MSVC 编译，
  而且它不支持删除、需要定期全量重建，容易出现「索引与 DB 失步」这类难查的 bug。
  这里改成 memmap + 分块精确余弦：
    - 结果精确，召回率 100%（比 HNSW 高）
    - 零额外依赖，无重建概念，删帧只需删 DB 行
    - 50 万向量单次查询约 0.1~0.3s，本地工具足够
  如果阶段4 到达百万级后嫌慢，再在 search.py 里挂一个 ANN 后端即可，接口不变。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Optional

import numpy as np

DTYPE = np.float16
GROW_SLOTS = 50_000


class VectorStore:
    def __init__(self, dir_path: Path, dim: int, grow: int = GROW_SLOTS):
        self.dir = Path(dir_path)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.dim = int(dim)
        self.grow = int(grow)
        self.fvec = self.dir / "vecs.f16"
        self.fmeta = self.dir / "vecs.meta.json"
        self._lock = threading.RLock()
        self._mm: Optional[np.memmap] = None
        self._cap = 0
        self.model = ""
        self._load()

    # ---------- 生命周期 ----------

    def _load(self) -> None:
        if self.fmeta.exists():
            m = json.loads(self.fmeta.read_text(encoding="utf-8"))
            if int(m.get("dim", 0)) != self.dim:
                raise RuntimeError(
                    f"向量维度不一致：文件里是 {m.get('dim')}，模型输出 {self.dim}。"
                    f"请删除 {self.dir} 后重建索引。"
                )
            self._cap = int(m.get("capacity", 0))
            self.model = str(m.get("model", ""))
        if self._cap <= 0:
            self._cap = 0
            self._open(new_cap=self.grow)
        else:
            self._mm = np.memmap(self.fvec, dtype=DTYPE, mode="r+", shape=(self._cap, self.dim))

    def _open(self, new_cap: int) -> None:
        """扩到 new_cap 个槽位。用 truncate 延展文件，不做零填充写。"""
        self._close()
        need = max(int(new_cap), self.grow)
        if not self.fvec.exists():
            self.fvec.touch()
        with open(self.fvec, "r+b") as f:
            f.truncate(need * self.dim * np.dtype(DTYPE).itemsize)
        self._cap = need
        self._mm = np.memmap(self.fvec, dtype=DTYPE, mode="r+", shape=(self._cap, self.dim))
        self._write_meta()

    def _close(self) -> None:
        if self._mm is not None:
            try:
                self._mm.flush()
                self._mm._mmap.close()
            except Exception:
                pass
            self._mm = None

    def _write_meta(self) -> None:
        self.fmeta.write_text(
            json.dumps(
                {"dim": self.dim, "capacity": self._cap, "dtype": "float16", "model": self.model},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def close(self) -> None:
        with self._lock:
            self._close()

    def check_model(self, model_name: str) -> None:
        """模型换了就必须重建，否则检索结果会静默错乱。"""
        if not self.model:
            self.model = model_name
            self._write_meta()
        elif self.model != model_name:
            raise RuntimeError(
                f"向量库是用模型 {self.model} 建的，当前模型是 {model_name}。"
                f"换模型必须重建：删除 data/index 并重新建立索引。"
            )

    # ---------- 读写 ----------

    def ensure_capacity(self, n_slots: int) -> None:
        with self._lock:
            if n_slots <= self._cap:
                return
            new_cap = max(n_slots, self._cap + self.grow)
            self._open(new_cap)

    def put(self, labels: np.ndarray, vecs: np.ndarray) -> None:
        labels = np.asarray(labels, dtype=np.int64)
        if labels.size == 0:
            return
        vecs = np.asarray(vecs, dtype=np.float32)
        if vecs.shape[0] != labels.size:
            raise ValueError(f"槽位数 {labels.size} 与向量数 {vecs.shape[0]} 不一致")
        if vecs.shape[1] != self.dim:
            raise ValueError(f"向量维度 {vecs.shape[1]} != {self.dim}")
        self.ensure_capacity(int(labels.max()) + 1)
        with self._lock:
            self._mm[labels] = vecs.astype(DTYPE)
            self._mm.flush()

    def read(self, slots: np.ndarray) -> np.ndarray:
        """按槽位号取向量，返回 float32 副本。"""
        slots = np.asarray(slots, dtype=np.int64)
        if slots.size == 0:
            return np.zeros((0, self.dim), dtype=np.float32)
        with self._lock:
            return np.asarray(self._mm[slots], dtype=np.float32)

    # read_block / read_gather 是给「整库扫描」用的：都**不取锁**，只读。
    # 取锁会把分片扫描的多线程串行化，而 numpy 的大数组运算本来就会释放 GIL，
    # 去掉锁才能真正并行（实测 6 线程 3.3x）。调用方只读、不写，是安全的。
    # 顺带：连续区间走切片（memmap 直接切片，不需要 gather），比离散取数快一截。

    def read_block(self, start: int, stop: int) -> np.ndarray:
        """连续槽位区间 [start, stop) 转 float32（只读、不取锁）。"""
        start = max(0, int(start))
        stop = min(self._cap, int(stop))
        if stop <= start:
            return np.zeros((0, self.dim), dtype=np.float32)
        return np.asarray(self._mm[start:stop], dtype=np.float32)

    def read_gather(self, slots: np.ndarray) -> np.ndarray:
        """离散槽位转 float32（只读、不取锁）。"""
        slots = np.asarray(slots, dtype=np.int64)
        if slots.size == 0:
            return np.zeros((0, self.dim), dtype=np.float32)
        return np.asarray(self._mm[slots], dtype=np.float32)

    def info(self) -> dict:
        return {
            "dim": self.dim,
            "capacity": self._cap,
            "bytes": self._cap * self.dim * np.dtype(DTYPE).itemsize,
            "model": self.model,
            "path": str(self.fvec),
        }