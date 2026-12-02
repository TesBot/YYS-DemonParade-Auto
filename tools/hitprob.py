#!/usr/bin/env python3
"""独立命令行入口：验证 -41.32 / +0x60 的砸豆概率候选修改。

用法：
  runtime/python.exe tools/hitprob.py status
  runtime/python.exe tools/hitprob.py scan05 [--kind double|float|both] [--all]
  runtime/python.exe tools/hitprob.py on
  runtime/python.exe tools/hitprob.py off

默认：
  锚点 double -41.32，偏移 0x40（实测值；旧线索 0x60 未命中），写入 10.0；
  默认只改写当前值≈0.5 的目标地址，避免误写。
  可用 --kind float 或 --kind both 验证 CE 实际是否用了单精度。
  scan05 只读搜索 0.5，并反查它与 -41.32 的相对偏移，不做任何写入。
  备份独立写到 output/hitprob_backup.json，与 [C]/[D] 的加速/聚集备份无关。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.hitprob import (ANCHOR_VALUE, EXPECT_OLD_VALUE, TARGET_OFFSET,
                          TARGET_VALUE, HitProbTool, parse_offset)


def main() -> None:
    ap = argparse.ArgumentParser(description="独立实验：砸豆概率候选值修改")
    ap.add_argument("mode", choices=["on", "off", "status", "scan05"])
    ap.add_argument("--anchor", type=float, default=ANCHOR_VALUE,
                    help="扫描锚点数值（默认 -41.32）")
    ap.add_argument("--offset", default=hex(TARGET_OFFSET),
                    help="相对锚点的偏移，支持 0x40/0x60 或十进制（默认 0x40）")
    ap.add_argument("--value", type=float, default=TARGET_VALUE,
                    help="写入值（默认 10.0）")
    ap.add_argument("--expect-old", type=float, default=EXPECT_OLD_VALUE,
                    help="仅改写当前值≈该值的目标（默认 0.5）")
    ap.add_argument("--kind", choices=["double", "float", "both"], default="double",
                    help="锚点/目标的数值类型（默认 double；both 可同时验证 float32）")
    ap.add_argument("--window", default="0x400",
                    help="scan05 反查 -41.32 的邻近窗口（默认 0x400）")
    ap.add_argument("--all", action="store_true",
                    help="scan05 同时打印全部 0.5 地址（最多 --limit 个）")
    ap.add_argument("--limit", type=int, default=100,
                    help="scan05 打印数量上限（默认 100）")
    ap.add_argument("--force", action="store_true",
                    help="忽略 --expect-old 过滤，强制写入所有可读目标")
    args = ap.parse_args()

    try:
        offset = parse_offset(args.offset)
    except Exception as e:
        print(f"[错误] 偏移格式不正确: {e}", flush=True)
        sys.exit(1)

    tool = HitProbTool(anchor=args.anchor, offset=offset, value=args.value)
    try:
        if args.mode == "off":
            tool.restore()
        else:
            tool.open()
            print(f"目标进程 pid={tool.sh.pid}", flush=True)
            if args.mode == "scan05":
                tool.scan_half(kind=args.kind, window=parse_offset(args.window),
                               limit=args.limit, show_all=args.all)
            elif args.mode == "status":
                tool.scan_targets(kind=args.kind)
            else:
                cnt = tool.apply(expect_old=args.expect_old, force=args.force,
                                 kind=args.kind)
                print(f"[完成] 写入 {cnt} 处；请注意使用后还原", flush=True)
    except Exception as e:
        print(f"\n[错误] {type(e).__name__}: {e}", flush=True)
        sys.exit(1)
    finally:
        tool.close()


if __name__ == "__main__":
    main()
