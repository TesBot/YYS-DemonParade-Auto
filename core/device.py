"""设备抽象层：截图 + 点击 + 滑动，支持 adb / minitouch / win32 后端。

原版用 MuMu 的 nemu_ipc 截图 + minitouch 点击。这里做成可插拔，
任何后端只要实现 screenshot() / click() / swipe() 即可。

Win32 后端：截图 BitBlt（后台），点击 PostMessage（后台）——完全复刻原版
window_win32.py。前提：脚本必须以管理员运行，否则 UIPI 拦截消息导致静默无效。
PostMessage 不碰真实光标、不改前台窗口，游戏窗口可以被其它窗口覆盖。
"""
from __future__ import annotations

import random
import socket
import subprocess
import time
from abc import ABC, abstractmethod
import ctypes

from .connection import find_game_window


def is_admin() -> bool:
    """当前进程是否具备管理员权限。游戏常以管理员运行，脚本必须同级才能注入输入。"""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


class DeviceBase(ABC):
    def __init__(self, jitter: int = 6, click_delay: float = 0.03):
        # 抗检测：点击坐标随机偏移 + 随机延迟
        self.jitter = jitter
        self.click_delay = click_delay

    @abstractmethod
    def screenshot(self):
        """返回 BGR numpy ndarray。"""

    @abstractmethod
    def click(self, x: int, y: int) -> None:
        """点击绝对坐标。"""

    def swipe(self, x1: int, y1: int, x2: int, y2: int,
              duration_ms: int = 300) -> None:
        """滑动手势；不支持的后端抛异常，由子类覆盖。"""
        raise NotImplementedError(f"{type(self).__name__} 不支持 swipe")

    def click_human(self, x: int, y: int) -> tuple[int, int]:
        """带随机偏移和延迟的点击，返回实际落点。"""
        jx = random.randint(-self.jitter, self.jitter)
        jy = random.randint(-self.jitter, self.jitter)
        px, py = max(0, x + jx), max(0, y + jy)
        self.click(px, py)
        time.sleep(self.click_delay + random.random() * 0.02)
        return px, py

    def close(self) -> None:
        pass


