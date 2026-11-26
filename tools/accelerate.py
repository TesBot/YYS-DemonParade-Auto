#!/usr/bin/env python3
"""加速命令行入口（需管理员权限，由 menu.bat 提权调用）。

用法：
  accelerate.py on   [--gather 0.00063] [--speed 4.0] [--aux] [--no-speed]
  accelerate.py off

  on  : 变速 + 式神聚集（默认只做这两项；--aux 才加辅助修改，扫描慢不推荐）
        实际改写的地址和原值会记录到 output/speedhack_backup.json
        用户实测：局内/非局内都能成功，无局内限制
  off : 按备份中的地址还原原值 + 变速尝试恢复 1.0（游戏重启后管道不存在会跳过）
"""
import sys
import argparse
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.speedhack import SpeedHack


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["on", "off"])
    ap.add_argument("--gather", type=float, default=0.00063,
                    help="式神聚集目标值（默认0.00063=原版官方值，早期CE值0.00035）")
    ap.add_argument("--speed", type=float, default=4.0, help="整体变速倍率（默认4.0，原版5.0太快；与式神聚集是两个独立参数）")
    ap.add_argument("--aux", action="store_true", help="应用辅助修改(默认关闭)")
    ap.add_argument("--no-speed", action="store_true", help="不应用变速")
    ap.add_argument("--no-gather", action="store_true", help="不应用式神聚集")
    args = ap.parse_args()

    sh = SpeedHack(gather_value=args.gather, speed=args.speed)
    try:
        if args.mode == "on":
            do_speed, do_gather = not args.no_speed, not args.no_gather
            sh.apply_all(include_speed=do_speed, include_aux=args.aux,
                         include_gather=do_gather)
            sh.save_backup(applied_speed=do_speed, applied_aux=args.aux)
            done = []
            if do_speed:
                done.append(f"变速{args.speed}倍")
            if do_gather:
                done.append(f"聚集{args.gather}")
            print(f"\n[完成] 已应用: {' + '.join(done) or '无'}。地址已备份，退出前选 [D] 还原。",
                  flush=True)
        else:
            sh.restore_all()
            print("\n[完成] 已按备份还原（变速已尝试恢复 1.0 倍）。", flush=True)
    except Exception as e:
        print(f"\n[错误] {type(e).__name__}: {e}", flush=True)
        sys.exit(1)
    finally:
        sh.close()


if __name__ == "__main__":
    main()
