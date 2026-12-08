# -*- coding: utf-8 -*-
"""无人值守运行支持：锁屏检测、RDP 会话保持（tscon）。

问题：Windows 一旦锁屏（Win+L / 屏保要求登录），Secure Desktop 会覆盖普通桌面，
所有 UI 自动化（PostMessage/PrintWindow）都无法作用到微信窗口。

三种场景的处理：
1) 只是关闭显示器（电源设置关屏）→ 会话仍解锁，自动化正常，无需处理。
2) 锁屏 → 本模块提供 ensure_unlocked() 检测；若处于锁屏则跳过本轮任务，
   等下次调度再跑（不会卡死）。
3) 无人值守（远程断开）→ 用 RDP + tscon 把会话从 RDP 转回本地控制台，
   会话保持解锁状态但不占用物理屏幕。

tscon 用法（需管理员权限）：
    tscon <会话ID> /dest:console
把当前 RDP 会话切回 console，RDP 断开后本地会话继续运行且保持解锁。
"""
import ctypes
import os
import subprocess
import sys

user32 = ctypes.WinDLL("user32", use_last_error=True)


def desktop_interactive():
    """当前会话是否可交互（未锁屏、未切到 Secure Desktop）。"""
    try:
        user32.OpenInputDesktop.restype = ctypes.c_void_p
        h = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
        if not h:
            return False
        user32.CloseDesktop(ctypes.c_void_p(h))
        return True
    except Exception:
        return False


def session_id():
    """当前进程所在会话 ID（用 ProcessIdToSessionId，最可靠）。"""
    try:
        sid = ctypes.c_ulong()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        if kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return None


def keep_session_alive():
    """尝试把当前会话从 RDP 切回 console，使会话在断开 RDP 后仍保持解锁运行。

    仅在通过 RDP 连接且拥有管理员权限时有意义；本地登录时调用无害。
    返回 (ok, message)。
    """
    sid = session_id()
    if sid is None:
        return False, "无法获取会话 ID"
    try:
        r = subprocess.run(["tscon", str(sid), "/dest:console"],
                           capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            return True, f"已将会话 {sid} 转回 console，RDP 可安全断开"
        err = (r.stderr or r.stdout or "").strip()
        return False, f"tscon 失败（需管理员权限）：{err[:200]}"
    except FileNotFoundError:
        return False, "系统缺少 tscon 命令"
    except Exception as e:
        return False, f"tscon 异常：{str(e)[:160]}"


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def status():
    """返回运行环境诊断信息，供设置页展示。"""
    return {
        "interactive": desktop_interactive(),
        "session_id": session_id(),
        "is_admin": is_admin(),
        "pid": os.getpid(),
    }
