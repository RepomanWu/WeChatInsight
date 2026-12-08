# -*- coding: utf-8 -*-
"""微信窗口「后台」操作基元：不移动光标、不占用屏幕。

微信 4.x 是 Qt/D3D 自绘窗口，常规 GDI 截图（BitBlt）全白；但
PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT=2) 能拿到完整画面，
且窗口即使被移到屏幕外（如 x=2100）也照样能抓到。实测非白像素 31%+。

配合 PostMessage 直接向窗口投递鼠标消息，即可做到：
- 完全不移动真实光标
- 窗口不显示在你的屏幕上（移出可视区域）
- 不需要窗口处于前台

坐标约定：本模块所有坐标都是「窗口客户区坐标」（相对窗口左上角），
与 PrintWindow 抓到的图像像素一一对应，便于图像识别后直接点击。
"""
import ctypes
import os
import time
from ctypes import wintypes

import numpy as np

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
user32.SetProcessDPIAware()

# ---------------------------------------------------------------- GDI 声明
user32.GetWindowDC.restype = wintypes.HDC
user32.GetWindowDC.argtypes = [wintypes.HWND]
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                            ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wintypes.HDC]
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MOUSEWHEEL = 0x020A
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
PW_RENDERFULLCONTENT = 2


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


# ---------------------------------------------------------------- 抓图
def capture(hwnd):
    """用 PrintWindow(PW_RENDERFULLCONTENT) 抓窗口画面，返回 (H, W, 3) RGB 数组。

    重要限制（实测）：
    - 窗口「可见但在屏幕外」→ 能正常抓到完整画面
    - 窗口被 SW_HIDE 隐藏 → D3D 交换链挂起，抓到全白，且隐藏后即使再显示
      也可能持续白屏，必须由用户操作微信才会恢复
    因此本模块绝不对微信窗口调用 SW_HIDE / ShowWindow(0)。
    """
    if not hwnd:
        return None
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    if w <= 0 or h <= 0:
        return None
    hdc = user32.GetWindowDC(hwnd)
    if not hdc:
        return None
    mdc = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    old = gdi32.SelectObject(mdc, bmp)
    try:
        user32.PrintWindow(hwnd, mdc, PW_RENDERFULLCONTENT)
        bi = BITMAPINFOHEADER()
        bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.biWidth = w
        bi.biHeight = -h
        bi.biPlanes = 1
        bi.biBitCount = 32
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
        arr = np.frombuffer(buf.raw, dtype=np.uint8).reshape(h, w, 4)
        return arr[:, :, [2, 1, 0]].copy()
    finally:
        gdi32.SelectObject(mdc, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mdc)
        user32.ReleaseDC(hwnd, hdc)


def is_blank(arr, threshold=0.5):
    """判断截图是否几乎全白（说明微信 D3D 未渲染，通常是窗口被隐藏过）。"""
    if arr is None:
        return True
    nonwhite = float((arr.min(axis=2) < 240).mean() * 100)
    return nonwhite < threshold


def client_size(hwnd):
    r = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(r))
    return r.right, r.bottom


# ---------------------------------------------------------------- 输入
def _lp(cx, cy):
    return ((int(cy) & 0xFFFF) << 16) | (int(cx) & 0xFFFF)


def click(hwnd, cx, cy, button="left", delay=0.35):
    """向窗口客户区 (cx, cy) 投递点击，不移动真实光标。"""
    lp = _lp(cx, cy)
    down, up, mk = ((WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON) if button == "left"
                    else (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON))
    user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lp)
    time.sleep(0.03)
    user32.PostMessageW(hwnd, down, mk, lp)
    time.sleep(0.04)
    user32.PostMessageW(hwnd, up, 0, lp)
    time.sleep(delay)


def dblclick(hwnd, cx, cy, delay=0.5):
    lp = _lp(cx, cy)
    user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lp)
    for _ in range(2):
        user32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lp)
        time.sleep(0.03)
        user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp)
        time.sleep(0.04)
    time.sleep(delay)


def wheel(hwnd, cx, cy, steps):
    """向窗口投递滚轮。steps>0 向上，<0 向下。

    注意：Qt 窗口处理 WM_MOUSEWHEEL 时依赖鼠标所在位置，而 PostMessage 不会
    真正移动鼠标，因此滚轮在部分场景下不生效。调用方应准备键盘兜底（PgUp/PgDn）。
    """
    lp = _lp(cx, cy)
    for _ in range(abs(int(steps))):
        delta = 120 if steps > 0 else -120
        user32.PostMessageW(hwnd, WM_MOUSEWHEEL, (delta & 0xFFFF) << 16, lp)
        time.sleep(0.06)
    time.sleep(0.25)


def key(hwnd, vk, delay=0.25):
    """投递按键（WM_KEYDOWN/UP）。vk 为虚拟键码。"""
    user32.PostMessageW(hwnd, WM_KEYDOWN, vk, 0)
    time.sleep(0.04)
    user32.PostMessageW(hwnd, WM_KEYUP, vk, 0)
    time.sleep(delay)


# ---------------------------------------------------------------- 窗口位置
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010


def move_offscreen(hwnd):
    """把微信窗口移到所有显示器之外（保持可见），用户完全看不到。

    严禁使用 SW_HIDE：微信 4.x 是 D3D 渲染，隐藏后交换链挂起会持续白屏，
    程序无法自行恢复（实测），必须用户手动操作微信才能恢复。
    移到屏幕外（可见但不在任何显示器内）则渲染正常，PrintWindow 也能抓到画面。
    返回原位置以便恢复。
    """
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    origin = (r.left, r.top)
    if not user32.IsWindowVisible(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE，绝不 SW_HIDE
        time.sleep(0.8)
    sw = user32.GetSystemMetrics(78)   # SM_CXVIRTUALSCREEN
    sl = user32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
    target_x = sl + sw + 50
    user32.SetWindowPos(hwnd, 0, target_x, 0, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
    time.sleep(0.6)
    return origin


def restore_pos(hwnd, origin):
    if not origin:
        return
    user32.SetWindowPos(hwnd, 0, origin[0], origin[1], 0, 0,
                        SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
    time.sleep(0.3)


def is_offscreen(hwnd):
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    sl = user32.GetSystemMetrics(76)
    sw = user32.GetSystemMetrics(78)
    return r.left >= sl + sw


# ---------------------------------------------------------------- DPI
def dpi_scale(hwnd):
    """返回窗口所在显示器的 DPI 缩放因子（1.0 = 100%，1.5 = 150%）。"""
    try:
        user32.GetDpiForWindow.restype = wintypes.UINT
        user32.GetDpiForWindow.argtypes = [wintypes.HWND]
        dpi = user32.GetDpiForWindow(hwnd)
        if dpi:
            return dpi / 96.0
    except Exception:
        pass
    return 1.0
