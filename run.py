#!/usr/bin/env python3
"""砸百鬼入口：模型二选一 + 时长/局数限制。"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from core.config import Config
from core.task import HyakkiTask

MODEL_CHOICES = {
    "base": "models/tracker.onnx",
    "own": "models/own/tracker.onnx",
}


def main():
    ap = argparse.ArgumentParser(description="自动砸百鬼")
    ap.add_argument("--model", choices=["base", "own"], default="base",
                    help="base=原版模型 / own=自有模型（可持续更新）")
    ap.add_argument("--minutes", type=float, default=0, help="运行时长（分钟），0=不限")
    ap.add_argument("--rounds", type=int, default=0, help="运行局数，0=不限")
    ap.add_argument("-c", "--config", default="config/default.yaml")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s | %(message)s", datefmt="%H:%M:%S")

    cfg_path = Path(args.config)
    if not cfg_path.is_absolute():
        cfg_path = ROOT / cfg_path
    cfg = Config.load(cfg_path)

    rel = MODEL_CHOICES[args.model]
    model_path = ROOT / rel
    if not model_path.exists():
        raise SystemExit(f"模型不存在: {model_path}")
    cfg.set("models.tracker", rel)

    if args.rounds > 0:
        cfg.set("task.limit_count", args.rounds)
    if args.minutes > 0:
        cfg.set("task.limit_count", 9999)

    task = HyakkiTask(cfg)
    print(f"模型: {rel}  ({task.tracker.feature_num} 类)")
    if args.minutes > 0:
        print(f"时长: {args.minutes} 分钟到自动停止（Ctrl+C 提前停）")
    if args.rounds > 0:
        print(f"局数: {args.rounds} 局到自动停止（Ctrl+C 提前停）")
    print("=" * 60)

    deadline = time.time() + args.minutes * 60 if args.minutes > 0 else 0
    task.run(deadline=deadline)


if __name__ == "__main__":
    main()
