"""下载 Chinese-CLIP ViT-B/16 到 models/ 目录。

国内环境优先走 ModelScope（已验证可通），其次 hf-mirror，最后 huggingface.co。

用法：
    python -m app.fetch_model            # 自动挑源
    python -m app.fetch_model --check    # 只看当前状态
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import config as cfgmod

# 只拿推理要用的东西，跳过 tf/flax/onnx 等无关文件
ALLOW = [
    "*.json", "*.txt", "*.model", "*.bin", "*.safetensors",
    "vocab.txt", "merges.txt", "*.md",
]


def check(target: Path) -> bool:
    cfg = target / "config.json"
    if not cfg.exists():
        return False
    try:
        d = json.loads(cfg.read_text(encoding="utf-8"))
    except Exception:
        return False
    weights = list(target.glob("*.safetensors")) + list(target.glob("pytorch_model*.bin"))
    return bool(weights) and bool(d.get("projection_dim"))


def try_modelscope(repo: str, target: Path) -> bool:
    try:
        from modelscope.hub.snapshot_download import snapshot_download
    except ImportError:
        print("[modelscope] 未安装 modelscope，跳过")
        return False
    print(f"[modelscope] {repo} → {target}")
    try:
        snapshot_download(repo, local_dir=str(target))
        return True
    except Exception as e:
        print(f"[modelscope] 失败：{type(e).__name__}: {e}")
        return False


def try_hf(repo: str, target: Path, endpoint: str) -> bool:
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        print("[hf] 未安装 huggingface_hub，跳过")
        return False
    print(f"[hf] {endpoint} :: {repo} → {target}")
    try:
        snapshot_download(
            repo_id=repo,
            local_dir=str(target),
            endpoint=endpoint,
            allow_patterns=ALLOW,
            max_workers=4,
        )
        return True
    except Exception as e:
        print(f"[hf:{endpoint}] 失败：{type(e).__name__}: {e}")
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只检查模型是否就位")
    ap.add_argument("--source", default="auto", choices=["auto", "ms", "hf"])
    args = ap.parse_args()

    cfg = cfgmod.load()
    target = cfgmod.model_dir(cfg)
    target.mkdir(parents=True, exist_ok=True)

    if args.check:
        ok = check(target)
        print(f"{'已就绪' if ok else '缺失'}：{target}")
        return 0 if ok else 1

    if check(target):
        print(f"模型已就位：{target}")
        return 0

    repo_hf = cfg["model"]["hf_repo"]
    repo_ms = cfg["model"]["ms_repo"]

    ok = False
    if args.source in ("auto", "ms"):
        ok = try_modelscope(repo_ms, target) and check(target)
    if not ok and args.source in ("auto", "hf", "ms"):
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
        for ep in ("https://hf-mirror.com", "https://huggingface.co"):
            if try_hf(repo_hf, target, ep) and check(target):
                ok = True
                break

    if not ok:
        print(
            "\n模型未下载成功。可手动下载后放进：\n  " + str(target) +
            "\n需要的文件：config.json / preprocessor_config.json / tokenizer 相关文件 / "
            "权重(.bin 或 .safetensors)\n仓库：\n  " + repo_hf + "\n  " + repo_ms
        )
        return 2

    print(f"\n完成：{target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())