class ADBDevice(DeviceBase):
    """通过 adb 截图与点击（自动定位内置 adb，兼容 MuMu/雷电等）。"""

    def __init__(self, serial: str = "127.0.0.1:16384", adb: str = "", **kw):
        super().__init__(**kw)
        from .connection import find_adb, ADB
        self.serial = serial
        self.adb = find_adb(adb)
        if not self.adb:
            raise FileNotFoundError(
                "找不到 adb.exe。请把 adb.exe 放到项目 tools/bin/ 下，"
                "或在 config/default.yaml 的 device.adb 填绝对路径。"
            )
        self.conn = ADB(self.adb, serial)
        # 连接设备（原版 Connection.__init__ 里的 adb_connect）
        self.conn.connect(serial)
        if not self.conn.connected(serial):
            raise RuntimeError(
                f"设备 {serial} 未连接。请先启动 MuMu 模拟器，或运行 connect.bat 诊断。"
            )

    def _run(self, args: list[str], binary: bool = False):
        r = self.conn.run(args, timeout=20)
        if r.returncode != 0:
            raise RuntimeError(f"adb 命令失败: {args} -> {(r.stderr or '').strip()}")
        return r.stdout.encode("utf-8") if isinstance(r.stdout, str) else r.stdout

    def screenshot(self):
        import numpy as np
        import cv2
        raw = self.conn.screenshot_bytes()
        if len(raw) < 100:
            raise RuntimeError("adb screencap 返回空数据，模拟器可能未就绪")
        arr = np.frombuffer(raw, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            raise RuntimeError("adb screencap 解码失败")
        return img

    def click(self, x: int, y: int) -> None:
        self.conn.run(["shell", "input", "tap", str(x), str(y)])

    def swipe(self, x1: int, y1: int, x2: int, y2: int,
              duration_ms: int = 300) -> None:
        self.conn.run(["shell", "input", "swipe", str(x1), str(y1),
                       str(x2), str(y2), str(duration_ms)])


class MiniTouchDevice(DeviceBase):
    """minitouch 快速点击（原版默认）。截图走 adb。

    Windows 上 MuMu 常用 TCP 转发，端口按实际填写；连不上时自动回退 adb。
    """

    def __init__(self, serial: str = "127.0.0.1:16384",
                 minitouch_addr: tuple[str, int] = ("127.0.0.1", 1111), **kw):
        super().__init__(**kw)
        self.serial = serial
        self.addr = minitouch_addr
        self._adb_kwargs = kw
        self._adb = None

    @property
    def adb(self):
        """延迟创建 ADB 回退设备，避免仅构造对象时要求模拟器在线。"""
        if self._adb is None:
            self._adb = ADBDevice(serial=self.serial, **self._adb_kwargs)
        return self._adb

    def screenshot(self):
        return self.adb.screenshot()

    def click(self, x: int, y: int) -> None:
        payload = f"d 0 {x} {y} 50\nc\nu 0\nc\n".encode()
        try:
            with socket.create_connection(self.addr, timeout=2) as s:
                s.sendall(payload)
        except OSError:
            self.adb.click(x, y)

    def swipe(self, x1: int, y1: int, x2: int, y2: int,
              duration_ms: int = 300) -> None:
        try:
            with socket.create_connection(self.addr, timeout=2) as s:
                s.sendall(f"d 0 {x1} {y1} 50\nc\n".encode())
                time.sleep(max(duration_ms, 30) / 1000.0)
                s.sendall(f"m 0 {x2} {y2} 50\nc\nu 0\nc\n".encode())
        except OSError:
            self.adb.swipe(x1, y1, x2, y2, duration_ms)


class Win32Device(DeviceBase):
    """Win32 窗口控制 —— 截图后台 BitBlt，点击后台 PostMessage

    完全复刻原版 module/device/method/window_win32.py：
      - 截图：BitBlt 抓客户区（不受遮挡影响），全黑回退 PrintWindow
      - 点击：PostMessage 投递 WM_MOUSEMOVE/DOWN/UP 到渲染控件（后台）

    【重要】游戏 onmyoji.exe 以管理员权限运行（Elevated=1），Windows UIPI 会
    拦截低权限进程的消息。因此脚本必须也以管理员运行（menu.bat 自动 UAC 提权）。
    实测（tools/test_postmsg_admin.py）：提权后 PostMessage 点击生效，
    且**前台窗口与真实光标都不变**——窗口可被覆盖、不抢焦点、不抢鼠标，
    与原版行为一致。非管理员时消息静默无效。

    截图统一缩放为 1280x720 逻辑坐标，点击坐标按比例反算到控件客户区。
    依赖 pywin32：pip install pywin32
    """
    LOGICAL_W = 1280
    LOGICAL_H = 720
    PW_CLIENTONLY = 0x1
    PW_RENDERFULLCONTENT = 0x2

    def __init__(self, window_title: str = "", hwnd: int = 0,
                 window_pid: int = 0, **kw):
        super().__init__(**kw)
        self.window_title = window_title
        self.hwnd = hwnd
        self.window_pid = window_pid
        self._scale = (1.0, 1.0)
        self._size = (self.LOGICAL_W, self.LOGICAL_H)

    # ---------- 窗口定位 ----------
    def _resolve_hwnd(self):
        if self.hwnd:
            return self.hwnd
        try:
            import win32gui
        except ImportError:
            raise RuntimeError("win32 后端需要 pywin32：pip install pywin32")
        found = find_game_window(self.window_title, self.window_pid)
        if found:
            self.hwnd = found[0]
        return self.hwnd

    def _restore_window(self):
        """窗口最小化时客户区为 0，无法截图。按原版逻辑自动还原显示。"""
        import win32gui
        hwnd = self._resolve_hwnd()
        if not hwnd:
            return
        try:
            import win32con
            if win32gui.IsIconic(hwnd):
                # MuMu 的 Win32Window 容器对 SW_RESTORE 无响应，
                # 必须 PostMessage WM_SYSCOMMAND/SC_RESTORE 才能还原
                win32gui.PostMessage(hwnd, win32con.WM_SYSCOMMAND, 0xF120, 0)
                time.sleep(0.7)
                if win32gui.IsIconic(hwnd):
                    win32gui.ShowWindow(hwnd, 9)  # SW_RESTORE 兜底
                    time.sleep(0.5)
            elif not win32gui.IsWindowVisible(hwnd):
                win32gui.ShowWindow(hwnd, 5)  # SW_SHOW
                time.sleep(0.3)
        except Exception:
            pass

    def _client_size(self):
        import win32gui
        hwnd = self._resolve_hwnd()
        if not hwnd:
            return 0, 0
        l, t, r, b = win32gui.GetClientRect(hwnd)
        if r - l <= 0 or b - t <= 0:
            self._restore_window()
            l, t, r, b = win32gui.GetClientRect(hwnd)
        return r - l, b - t

    def _logical_to_client(self, x, y):
        # 关键：必须基于实时客户区尺寸计算，不能依赖 screenshot() 缓存的 _scale。
        # 导航阶段可能先点击后截图；若 _scale 还是默认(1,1)，逻辑坐标会被当成
        # 客户区坐标，加上窗口偏移后落到屏幕外（实测 screen=(2578,1349) 超出
        # 2560x1440，WindowFromPoint=0），点击静默失效。
        cw, ch = self._client_size()
        if cw > 0 and ch > 0:
            self._scale = (cw / self.LOGICAL_W, ch / self.LOGICAL_H)
            self._size = (cw, ch)
        sx, sy = self._scale
        return int(x * sx), int(y * sy)

    # ---------- 截图 ----------
    def _capture(self, method: str):
        import win32gui, win32ui, win32con
        import numpy as np
        hwnd = self._resolve_hwnd()
        w, h = self._size
        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(mfc_dc, w, h)
        save_dc.SelectObject(bmp)
        try:
            if method == "bitblt":
                wl, wt, _, _ = win32gui.GetWindowRect(hwnd)
                csx, csy = win32gui.ClientToScreen(hwnd, (0, 0))
                ox, oy = csx - wl, csy - wt
                save_dc.BitBlt((0, 0), (w, h), mfc_dc, (ox, oy), win32con.SRCCOPY)
            else:  # printwindow
                import ctypes
                from ctypes import wintypes
                u = ctypes.windll.user32
                u.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
                u.PrintWindow.restype = wintypes.BOOL
                ok = u.PrintWindow(hwnd, save_dc.GetSafeHdc(),
                                   self.PW_CLIENTONLY | self.PW_RENDERFULLCONTENT)
                if not ok:
                    u.PrintWindow(hwnd, save_dc.GetSafeHdc(), self.PW_CLIENTONLY)
            bits = bmp.GetBitmapBits(True)
            img = np.frombuffer(bits, dtype="uint8").reshape(h, w, 4)
            return img
        finally:
            win32gui.DeleteObject(bmp.GetHandle())
            save_dc.DeleteDC()
            mfc_dc.DeleteDC()
            try:
                win32gui.ReleaseDC(hwnd, hwnd_dc)
            except Exception:
                pass

    def screenshot(self):
        import cv2
        import numpy as np
        hwnd = self._resolve_hwnd()
        if not hwnd:
            raise RuntimeError(
                f"找不到窗口：{self.window_title}。请确认阴阳师已启动，"
                "或运行 connect.bat 诊断。"
            )
        w, h = self._client_size()
        if w <= 0 or h <= 0:
            raise RuntimeError("窗口客户区尺寸无效，请不要最小化窗口")
        self._size = (w, h)
        self._scale = (w / self.LOGICAL_W, h / self.LOGICAL_H)

        img = None
        try:
            img = self._capture("bitblt")
        except Exception:
            img = None
        if img is None or not img[:, :, :3].any():
            try:
                pw = self._capture("printwindow")
                if pw is not None and pw[:, :, :3].any():
                    img = pw
            except Exception:
                pass
        if img is None or not img[:, :, :3].any():
            raise RuntimeError("窗口截图为纯黑，BitBlt/PrintWindow 均未取到画面")

        rgb = cv2.cvtColor(img, cv2.COLOR_BGRA2RGB)
        if (w, h) != (self.LOGICAL_W, self.LOGICAL_H):
            interp = cv2.INTER_AREA if (w > self.LOGICAL_W or h > self.LOGICAL_H) \
                else cv2.INTER_LINEAR
            rgb = cv2.resize(rgb, (self.LOGICAL_W, self.LOGICAL_H), interpolation=interp)
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)  # 统一返回 BGR

    # ---------- 点击 ----------
    def _resolve_target(self, x, y):
        """逻辑坐标 -> (子控件hwnd, 控件内相对坐标)"""
        import win32gui, win32api, win32con, ctypes
        from ctypes import wintypes
        hwnd = self._resolve_hwnd()
        cx, cy = self._logical_to_client(x, y)
        try:
            sx, sy = win32gui.ClientToScreen(hwnd, (cx, cy))
        except Exception:
            return hwnd, cx, cy

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        u = ctypes.windll.user32
        u.RealChildWindowFromPoint.argtypes = [wintypes.HWND, POINT]
        u.RealChildWindowFromPoint.restype = wintypes.HWND
        target = hwnd
        for _ in range(16):
            tx, ty = win32gui.ScreenToClient(target, (sx, sy))
            child = int(u.RealChildWindowFromPoint(target, POINT(tx, ty)) or 0)
            if not child or child == target:
                break
            target = child
        tx, ty = win32gui.ScreenToClient(target, (sx, sy))
        return target, tx, ty

    # 后台点击：完全复刻原版 window_win32.click_window_win32
    # 提权后用 PostMessage 投递鼠标消息，前台窗口/真实光标都不受影响
    # （实测 tools/test_postmsg_admin.py：点后前台与光标均未变，界面正常切换）。
    # 关键前提：脚本必须以管理员运行，否则 UIPI 拦截导致消息静默无效。

    def _post_click(self, target, cx, cy):
        """向窗口投递一次完整点击消息序列（原版顺序 + 随机按压时长）。"""
        import win32gui, win32api, win32con
        lp = win32api.MAKELONG(int(cx), int(cy))
        press = random.randint(50, 120) / 1000.0   # 原版 press 随机范围
        win32gui.PostMessage(target, win32con.WM_MOUSEMOVE, 0, lp)
        win32gui.PostMessage(target, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lp)
        time.sleep(press)
        win32gui.PostMessage(target, win32con.WM_LBUTTONUP, 0, lp)

    def click(self, x: int, y: int) -> None:
        """后台点击：PostMessage 投递，不抢前台、不抢鼠标、窗口可被覆盖。"""
        import win32gui
        if not is_admin():
            raise RuntimeError(
                "当前不是管理员权限，游戏是管理员进程，UIPI 会拦截点击。"
                "请双击 menu.bat（会自动 UAC 提权）后再运行。"
            )
        hwnd = self._resolve_hwnd()
        cx, cy = self._logical_to_client(x, y)
        # 复刻原版：找渲染子控件，把客户区坐标换算成目标控件内坐标
        target, tx, ty = self._resolve_target(x, y)
        self._post_click(target, tx, ty)

    def swipe(self, x1, y1, x2, y2, duration_ms=300):
        """后台拖拽：PostMessage 序列，不碰真实光标。"""
        import win32gui, win32api, win32con
        from math import dist
        if not is_admin():
            raise RuntimeError("swipe 需要管理员权限（同 click）")
        target, _, _ = self._resolve_target(x1, y1)

        def to_target(x, y):
            cx, cy = self._logical_to_client(x, y)
            sx, sy = win32gui.ClientToScreen(self._resolve_hwnd(), (cx, cy))
            return win32gui.ScreenToClient(target, (sx, sy))

        tx, ty = to_target(x1, y1)
        win32gui.PostMessage(target, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON,
                             win32api.MAKELONG(int(tx), int(ty)))
        steps = max(int(dist((x1, y1), (x2, y2)) / 8), 10)
        for i in range(1, steps + 1):
            ix = x1 + (x2 - x1) * i / steps
            iy = y1 + (y2 - y1) * i / steps
            tx, ty = to_target(ix, iy)
            win32gui.PostMessage(target, win32con.WM_MOUSEMOVE, win32con.MK_LBUTTON,
                                 win32api.MAKELONG(int(tx), int(ty)))
            time.sleep((10 + random.randint(-2, 3)) / 1000.0)
        tx, ty = to_target(x2, y2)
        win32gui.PostMessage(target, win32con.WM_LBUTTONUP, 0,
                             win32api.MAKELONG(int(tx), int(ty)))


def build_device(config) -> DeviceBase:
    """按配置构造设备。config.get('device.backend') 决定后端。"""
    backend = str(config.get("device.backend", "adb")).lower()
    common = dict(
        jitter=int(config.get("device.jitter", 6)),
        click_delay=float(config.get("device.click_delay", 0.03)),
    )
    serial = str(config.get("device.serial", "127.0.0.1:16384"))
    if backend == "minitouch":
        addr = config.get("device.minitouch_addr", "127.0.0.1:1111")
        if isinstance(addr, str) and ":" in addr:
            h, p = addr.rsplit(":", 1)
            addr = (h, int(p))
        return MiniTouchDevice(serial=serial, minitouch_addr=tuple(addr), **common)
    if backend == "win32":
        return Win32Device(
            window_title=str(config.get("device.window_title", "")),
            window_pid=int(config.get("device.window_pid", 0) or 0), **common)
    return ADBDevice(serial=serial, adb=str(config.get("device.adb", "")), **common)
