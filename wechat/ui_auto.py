# -*- coding: utf-8 -*-
"""微信 4.x Windows 客户端 UI 自动化基元。

微信 4.x 是纯 Qt/D3D 自绘窗口，UI Automation 拿不到控件树，GDI 截图全白。
因此这里用三件套：
- WGC（windows-capture）全屏抓帧，用于「看清界面、定位气泡」
- keybd_event / mouse_event 模拟热键、点击、滚轮、按键
- 剪贴板 + Ctrl+V 输入中文（keybd_event 无法直接输入中文）

坐标一律是「真实屏幕像素」（1920x1080），截图也按真实像素返回，二者直接对应。
"""
import ctypes
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.SetProcessDPIAware()

WINDOW_TITLE = "微信"
VK = {"ctrl": 0x11, "alt": 0x12, "shift": 0x10, "esc": 0x1B, "enter": 0x0D,
      "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "space": 0x20,
      "home": 0x24, "end": 0x23, "pgup": 0x21, "pgdn": 0x22, "tab": 0x09,
      "backspace": 0x08}


# ---------------------------------------------------------------- 窗口
def find_window(include_hidden=False):
    """返回微信主窗口句柄；找不到返回 0。

    include_hidden=True 时也返回已隐藏的窗口（Ctrl+Alt+W 会把窗口隐藏但句柄仍在）。
    """
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _):
        if not include_hidden and not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        if buf.value == WINDOW_TITLE:
            found.append(hwnd)
        return True

    user32.EnumWindows(_cb, 0)
    if not found:
        return 0
    # 取面积最大的那个（主窗口）；隐藏窗口的 rect 仍保留，可用于比较
    best, best_area = 0, -1
    for h in found:
        r = wintypes.RECT()
        user32.GetWindowRect(h, ctypes.byref(r))
        area = (r.right - r.left) * (r.bottom - r.top)
        if area > best_area:
            best, best_area = h, area
    return best


def window_rect(hwnd=None):
    hwnd = hwnd or find_window()
    if not hwnd:
        return None
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return (r.left, r.top, r.right, r.bottom)


def is_foreground(hwnd=None):
    hwnd = hwnd or find_window()
    return bool(hwnd) and user32.GetForegroundWindow() == hwnd


# ---------------------------------------------------------------- 输入
def _vk(key):
    """把 'a'/'A'/0x41 统一转成虚拟键码。"""
    if isinstance(key, int):
        return key
    k = str(key)
    if k in VK:
        return VK[k]
    if len(k) == 1 and k.isalnum():
        return ord(k.upper())
    raise KeyError(key)


def _key(vk, up=False):
    user32.keybd_event(vk, 0, 2 if up else 0, 0)


def tap(vk, hold=0.03, gap=0.03):
    vk = _vk(vk)
    _key(vk)
    time.sleep(hold)
    _key(vk, True)
    time.sleep(gap)


def hotkey(*keys):
    vks = [_vk(k) for k in keys]
    for v in vks:
        _key(v)
        time.sleep(0.04)
    for v in reversed(vks):
        _key(v, True)
        time.sleep(0.03)


def is_maximized(hwnd=None):
    hwnd = hwnd or find_window()
    if not hwnd:
        return False
    return bool(user32.IsZoomed(hwnd))


def maximize(hwnd=None):
    hwnd = hwnd or find_window()
    if not hwnd:
        return 0
    if not is_maximized(hwnd):
        user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
        time.sleep(0.8)
    return hwnd


def activate(wait=1.2, force_max=True):
    """唤起并最大化微信主窗口。

    注意：Ctrl+Alt+W 是「显示/隐藏」开关，连按会把窗口重新隐藏。因此：
    1) 先找可见窗口；2) 找不到再找隐藏窗口，直接 ShowWindow 还原；
    3) 都没有才用热键唤起。
    """
    hwnd = find_window()
    if not hwnd:
        # 可能是被热键隐藏了，句柄仍在
        hwnd = find_window(include_hidden=True)
        if hwnd:
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.8)
    if not hwnd:
        for _ in range(2):
            hotkey("ctrl", "alt", 0x57)  # W
            for _ in range(10):
                time.sleep(0.4)
                hwnd = find_window()
                if hwnd:
                    break
            if hwnd:
                break
    if not hwnd:
        return 0
    if not user32.IsWindowVisible(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        time.sleep(0.4)
    if force_max:
        maximize(hwnd)
    if not is_foreground(hwnd):
        user32.SetForegroundWindow(hwnd)
        time.sleep(wait)
    if not is_foreground(hwnd):
        # SetForegroundWindow 受限时的兜底：先最小化再还原，通常能抢到前台
        user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
        time.sleep(0.2)
        user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
        time.sleep(0.5)
    return hwnd


def click(x, y, delay=0.25):
    user32.SetCursorPos(int(x), int(y))
    time.sleep(delay)
    user32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.04)
    user32.mouse_event(0x0004, 0, 0, 0, 0)


def dblclick(x, y, delay=0.25):
    user32.SetCursorPos(int(x), int(y))
    time.sleep(delay)
    for _ in range(2):
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        time.sleep(0.03)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
        time.sleep(0.03)


def move(x, y):
    user32.SetCursorPos(int(x), int(y))


def wheel(steps, x=None, y=None):
    """滚轮：steps>0 向上，steps<0 向下（每步 120）。"""
    if x is not None and y is not None:
        move(x, y)
        time.sleep(0.1)
    amount = int(steps) * 120
    user32.mouse_event(0x0800, 0, 0, amount, 0)


def _set_clipboard(text):
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    data = text.encode("utf-16-le") + b"\x00\x00"
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not h:
        return False
    p = kernel32.GlobalLock(h)
    if not p:
        return False
    ctypes.memmove(p, data, len(data))
    kernel32.GlobalUnlock(h)
    for _ in range(6):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.1)
    else:
        return False
    try:
        user32.EmptyClipboard()
        user32.SetClipboardData(CF_UNICODETEXT, h)
    finally:
        user32.CloseClipboard()
    return True


def paste(text):
    """把文本写进剪贴板并 Ctrl+V（中文输入唯一可靠方式）。"""
    if not _set_clipboard(text):
        return False
    time.sleep(0.12)
    hotkey("ctrl", 0x56)  # V
    time.sleep(0.25)
    return True


# ---------------------------------------------------------------- 截图
def screenshot():
    """WGC 抓主屏全帧，返回 (H, W, 3) RGB numpy 数组；失败返回 None。"""
    from windows_capture import WindowsCapture, Frame, InternalCaptureControl
    got = {}

    cap = WindowsCapture(monitor_index=1, cursor_capture=False, draw_border=False)

    @cap.event
    def on_frame_arrived(frame: Frame, control: InternalCaptureControl):
        got["f"] = frame.frame_buffer.copy()
        control.stop()

    @cap.event
    def on_closed():
        pass

    try:
        cap.start()
    except Exception:
        return None
    f = got.get("f")
    if f is None:
        return None
    return f[:, :, [2, 1, 0]]


def save_shot(path):
    arr = screenshot()
    if arr is None:
        return None
    from PIL import Image
    Image.fromarray(arr).save(path)
    return path
