"""独立实验功能：修改“砸豆命中概率”候选值。

来源：用户提供的外部线索 + 2026-12-02 实测复核：
  外部线索称 Cheat Engine 搜索 -41.32，地址偏移 0x60，原值 0.5 → 10.0。
  实测 scan05：double -41.32 全进程唯一锚点，其 +0x40（十进制 64）处
  正好是 0.5；+0x60 精确匹配 0 处，float 路线也没有 -41.32 锚点。
  因此默认偏移改为实测的 0x40；--offset 0x60 仍可手动指定旧线索。

重要：这个模块是“单独验证功能”，不接入 accelerate.py 的 [C]/[D] 默认流程，
不调用 SpeedHack.apply_all()，不使用 output/speedhack_backup.json。
它只复用 SpeedHack 的进程内存读取/写入基元，备份独立写到
output/hitprob_backup.json，避免影响现有加速/聚集功能。

数值类型：默认按 double 搜索（与当前验证约定一致）；命令行可选 float 或 both，
防止 CE 那边实际用的是单精度 float。
另提供只读 scan05 模式：直接搜索 0.5，并反查它与 -41.32 的相对偏移；
实测已用该模式确认正确偏移是 +0x40，不是线索里的 +0x60。
"""
from __future__ import annotations

import bisect
import ctypes
import json
import math
import struct
from datetime import datetime
from pathlib import Path

from .speedhack import SpeedHack, u, w

ROOT = Path(__file__).resolve().parent.parent
BACKUP_FILE = ROOT / "output" / "hitprob_backup.json"

ANCHOR_VALUE = -41.32
TARGET_OFFSET = 0x40          # 实测：唯一 -41.32 double 锚点 +0x40 处是 0.5
TARGET_VALUE = 10.0
HALF_VALUE = 0.5
EXPECT_OLD_VALUE = HALF_VALUE
DEFAULT_SCAN_WINDOW = 0x400
KIND_INFO = {
    "double": ("<d", 8),
    "float": ("<f", 4),
}
CHUNK = 4 * 1024 * 1024


def parse_offset(text: str) -> int:
    """支持 0x60 / 60 两种写法；默认入口传 0x60。"""
    value = int(str(text), 0)
    if value < 0:
        raise ValueError("偏移不能为负数")
    return value


def check_kind(kind: str) -> str:
    kind = (kind or "double").strip().lower()
    if kind not in KIND_INFO and kind != "both":
        raise ValueError("kind 只能是 double / float / both")
    return kind


