"""原版加速机制复刻：式神聚集 + 整体变速 + 辅助内存修改。

逆向来源：rea-out/原版加速机制_逆向分析.md（黑盒 agent/test.pyd）。
原理：
  - 式神聚集：扫 double 0.001 → 写 0.00063（原版值，当前默认；早期用户 CE 值 0.00035）
  - buff_move：三元组 (3.14,0.01,0.01) 间隔48 → 0.5
  - break_freeze：三元组 (0.0,0.0001,0.01) 间隔48 → 1.0
  - core：double 800.0 → 0.0
  - 变速：注入 speedhack64.dll，管道发float倍率（hook 时间API）

所有写操作前备份原值。备份会持久化到 output/speedhack_backup.json，
因为 [C] 开启和 [D] 还原是不同进程，不能只放在内存里。需要管理员权限。
"""
from __future__ import annotations

import ctypes
import json
import struct
import subprocess
import time
from ctypes import wintypes as w
from datetime import datetime
from pathlib import Path

from .device import is_admin

# 变速管道：用 ctypes 直接调 kernel32，避免依赖 pywin32 的 win32file
_PIPE_NAME = r"\\.\pipe\xspeedhackpipe"
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE = ctypes.c_void_p(-1).value


def _pipe_open():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID,
                                w.DWORD, w.DWORD, w.HANDLE]
    k32.CreateFileW.restype = w.HANDLE
    h = k32.CreateFileW(_PIPE_NAME, GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
    if not h or h == INVALID_HANDLE:
        raise OSError(f"管道不存在（{ctypes.get_last_error()}），游戏可能未注入/已重启")
    k32.WriteFile.argtypes = [w.HANDLE, w.LPVOID, w.DWORD,
                              ctypes.POINTER(w.DWORD), w.LPVOID]
    k32.WriteFile.restype = w.BOOL
    return h, k32


def _pipe_write(h, k32, value: float):
    buf = struct.pack("f", value)
    written = ctypes.c_ulong(0)
    ok = k32.WriteFile(ctypes.c_void_p(h), buf, len(buf), ctypes.byref(written), None)
    if not ok:
        raise OSError(f"管道写入失败（{ctypes.get_last_error()}）")
    return written.value


ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = ROOT / "tools" / "speedhack_bin"
BACKUP_FILE = ROOT / "output" / "speedhack_backup.json"

# Win32 常量
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
PROCESS_VM_WRITE = 0x0020
PROCESS_VM_OPERATION = 0x0008
PROCESS_ACCESS = PROCESS_QUERY_INFORMATION | PROCESS_VM_READ | PROCESS_VM_WRITE | PROCESS_VM_OPERATION  # 1080
MEM_COMMIT = 0x1000
# 扫描可读区域。用户实测：double 0.001 在非砸豆局内也能扫到并改写成功。
# 注意：扫描结果里会混入DLL常量区的0.001（NOACCESS，写不进），_write_many
# 会跳过写失败的地址，不影响真正可写的游戏变量。
PAGE_READABLE = {0x02, 0x04, 0x20, 0x40}   # READONLY/READWRITE/EXECUTE_READ/EXECUTE_READWRITE
DOUBLE_SIZE = 8
SCAN_ALIGNMENT = 8
TRIPLE_GAP = 48
MAX_ADDR_64 = 0x7FFFFFFFFFFF

u = ctypes.windll.kernel32


class MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", w.DWORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", w.DWORD),
        ("Protect", w.DWORD),
        ("Type", w.DWORD),
    ]


