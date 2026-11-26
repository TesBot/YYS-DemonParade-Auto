"""连接与启动层 —— 复刻原版 module/device 的连接机制。

原版机制（逆向 module/device/* 得到）：
  1. 用工具包内置 adb（不是 PATH 里的 adb），路径 F:/YYSJio/toolkit/Lib/site-packages/adbutils/binaries/adb.exe
  2. adb connect 127.0.0.1:16384（MuMu12 默认，端口步长 32：16384/16416...，另一组 25600 起）
  3. 游戏包名 com.netease.onmyoji.wyzymnqsd_cps（阴阳师-MuMu模拟器专版）
  4. 三种控制后端：
     - mumumanager：MuMuManager.exe control -v <index> launch / app launch -pkg <包名>
     - adb：通用 adb 启停
     - win32：按窗口标题找 hwnd，PrintWindow 截图 + PostMessage 点击（不连 adb）
  5. 截图通道：nemu_ipc（MuMu 私有 DLL）/ adb screencap / window_win32
  6. 点击通道：minitouch / adb input tap / window_win32

本模块只做「找到 adb、连上设备、启停模拟器和游戏、诊断」，截图点击仍在 device.py。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path


def run(cmd, timeout=15, text=True, hide_window=True):
    """执行命令。Windows 下隐藏控制台窗口。"""
    kw = dict(capture_output=True, timeout=timeout, text=text,
              encoding="utf-8", errors="replace")
    if os.name == "nt" and hide_window:
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0
        kw["startupinfo"] = startup
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.run(cmd, **kw)


# ---------- adb 定位 ----------
ADB_CANDIDATES = [
    "F:/YYSJio/toolkit/Lib/site-packages/adbutils/binaries/adb.exe",
    "F:/YYSJio/toolkit/toolkit/Lib/site-packages/adbutils/binaries/adb.exe",
    "E:/rea-baiguiyexing/toolkit/adb.exe",
]


def find_adb(explicit: str = "") -> str:
    """按优先级找 adb：显式配置 > 项目内 > 原工具包 > PATH。"""
    if explicit and Path(explicit).is_file():
        return str(Path(explicit).resolve())
    # 项目内 tools/bin
    here = Path(__file__).resolve().parent.parent
    ADB_CANDIDATES.insert(2, str(here / "tools/bin/adb.exe"))
    for c in ADB_CANDIDATES:
        if c and Path(c).is_file():
            return str(Path(c).resolve())
    p = shutil.which("adb")
    return p or ""


def mumu_ports(start=16384, step=32, count=20):
    ports = [start + i * step for i in range(count)]
    ports += [25600 + i * step for i in range(count)]
    return sorted(set(ports))


def find_mumu_index(serial: str):
    """从 serial 里的端口推算 MuMu 实例 index。16384->0, 16416->1 ... 25600->0"""
    m = re.search(r"(\d{4,5})\s*$", str(serial))
    if not m:
        return None, None
    port = int(m.group(1))
    for base in (16384, 25600):
        if port >= base and (port - base) % 32 == 0:
            return str((port - base) // 32), f"127.0.0.1:{port}"
    return None, None


class ADB:
    """薄封装：指向具体 adb 二进制，默认带 -s serial。"""

    def __init__(self, adb_path: str, serial: str = ""):
        if not adb_path or not Path(adb_path).is_file():
            raise FileNotFoundError(
                "找不到 adb。请把 adb.exe 放到 tools/bin/，"
                "或在 config/default.yaml 填 device.adb 绝对路径。"
            )
        self.adb = adb_path
        self.serial = serial

    def _cmd(self, args):
        cmd = [self.adb]
        if self.serial:
            cmd += ["-s", self.serial]
        return cmd + [str(a) for a in args]

    def run(self, args, timeout=15):
        return run(self._cmd(args), timeout=timeout)

    def connect(self, serial: str = "") -> tuple[bool, str]:
        serial = serial or self.serial
        if "emulator-" in serial or re.match(r"^[a-zA-Z0-9]+$", serial):
            return True, "skip (usb/emulator serial)"
        r = run([self.adb, "connect", serial], timeout=15)
        msg = (r.stdout or "").strip()
        ok = "connected" in msg
        return ok, msg

    def devices(self) -> list[tuple[str, str]]:
        r = run([self.adb, "devices"], timeout=15)
        out = []
        for line in (r.stdout or "").splitlines()[1:]:
            parts = line.strip().split("\t")
            if len(parts) == 2:
                out.append((parts[0], parts[1]))
        return out

    def connected(self, serial: str = "") -> bool:
        serial = serial or self.serial
        return any(s == serial and st == "device" for s, st in self.devices())

    def shell(self, args, timeout=15):
        return self.run(["shell"] + list(args), timeout=timeout)

    def screenshot_bytes(self) -> bytes:
        cmd = self._cmd(["exec-out", "screencap", "-p"])
        r = run(cmd, timeout=20, text=False)
        raw = r.stdout or b""
        if raw[:16].find(b"\r\n") >= 0:
            raw = raw.replace(b"\r\n", b"\n")
        return raw

    def current_app(self) -> str:
        r = self.shell(["dumpsys", "window", "windows", "|", "grep", "mCurrentFocus"])
        return r.stdout or ""

    def is_app_running(self, package: str) -> bool:
        r = self.shell(["pidof", package])
        return bool((r.stdout or "").strip())


class MuMuManager:
    """MuMuManager.exe 封装：启停模拟器、启停游戏、查状态。"""

    def __init__(self, path: str = "", vmindex: str = "0", package: str = ""):
        self.path = self._resolve(path)
        self.vmindex = str(vmindex)
        self.package = package or "com.netease.onmyoji.wyzymnqsd_cps"

    @staticmethod
    def _resolve(path: str) -> str:
        candidates = []
        if path and Path(path).is_file():
            candidates.append(path)
        candidates += [
            "E:/MuMu/nx_main/MuMuManager.exe",
            "E:/MuMuPlayer-12.0/shell/MuMuManager.exe",
            "D:/MuMu/nx_main/MuMuManager.exe",
            "C:/MuMu/nx_main/MuMuManager.exe",
        ]
        for c in candidates:
            if c and Path(c).is_file():
                return str(Path(c).resolve())
        # 从原版配置读
        try:
            cfg = json.loads(Path("F:/YYSJio/toolkit/config/YYS1.json").read_text("utf-8"))
            p = cfg["script"]["device"].get("emulatorinfo_path", "")
            if p:
                p = p.replace("MuMuNxMain.exe", "MuMuManager.exe").replace(
                    "MuMuPlayer.exe", "MuMuManager.exe")
                if Path(p).is_file():
                    return p
        except Exception:
            pass
        return ""

    def available(self) -> bool:
        return bool(self.path and Path(self.path).is_file())

    def _cmd(self, *args):
        return [self.path] + list(args)

    def info(self, vmindex: str = "") -> dict:
        if not self.available():
            return {}
        idx = vmindex if vmindex is not None and vmindex != "" else self.vmindex
        r = run(self._cmd("info", "-v", str(idx)), timeout=15)
        try:
            return json.loads((r.stdout or "").strip())
        except Exception:
            return {}

    def is_running(self) -> bool:
        info = self.info()
        return info.get("player_state") == "start_finished"

    def start(self, show_window=True) -> bool:
        """MuMuPlayer.exe control -v <index> launch（可隐藏窗口）。"""
        if not self.available():
            return False
        player = self.path.replace("MuMuManager.exe", "MuMuPlayer.exe")
        if not Path(player).is_file():
            player = self.path
        cmd = [player, "control", "-v", self.vmindex, "launch"]
        if show_window:
            r = subprocess.Popen(cmd, creationflags=subprocess.CREATE_NO_WINDOW)
            return r.poll() is None
        r = run(cmd, timeout=15)
        return r.returncode == 0

    def shutdown(self) -> bool:
        if not self.available():
            return False
        r = run(self._cmd("control", "-v", self.vmindex, "shutdown"), timeout=15)
        return r.returncode == 0

    def app_start(self, package: str = "") -> bool:
        if not self.available():
            return False
        pkg = package or self.package
        r = run(self._cmd("control", "-v", self.vmindex, "app", "launch",
                          "-pkg", pkg), timeout=15)
        return r.returncode == 0

    def app_stop(self, package: str = "") -> bool:
        if not self.available():
            return False
        pkg = package or self.package
        r = run(self._cmd("control", "-v", self.vmindex, "app", "close",
                          "-pkg", pkg), timeout=15)
        return r.returncode == 0

    def app_status(self, package: str = "") -> str | None:
        if not self.available():
            return None
        pkg = package or self.package
        r = run(self._cmd("control", "-v", self.vmindex, "app", "info",
                          "-pkg", pkg), timeout=15)
        try:
            return json.loads((r.stdout or "").strip()).get("state")
        except Exception:
            return None


def find_game_window(titles: str, pid: int = 0):
    """按窗口标题找 hwnd（支持 | 分隔多候选），返回 (hwnd, title, pid)。"""
    try:
        import win32gui
        from win32process import GetWindowThreadProcessId
    except ImportError:
        return None
    candidates = [t.strip() for t in titles.replace("｜", "|").split("|") if t.strip()]
    keys = [c.lower() for c in candidates]
    matched = []

    def cb(h, _):
        if not win32gui.IsWindowVisible(h):
            return
        text = win32gui.GetWindowText(h)
        if not text:
            return
        low = text.lower()
        for i, k in enumerate(keys):
            if k in low:
                wpid = GetWindowThreadProcessId(h)[1]
                matched.append((i, (h, text, wpid)))
                break

    win32gui.EnumWindows(cb, None)
    matched.sort(key=lambda x: x[0])
    wins = [w for _, w in matched]
    if not wins:
        return None
    if len(wins) == 1:
        return wins[0]
    if pid > 0:
        for w in wins:
            if w[2] == pid:
                return w
    return wins[0]


def diagnose(cfg) -> dict:
    """连接诊断：返回各项状态，供 main.py doctor / debug.bat 用。"""
    out = {}
    adb_path = find_adb(str(cfg.get("device.adb", "")))
    out["adb_path"] = adb_path
    serial = str(cfg.get("device.serial", "127.0.0.1:16384"))
    out["serial"] = serial
    package = str(cfg.get("device.package", "com.netease.onmyoji.wyzymnqsd_cps"))
    out["package"] = package

    if not adb_path:
        out["adb"] = "NOT FOUND"
        return out

    try:
        adb = ADB(adb_path, serial)
        msg_connect = adb.connect(serial)[1]
        out["adb_connect"] = msg_connect.strip()
        devs = adb.devices()
        out["adb_devices"] = devs
        out["device_connected"] = adb.connected(serial)
        if adb.connected(serial):
            out["app_running"] = adb.is_app_running(package)
            out["screenshot_ok"] = len(adb.screenshot_bytes()) > 1000
        else:
            out["app_running"] = False
            out["screenshot_ok"] = False
    except Exception as e:
        out["adb_error"] = f"{type(e).__name__}: {e}"

    idx, s = find_mumu_index(serial)
    mumu = MuMuManager(str(cfg.get("device.mumu_manager", "")), idx or "0", package)
    out["mumu_manager"] = mumu.path or "NOT FOUND"
    out["mumu_vmindex"] = idx
    out["mumu_running"] = mumu.is_running() if mumu.available() else None

    title = str(cfg.get("device.window_title", "阴阳师-MuMu模拟器专版|阴阳师-网易游戏"))
    win = find_game_window(title, int(cfg.get("device.window_pid", 0) or 0))
    out["window"] = win or "NOT FOUND"
    return out