class HitProbTool:
    def __init__(self, anchor: float = ANCHOR_VALUE,
                 offset: int = TARGET_OFFSET,
                 value: float = TARGET_VALUE,
                 sh: SpeedHack | None = None):
        self.anchor = float(anchor)
        self.offset = int(offset)
        self.value = float(value)
        self.sh = sh or SpeedHack()

    def open(self) -> None:
        if not ctypes.windll.shell32.IsUserAnAdmin():
            raise RuntimeError("概率调节需要管理员权限，请通过小工具启动。")
        self.sh.open()

    def close(self) -> None:
        self.sh.close()

    # ---------- 扫描/读写 ----------
    def _scan_float(self, value: float) -> list[int]:
        """独立实现 float32 扫描，不修改 SpeedHack 的现有扫描方法。"""
        pat = struct.pack("<f", float(value))
        hits: list[int] = []
        for base, size in self.sh._iter_regions():
            off = 0
            while off < size:
                nread = min(CHUNK, size - off)
                data = self.sh._read(base + off, nread)
                if data:
                    start = 0
                    while True:
                        idx = data.find(pat, start)
                        if idx < 0:
                            break
                        full = base + off + idx
                        if full % 4 == 0:
                            hits.append(full)
                        start = idx + 1
                off += nread
        return hits

    def _scan_anchors(self, kind: str) -> list[int]:
        if kind == "double":
            return self.sh.scan_double(self.anchor)
        return self._scan_float(self.anchor)

    def _scan_any(self, value: float, kind: str) -> list[int]:
        if kind == "double":
            return self.sh.scan_double(value)
        return self._scan_float(value)

    def scan_half(self, kind: str = "double", window: int = DEFAULT_SCAN_WINDOW,
                  limit: int = 100, show_all: bool = False) -> list[dict]:
        """只读扫描 0.5，并检查它与 -41.32 的相对位置；绝不写入。"""
        kind = check_kind(kind)
        kinds = ["double", "float"] if kind == "both" else [kind]
        results: list[dict] = []
        for k in kinds:
            halfs = self._scan_any(HALF_VALUE, k)
            anchors = sorted(self._scan_any(self.anchor, k))
            exact_before = {a + self.offset for a in anchors}
            exact_after = {a - self.offset for a in anchors}
            candidates: list[dict] = []
            for addr in halfs:
                item = {
                    "addr": addr,
                    "kind": k,
                    "before": addr in exact_before,
                    "after": addr in exact_after,
                    "near": [],
                }
                if anchors:
                    lo = bisect.bisect_left(anchors, addr - window)
                    hi = bisect.bisect_right(anchors, addr + window)
                    near = []
                    for a in anchors[lo:hi]:
                        if a != addr:
                            near.append((a, addr - a))
                    near.sort(key=lambda x: abs(x[1]))
                    item["near"] = near[:5]
                if item["before"] or item["after"] or item["near"]:
                    candidates.append(item)
            results.extend(candidates)
            before_cnt = sum(1 for x in candidates if x["before"])
            after_cnt = sum(1 for x in candidates if x["after"])
            print(f"[0.5扫描] {k}: 0.5命中 {len(halfs)} 处，-41.32锚点 {len(anchors)} 处，"
                  f"附近候选 {len(candidates)} 处", flush=True)
            print(f"  精确关系: 0.5-锚点=0x{self.offset:X} {before_cnt} 处；"
                  f"锚点-0.5=0x{self.offset:X} {after_cnt} 处；窗口 ±0x{window:X}", flush=True)
            shown = candidates[:max(0, limit)]
            for x in shown:
                marks = []
                if x["before"]:
                    marks.append(f"锚点+0x{self.offset:X}")
                if x["after"]:
                    marks.append(f"锚点-0x{self.offset:X}")
                mark = "/".join(marks) if marks else "邻近"
                near_txt = ", ".join(
                    f"0x{a:X}(0.5-锚点={delta:+d})" for a, delta in x["near"][:3])
                print(f"  [{k}] 0x{x['addr']:X} [{mark}] {near_txt}", flush=True)
            if len(candidates) > len(shown):
                print(f"  ... 还有 {len(candidates) - len(shown)} 个附近候选"
                      f"（调大 --limit 查看）", flush=True)
            if show_all:
                print(f"  --- {k} 全部 0.5 地址（前 {min(len(halfs), max(0, limit))} 个） ---",
                      flush=True)
                for addr in halfs[:max(0, limit)]:
                    print(f"    0x{addr:X}", flush=True)
        return results

    def _read_value(self, addr: int, kind: str) -> float | None:
        fmt, size = KIND_INFO[kind]
        raw = self.sh._read(addr, size)
        if raw is None or len(raw) != size:
            return None
        val = struct.unpack(fmt, raw)[0]
        return val if math.isfinite(val) else None

    def _write_raw(self, addr: int, data: bytes) -> bool:
        """给 float32 使用；double 仍走 SpeedHack 现有 _write_double。"""
        old_protect = w.DWORD(0)
        changed = u.VirtualProtect(ctypes.c_void_p(addr), len(data),
                                   0x04, ctypes.byref(old_protect))
        buf = ctypes.create_string_buffer(data, len(data))
        n = ctypes.c_size_t(0)
        ok = u.WriteProcessMemory(self.sh.h, ctypes.c_void_p(addr), buf,
                                  len(data), ctypes.byref(n))
        if changed:
            u.VirtualProtect(ctypes.c_void_p(addr), len(data),
                             old_protect.value, ctypes.byref(w.DWORD(0)))
        return bool(ok and n.value == len(data))

    def _write_value(self, addr: int, value: float, kind: str) -> bool:
        fmt, _ = KIND_INFO[kind]
        if kind == "double":
            return self.sh._write_double(addr, float(value))
        return self._write_raw(addr, struct.pack(fmt, float(value)))

    # ---------- 主流程 ----------
    def scan_targets(self, kind: str = "double") -> list[dict]:
        """扫描锚点 -41.32，同时检查 anchor±offset 两个方向。"""
        kind = check_kind(kind)
        kinds = ["double", "float"] if kind == "both" else [kind]
        targets: list[dict] = []
        seen: set[tuple[int, str]] = set()
        for k in kinds:
            for anchor in self._scan_anchors(k):
                for delta in (self.offset, -self.offset):
                    addr = anchor + delta
                    key = (addr, k)
                    if key in seen:
                        continue
                    seen.add(key)
                    old = self._read_value(addr, k)
                    if old is None:
                        continue
                    targets.append({"anchor": anchor, "addr": addr,
                                    "old": old, "kind": k, "delta": delta})
        return targets

    @staticmethod
    def _score_target(t: dict, target_value: float) -> int:
        old = t["old"]
        if math.isclose(old, EXPECT_OLD_VALUE, rel_tol=0.0, abs_tol=1e-9):
            return 0
        if math.isclose(old, target_value, rel_tol=0.0, abs_tol=1e-9):
            return 1
        if math.isfinite(old) and 1.0 <= old <= 1000.0:
            return 2
        if math.isfinite(old) and 0.0 < old < 1.0:
            return 3
        return 4

    def _pick_best(self, targets: list[dict]) -> list[dict]:
        """每个锚点只选一个最像概率值的候选，避免 ± 两边都写。"""
        best: dict[tuple[int, str], tuple[int, dict]] = {}
        for t in targets:
            key = (t["anchor"], t["kind"])
            score = self._score_target(t, self.value)
            cur = best.get(key)
            if cur is None or score < cur[0]:
                best[key] = (score, t)
        return [item[1] for item in best.values()]

    def apply(self, expect_old: float | None = EXPECT_OLD_VALUE,
              force: bool = False, kind: str = "double") -> int:
        """写入目标值。默认只写当前值≈0.5的目标，避免误写未知地址。"""
        targets = self._pick_best(self.scan_targets(kind=kind))
        if not targets:
            print("未找到目标地址，请确认已进入百鬼夜行活动界面", flush=True)
            return 0
        backup: dict[int, float] = {}
        kinds: dict[int, str] = {}
        for t in targets:
            addr, old, k = t["addr"], t["old"], t["kind"]
            if expect_old is not None and not force:
                if not math.isclose(old, float(expect_old), rel_tol=0.0, abs_tol=1e-9):
                    continue
            if math.isclose(old, self.value, rel_tol=0.0, abs_tol=1e-9):
                continue
            if not self._write_value(addr, self.value, k):
                print(f"  写入失败 0x{addr:X} [{k}]", flush=True)
                continue
            now = self._read_value(addr, k)
            if now is not None and math.isclose(now, self.value, rel_tol=0.0, abs_tol=1e-9):
                backup[addr] = old
                kinds[addr] = k
                print(f"  写入成功 0x{addr:X} [{k}]: {old!r} → {now!r}", flush=True)
            else:
                print(f"  回读异常 0x{addr:X}: {now!r}（期望 {self.value!r}）", flush=True)
        if backup:
            self._save_backup(backup, kinds)
        return len(backup)

    # ---------- 独立备份 ----------
    def _save_backup(self, backup: dict[int, float], kinds: dict[int, str]) -> Path:
        """独立备份；即使已有 speedhack_backup.json 也绝不触碰。"""
        merged = dict(backup)
        merged_kinds = dict(kinds)
        if BACKUP_FILE.exists():
            try:
                old = json.loads(BACKUP_FILE.read_text(encoding="utf-8"))
                for addr, val in (old.get("addresses") or {}).items():
                    a = int(addr)
                    merged.setdefault(a, float(val))
                    merged_kinds.setdefault(a, (old.get("kinds") or {}).get(addr, "double"))
            except Exception as e:
                print(f"[概率修改] 旧备份读取失败，按本次备份覆盖: "
                      f"{type(e).__name__}: {e}", flush=True)
        data = {
            "version": 2,
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "pid": self.sh.pid,
            "anchor": self.anchor,
            "offset": self.offset,
            "value": self.value,
            "addresses": {str(addr): val for addr, val in merged.items()},
            "kinds": {str(addr): merged_kinds.get(addr, "double") for addr in merged},
        }
        BACKUP_FILE.parent.mkdir(parents=True, exist_ok=True)
        BACKUP_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                               encoding="utf-8")
        return BACKUP_FILE

    def restore(self) -> int:
        """只还原本功能写过的地址，不碰变速/聚集备份。"""
        if not BACKUP_FILE.exists():
            return 0
        try:
            data = json.loads(BACKUP_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[概率修改] 备份读取失败，无法还原: {type(e).__name__}: {e}", flush=True)
            return 0
        addresses = data.get("addresses") or {}
        if not addresses:
            self._archive_backup()
            return 0
        self.open()
        saved_pid = int(data.get("pid", 0) or 0)
        cnt = 0
        if saved_pid and saved_pid != self.sh.pid:
            print("游戏进程已变化，跳过还原", flush=True)
        else:
            for addr_s, old in addresses.items():
                addr = int(addr_s)
                k = (data.get("kinds") or {}).get(addr_s, "double")
                if self._write_value(addr, float(old), k):
                    cnt += 1
                    print(f"  已还原 0x{addr:X} [{k}] → {old!r}", flush=True)
                else:
                    print(f"  还原失败 0x{addr:X} [{k}]", flush=True)
        self._archive_backup()
        return cnt

    def _archive_backup(self) -> None:
        archived = BACKUP_FILE.with_name("hitprob_backup_restored.json")
        try:
            BACKUP_FILE.replace(archived)
        except Exception:
            pass