u.VirtualQueryEx.argtypes = [w.HANDLE, w.LPCVOID, ctypes.POINTER(MEMORY_BASIC_INFORMATION), ctypes.c_size_t]
u.ReadProcessMemory.argtypes = [w.HANDLE, w.LPCVOID, w.LPVOID, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
u.WriteProcessMemory.argtypes = [w.HANDLE, w.LPCVOID, w.LPVOID, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
u.VirtualProtect.argtypes = [w.LPCVOID, ctypes.c_size_t, w.DWORD, ctypes.POINTER(w.DWORD)]


def find_game_pid(name: str = "onmyoji.exe") -> int:
    out = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"],
        capture_output=True, text=True).stdout
    for line in out.splitlines():
        parts = line.split('","')
        if len(parts) >= 2 and name.lower() in parts[0].lower():
            try:
                return int(parts[1].strip('"'))
            except ValueError:
                pass
    return 0


class SpeedHack:
    def __init__(self, gather_value: float = 0.00063, speed: float = 4.0):
        self.gather_value = gather_value
        self.speed = speed
        self.h = None
        self.pid = 0
        self._backup: dict[str, dict[int, float]] = {}   # tag -> {addr: old_value}
        self._pipe = None
        self._pipe_k32 = None

    # ---------- 进程/内存基元 ----------
    def open(self) -> bool:
        if not is_admin():
            raise RuntimeError("加速需要管理员权限（游戏是管理员进程）。请先运行 menu.bat 提权。")
        self.pid = find_game_pid()
        if not self.pid:
            raise RuntimeError("找不到 onmyoji.exe 进程，请先启动游戏。")
        self.h = u.OpenProcess(PROCESS_ACCESS, False, self.pid)
        if not self.h:
            raise RuntimeError(f"OpenProcess 失败 pid={self.pid}，错误码 {ctypes.get_last_error()}")
        return True

    def _iter_regions(self):
        addr = 0
        mbi = MEMORY_BASIC_INFORMATION()
        while addr < MAX_ADDR_64:
            ret = u.VirtualQueryEx(self.h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi))
            if not ret:
                break
            base = mbi.BaseAddress or 0
            size = mbi.RegionSize
            if (mbi.State == MEM_COMMIT and mbi.Protect in PAGE_READABLE
                    and size > 0 and size < 512 * 1024 * 1024):
                yield base, size
            nxt = base + size
            if nxt <= addr:
                break
            addr = nxt

    def _read(self, addr: int, size: int) -> bytes | None:
        buf = ctypes.create_string_buffer(size)
        n = ctypes.c_size_t(0)
        if u.ReadProcessMemory(self.h, ctypes.c_void_p(addr), buf, size, ctypes.byref(n)) and n.value == size:
            return buf.raw
        return None

    def scan_double(self, value: float, align: int = SCAN_ALIGNMENT) -> list[int]:
        """扫描所有等于 value 的 double 地址（8字节对齐）。"""
        pat = struct.pack("<d", value)
        hits = []
        CHUNK = 4 * 1024 * 1024
        for base, size in self._iter_regions():
            off = 0
            while off < size:
                nread = min(CHUNK, size - off)
                data = self._read(base + off, nread)
                if data:
                    start = 0
                    while True:
                        idx = data.find(pat, start)
                        if idx < 0:
                            break
                        full = base + off + idx
                        if full % align == 0:
                            hits.append(full)
                        start = idx + 1
                off += nread
        return hits

    def scan_triple(self, a: float, b: float, c: float, gap: int = TRIPLE_GAP) -> list[int]:
        """扫描值 a 的地址，并验证 +gap / +2*gap 处分别是 b / c（三元组模式）。
        对齐原版 expand_triple_addresses：找到首值后展开为 [addr, addr+gap, addr+2gap]，
        b/c 是该结构体相邻字段的校验值。返回首值地址列表。"""
        pat = struct.pack("<d", a)
        hits = []
        CHUNK = 4 * 1024 * 1024
        for base, size in self._iter_regions():
            off = 0
            while off < size:
                nread = min(CHUNK, size - off)
                data = self._read(base + off, nread)
                if data:
                    start = 0
                    while True:
                        idx = data.find(pat, start)
                        if idx < 0:
                            break
                        full = base + off + idx
                        if full % SCAN_ALIGNMENT == 0:
                            # 验证 +gap 和 +2gap 处的值
                            rb = self._read(full + gap, DOUBLE_SIZE)
                            rc = self._read(full + 2 * gap, DOUBLE_SIZE)
                            if rb and rc:
                                vb = struct.unpack("<d", rb)[0]
                                vc = struct.unpack("<d", rc)[0]
                                if vb == b and vc == c:
                                    hits.append(full)
                        start = idx + 1
                off += nread
        return hits

    def _write_double(self, addr: int, value: float) -> bool:
        # 尝试改 READWRITE 提升权限（对 NOACCESS 区可能失败，但 WriteProcessMemory
        # 本身对已提交可读区仍可写，所以不能因 VirtualProtect 失败就放弃）
        old_protect = w.DWORD(0)
        changed = u.VirtualProtect(ctypes.c_void_p(addr), DOUBLE_SIZE,
                                   0x04, ctypes.byref(old_protect))
        buf = struct.pack("<d", value)
        n = ctypes.c_size_t(0)
        ok = u.WriteProcessMemory(self.h, ctypes.c_void_p(addr), buf, DOUBLE_SIZE, ctypes.byref(n))
        if changed:
            u.VirtualProtect(ctypes.c_void_p(addr), DOUBLE_SIZE,
                             old_protect.value, ctypes.byref(w.DWORD(0)))
        return bool(ok and n.value == DOUBLE_SIZE)

    def _write_many(self, tag: str, addrs: list[int], value: float) -> int:
        """只记录真正被改写的地址及其原值，供 [D] 精确还原。
        写入后逐个回读校验，日志明确区分「命中/已是目标/写入成功/回读确认/失败」，
        避免「日志说改写N个」但实际没写进去的误判。"""
        backup = {}
        already = 0
        verified = 0
        failed = 0
        for addr in addrs:
            raw = self._read(addr, DOUBLE_SIZE)
            if raw is None:
                failed += 1
                continue
            old = struct.unpack("<d", raw)[0]
            if old == value:
                already += 1
                continue
            if self._write_double(addr, value):
                backup[addr] = old
                raw2 = self._read(addr, DOUBLE_SIZE)
                if raw2 and abs(struct.unpack("<d", raw2)[0] - value) < 1e-9:
                    verified += 1
            else:
                failed += 1
        self._backup[tag] = backup
        print(f"[写入校验] {tag}: 命中{len(addrs)} / 已是目标{already} / "
              f"写入{len(backup)} / 回读确认{verified} / 失败{failed}", flush=True)
        return len(backup)

    def _expand_triple(self, firsts: list[int]) -> list[int]:
        """把三元组首地址展开为 [addr, addr+48, addr+96]（原版 expand_triple_addresses）"""
        out = []
        for a in firsts:
            out.extend([a, a + TRIPLE_GAP, a + 2 * TRIPLE_GAP])
        return out

    # ---------- 五项修改 ----------
    def apply_gather(self) -> int:
        """式神聚集：double 0.001 → gather_value"""
        addrs = self.scan_double(0.001)
        cnt = self._write_many("gather_monster", addrs, self.gather_value)
        print(f"[式神聚集] 扫描到 {len(addrs)} 个 double 0.001，改写 {cnt} 个 → {self.gather_value}", flush=True)
        return cnt

    def apply_buff_move(self) -> int:
        firsts = self.scan_triple(3.14, 0.01, 0.01)
        addrs = self._expand_triple(firsts)
        cnt = self._write_many("buff_move", addrs, 0.5)
        print(f"[buff移动] 三元组 {len(firsts)} 处(展开{len(addrs)}地址)，改写 {cnt} 个 → 0.5", flush=True)
        return cnt

    def apply_break_freeze(self) -> int:
        firsts = self.scan_triple(0.0, 0.0001, 0.01)
        addrs = self._expand_triple(firsts)
        cnt = self._write_many("break_freeze", addrs, 1.0)
        print(f"[破冻结] 三元组 {len(firsts)} 处(展开{len(addrs)}地址)，改写 {cnt} 个 → 1.0", flush=True)
        return cnt

    def apply_core(self) -> int:
        addrs = self.scan_double(800.0)
        cnt = self._write_many("core", addrs, 0.0)
        print(f"[核心] 扫描到 {len(addrs)} 个 double 800.0，改写 {cnt} 个 → 0.0", flush=True)
        return cnt

    def apply_speed(self) -> bool:
        """整体变速：注入 speedhack64.dll，管道设置倍率。"""
        dll = BIN_DIR / "speedhack64.dll"
        inj = BIN_DIR / "injector64.exe"
        if not dll.exists() or not inj.exists():
            raise RuntimeError(f"变速组件缺失: {dll} / {inj}")
        print(f"[变速] 注入 pid={self.pid} 的 speedhack64.dll ...", flush=True)
        subprocess.run([str(inj), str(self.pid), str(dll)], check=True)
        time.sleep(1.0)   # 等管道建立
        self._pipe, k32 = _pipe_open()
        _pipe_write(self._pipe, k32, self.speed)
        self._pipe_k32 = k32
        print(f"[变速] 已设置为 {self.speed} 倍速", flush=True)
        return True

    def apply_all(self, include_speed: bool = True, include_aux: bool = False,
                  include_gather: bool = True) -> None:
        """默认只做式神聚集+变速；辅助修改(buff/冻结/core)默认关闭。"""
        self.open()
        print(f"目标进程 pid={self.pid}", flush=True)
        # 先做变速（注入稳定、快），再做聚集（扫描较慢）
        if include_speed:
            self.apply_speed()
        if include_gather:
            self.apply_gather()
        if include_aux:
            # 辅助修改的三元组扫描值含0.0（满内存都是），极慢且当前版本不推荐
            self.apply_buff_move()
            self.apply_break_freeze()
            self.apply_core()

    # ---------- 持久化备份（[C] 与 [D] 是不同进程） ----------
    def _read_backup_raw(self) -> dict | None:
        """只读原始备份 JSON，绝不碰 self._backup（否则会把历史地址当成本次改写重复写回）。"""
        if not BACKUP_FILE.exists():
            return None
        try:
            return json.loads(BACKUP_FILE.read_text(encoding="utf-8"))
        except Exception:
            return None

    def save_backup(self, applied_speed: bool, applied_aux: bool) -> Path:
        """把实际改写的地址和原值写入文件，供 [D] 还原。

        多次独立调用（先调速度、再调聚集）时合并已有备份，避免后一次覆盖前一次。
        历史备份只读原始 JSON，不经过 load_backup()，防止污染 self._backup。
        """
        old = self._read_backup_raw()
        # 合并历史备份：已有文件里的地址保留，本次新改写的覆盖同地址
        merged: dict[str, dict[int, float]] = {}
        if old:
            for tag, bak in (old.get("backup") or {}).items():
                merged.setdefault(tag, {}).update(
                    {int(a): float(v) for a, v in bak.items()})
        for tag, bak in self._backup.items():
            merged.setdefault(tag, {}).update(bak)

        data = {
            "version": 1,
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "pid": self.pid,
            "gather_value": self.gather_value,
            "speed": self.speed,
            "applied_speed": bool(applied_speed) or bool(old.get("applied_speed", False)) if old else bool(applied_speed),
            "applied_aux": bool(applied_aux) or bool(old.get("applied_aux", False)) if old else bool(applied_aux),
            "backup": {
                tag: {str(addr): val for addr, val in bak.items()}
                for tag, bak in merged.items()
            },
        }
        BACKUP_FILE.parent.mkdir(parents=True, exist_ok=True)
        BACKUP_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        total = sum(len(b) for b in data["backup"].values())
        print(f"[备份] 已记录 {total} 个地址的原值 → {BACKUP_FILE}", flush=True)
        return BACKUP_FILE

    def load_backup(self) -> dict | None:
        """读取上次 [C] 保存的地址备份；没有或损坏则返回 None。"""
        if not BACKUP_FILE.exists():
            return None
        try:
            data = json.loads(BACKUP_FILE.read_text(encoding="utf-8"))
            self._backup = {
                str(tag): {int(addr): float(old) for addr, old in bak.items()}
                for tag, bak in data.get("backup", {}).items()
            }
            return data
        except Exception as e:
            print(f"[备份] 读取失败，无法按地址还原: {type(e).__name__}: {e}", flush=True)
            return None

    # ---------- 还原 ----------
    def restore_memory(self) -> int:
        if not self._backup:
            print("[还原] 没有地址备份记录，跳过内存还原。", flush=True)
            return 0
        if not self.h:
            self.open()
        total = 0
        for tag, backup in self._backup.items():
            cnt = 0
            for addr, old in backup.items():
                if self._write_double(addr, old):
                    cnt += 1
            total += cnt
            print(f"[还原] {tag}: {cnt}/{len(backup)}", flush=True)
        self._backup.clear()
        return total

    def restore_speed(self) -> bool:
        """变速还原：向管道写 1.0。游戏重启后管道不存在属正常情况，静默跳过。"""
        try:
            if self._pipe is None:
                self._pipe, self._pipe_k32 = _pipe_open()
            _pipe_write(self._pipe, self._pipe_k32, 1.0)
            print("[变速] 已还原为 1.0 倍速", flush=True)
            return True
        except Exception as e:
            print(f"[变速] 管道不可用，跳过变速还原（游戏可能已重启/未注入）: {e}", flush=True)
            return False

    def restore_all(self) -> None:
        data = self.load_backup()
        if data is None:
            print("[还原] 无可用地址备份（不存在/已损坏/已归档），跳过内存还原。", flush=True)
        else:
            try:
                self.open()
                saved_pid = data.get("pid", 0)
                if saved_pid and saved_pid != self.pid:
                    # 游戏重启后旧地址属于已退出的进程，写进新进程可能误改无关内存
                    print(f"[还原] 游戏进程已变化（备份 pid={saved_pid}，当前 pid={self.pid}），"
                          f"旧的内存修改已随进程退出而消失；跳过内存写入。", flush=True)
                else:
                    self.restore_memory()
            except Exception as e:
                print(f"[还原] 内存还原未完成: {type(e).__name__}: {e}", flush=True)
        # 变速还原与内存备份无关，始终尝试；管道不存在时会自动跳过
        self.restore_speed()
        if data is not None:
            archived = BACKUP_FILE.with_name("speedhack_backup_restored.json")
            try:
                BACKUP_FILE.replace(archived)
                print(f"[还原] 地址备份已归档 → {archived.name}", flush=True)
            except Exception as e:
                print(f"[还原] 备份归档失败: {e}", flush=True)

    def close(self) -> None:
        if self._pipe is not None:
            try:
                ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(self._pipe))
            except Exception:
                pass
            self._pipe = None
        if self.h:
            u.CloseHandle(self.h)
            self.h = None
