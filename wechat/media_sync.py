"""模拟微信客户端逐条打开图片 / 视频 / 文件，触发微信下载原文件。

背景：微信 4.x 不会主动下载历史媒体原文件，只有「在客户端里看到/打开」时才下载：
- 图片：点开大图后点顶部「查看原图」→ 落盘 `<hash>_h.dat`（真原图）
- 视频：点开播放后点顶部「查看原视频」→ 落盘 `<hash>_raw.mp4`（原视频，实测 41MB）
- 文件：文件列表右键 → 下载 → 落盘 `msg/file/<month>/<原名>`

两种运行模式（由参数 background 控制）：
- 前台模式（默认）：真实鼠标键盘操作，最可靠，但运行期间占用屏幕。
- 后台模式：把微信窗口移到所有显示器之外（**保持可见**，绝不 SW_HIDE——
  微信 D3D 渲染隐藏后会永久白屏且程序无法恢复，实测确认），再用 PostMessage
  投递点击、PrintWindow 抓窗口画面做图像识别。实测可完成面板打开、缩略图点开、
  查看器弹出等全部操作，不移动真实光标、不占用屏幕。
  唯一例外：搜索切换会话需要输入中文，需短暂前台（几秒）。

增量语义：只处理 media_resolve 判定为 thumb / missing 的消息所在会话；
每次运行都是「先算未下载数量 → 点开 → 再算」，因此关机漏跑的部分下次会自动补上。
"""
import ctypes
import os
import time
from ctypes import wintypes

import numpy as np

from core import appdb
from wechat import media_resolve, ui_auto, win_capture as wc

# ---------------- 前台模式坐标（屏幕绝对像素，微信最大化 1920x1080）
SEARCH_BOX = (205, 78)
BUBBLE_BTN = (1763, 66)

# ---------------- 面板内相对坐标（面板窗口左上角为原点，与 DPI 无关）
PANEL_TAB_DY = 142          # 标签行
TAB_FILE_DX = 54            # 「文件」
TAB_MEDIA_DX = 170          # 「图片与视频」
PANEL_GRID_Y0 = 318         # 网格首行
PANEL_GRID_ROW_H = 202      # 网格行高
PANEL_GRID_COLS = 4         # 每行 4 个缩略图

# ---------------- 后台模式坐标（微信客户区/PrintWindow 图像坐标）
BG_BUBBLE_BTN = (1768, 86)      # 聊天头部「聊天记录」气泡按钮
BG_SEARCH_BOX = (210, 83)       # 左上搜索框

VIEWER_TITLES = ("图片和视频", "视频", "图片")


# ---------------------------------------------------------------- 环境检测
def desktop_interactive():
    """桌面是否处于可交互状态（未锁屏、未切换会话）。锁屏时 UI 自动化必然失败。"""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        h = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
        if not h:
            return False
        user32.CloseDesktop(h)
        return True
    except Exception:
        return False


def _visible_windows():
    """返回 {hwnd: (title, rect)}。"""
    user32 = wc.user32
    out = {}

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        b = ctypes.create_unicode_buffer(n + 2)
        user32.GetWindowTextW(hwnd, b, n + 2)
        r = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        out[hwnd] = (b.value, (r.left, r.top, r.right, r.bottom))
        return True

    user32.EnumWindows(cb, 0)
    return out


def _find_panel():
    """找聊天记录面板窗口（校验在屏幕内，排除离屏残留窗口）。"""
    user32 = wc.user32
    sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    for hwnd, (title, rect) in _visible_windows().items():
        if "聊天记录" not in title:
            continue
        l, t, r, b = rect
        if r - l < 300 or b - t < 300:
            continue
        if l < -100 or t < -100 or r > sw + 100 or b > sh + 100:
            continue
        return hwnd, rect
    return None, None


def _find_viewer():
    """找图片/视频查看器窗口。"""
    user32 = wc.user32
    sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    for hwnd, (title, rect) in _visible_windows().items():
        if title not in VIEWER_TITLES:
            continue
        l, t, r, b = rect
        if r - l < 300 or b - t < 300:
            continue
        if l < -100 or t < -100 or r > sw + 100 or b > sh + 100:
            continue
        return hwnd, rect
    return None, None


# ---------------------------------------------------------------- 待下载统计
def _pending_rows(group_id, since):
    rows = appdb.query(
        "SELECT * FROM messages WHERE group_id=? AND has_media=1 AND create_time>=? "
        "AND type IN ('3','43','49') ORDER BY create_time DESC", (group_id, since))
    return [r for r in rows if media_resolve._wants_media(r)]


def _status_counts(rows):
    if not rows:
        return {"full": 0, "thumb": 0, "missing": 0, "pending": 0}
    hashes = media_resolve.fetch_hashes(rows)
    c = {"full": 0, "thumb": 0, "missing": 0}
    for r in rows:
        hs = hashes.get((r.get("shard"), int(r.get("local_id") or 0))) or set()
        m = media_resolve.resolve_one(r, hs)
        st = (m or {}).get("status") or "missing"
        c[st] = c.get(st, 0) + 1
    c["pending"] = c["thumb"] + c["missing"]
    return c


def pending_groups(days=30, min_pending=1):
    """列出仍有未下载媒体的会话（按待下载数量倒序）。"""
    media_resolve.invalidate()
    since = int(time.time()) - max(1, int(days)) * 86400
    out = []
    for g in appdb.query("SELECT id, display_name FROM groups ORDER BY id"):
        rows = _pending_rows(g["id"], since)
        if not rows:
            continue
        c = _status_counts(rows)
        if c["pending"] >= min_pending:
            out.append({"group_id": g["id"], "name": g["display_name"], **c})
    out.sort(key=lambda x: -x["pending"])
    return out


def _snap_media():
    """记录图片/视频/文件三类媒体的 (path, size) 快照。"""
    import glob
    from core import paths
    acc = paths.account_root()
    snap = {}
    for base in (os.path.join(acc, "msg", "attach", "*", "*", "Img", "*"),
                 os.path.join(acc, "msg", "video", "*", "*"),
                 os.path.join(acc, "msg", "file", "*", "*")):
        for p in glob.glob(base):
            try:
                snap[p] = os.path.getsize(p)
            except OSError:
                pass
    return snap


# ================================================================ 操作抽象
class Worker:
    """把「点击 / 抓图 / 滚动 / 按键」抽象成前台/后台两套实现。

    后台模式所有坐标都是「窗口图像坐标」，内部转换成客户区坐标后 PostMessage。
    前台模式坐标是屏幕绝对坐标，直接真实鼠标操作。
    """

    def __init__(self, background=False):
        self.bg = bool(background)
        self.hwnd = 0
        self.origin = None          # 后台模式下微信窗口原位置

    # ---------------- 生命周期
    def begin(self):
        """准备运行环境。后台模式会把微信移到屏幕外。"""
        self.hwnd = ui_auto.activate()
        if not self.hwnd:
            return False
        if self.bg:
            self.origin = wc.move_offscreen(self.hwnd)
        return True

    def end(self):
        """恢复环境。"""
        try:
            if self.bg and self.hwnd and self.origin:
                wc.restore_pos(self.hwnd, self.origin)
                self.hwnd = ui_auto.activate()
        except Exception:
            pass

    # ---------------- 抓图
    def grab(self, hwnd=None):
        """返回 (arr, origin)，origin 是该图左上角对应的窗口图像坐标原点。"""
        if self.bg:
            target = hwnd or self.hwnd
            return wc.capture(target), (0, 0)
        return ui_auto.screenshot(), (0, 0)

    # ---------------- 坐标换算
    def _to_screen(self, hwnd, ix, iy):
        """窗口图像坐标 -> 屏幕绝对坐标。"""
        r = wintypes.RECT()
        wc.user32.GetWindowRect(hwnd, ctypes.byref(r))
        return r.left + int(ix), r.top + int(iy)

    @staticmethod
    def _screen_to_client(hwnd, sx, sy):
        pt = wintypes.POINT(int(sx), int(sy))
        wc.user32.ScreenToClient(hwnd, ctypes.byref(pt))
        return pt.x, pt.y

    # ---------------- 点击
    def click_img(self, hwnd, ix, iy, delay=0.4):
        """按窗口图像坐标 (ix, iy) 点击。hwnd 为 None 表示微信主窗口。"""
        target = hwnd or self.hwnd
        if not self.bg:
            x, y = self._to_screen(target, ix, iy)
            ui_auto.click(x, y)
            time.sleep(delay)
            return
        sx, sy = self._to_screen(target, ix, iy)
        cx, cy = self._screen_to_client(target, sx, sy)
        wc.click(target, cx, cy, delay=delay)

    def right_click_img(self, hwnd, ix, iy, delay=0.9):
        if not self.bg:
            x, y = self._to_screen(hwnd or self.hwnd, ix, iy)
            ui_auto.user32.SetCursorPos(int(x), int(y))
            time.sleep(0.25)
            ui_auto.user32.mouse_event(0x0008, 0, 0, 0, 0)
            time.sleep(0.05)
            ui_auto.user32.mouse_event(0x0010, 0, 0, 0, 0)
            time.sleep(delay)
            return
        target = hwnd or self.hwnd
        sx, sy = self._to_screen(target, ix, iy)
        cx, cy = self._screen_to_client(target, sx, sy)
        wc.click(target, cx, cy, button="right", delay=delay)

    # ---------------- 滚动
    def scroll_up(self, hwnd, ix, iy, steps=8):
        """向上滚动（看更早内容）。后台模式滚轮无效，改用 PgUp 键。"""
        if self.bg:
            target = hwnd or self.hwnd
            VK_PRIOR = 0x21
            for _ in range(max(1, steps // 2)):
                wc.key(target, VK_PRIOR, delay=0.2)
            time.sleep(0.6)
            return
        x, y = self._to_screen(hwnd or self.hwnd, ix, iy)
        ui_auto.move(x, y)
        time.sleep(0.15)
        for _ in range(steps):
            ui_auto.wheel(3, x, y)
            time.sleep(0.12)
        time.sleep(0.8)

    # ---------------- 按键
    def esc(self, hwnd=None):
        if self.bg:
            wc.key(hwnd or self.hwnd, 0x1B, delay=0.5)
        else:
            ui_auto.tap("esc")
            time.sleep(0.5)

    def focus(self, hwnd):
        """把窗口置前。后台模式不置前（避免抢用户焦点），但仍需保证可接收消息。"""
        if not self.bg:
            ui_auto.user32.SetForegroundWindow(hwnd)
            time.sleep(0.3)

    def hover(self, hwnd, ix, iy):
        """把鼠标悬停到某点（后台模式用 PostMessage 移动，不移动真实光标）。"""
        if not self.bg:
            x, y = self._to_screen(hwnd, ix, iy)
            ui_auto.move(x, y)
            time.sleep(0.6)
            return
        sx, sy = self._to_screen(hwnd, ix, iy)
        cx, cy = self._screen_to_client(hwnd, sx, sy)
        for i in range(4):
            wc.user32.PostMessageW(hwnd, wc.WM_MOUSEMOVE, 0, wc._lp(cx, cy + i))
            time.sleep(0.03)
        time.sleep(0.6)


# ================================================================ 面板操作
def _bands(arr, x0, x1, y0, y1, min_h=40, min_px=25):
    """在面板左栏里找「卡片带」，返回中心 y 列表。"""
    sub = arr[y0:y1, x0:x1]
    if sub.size == 0:
        return []
    nonwhite = (sub.min(axis=2) < 240)
    rows = nonwhite.sum(axis=1)
    out, start = [], None
    for i, v in enumerate(rows):
        if v >= min_px and start is None:
            start = i
        elif v < min_px and start is not None:
            if i - start >= min_h:
                out.append(y0 + (start + i) // 2)
            start = None
    if start is not None and len(rows) - start >= min_h:
        out.append(y0 + (start + len(rows)) // 2)
    return out


def _origin_button_text(w, hwnd, hover=True):
    """在查看器顶部工具条里找「查看原图/查看原视频」按钮，返回窗口图像坐标 (x, y)。

    按钮文字是工具条里最宽的一簇（如「查看原视频(4.2M)」约 120px）。
    查看器工具栏在鼠标移入后才浮现，因此先悬停再截图。
    """
    arr, _ = w.grab(hwnd)
    if arr is None:
        return None, None
    h, wd = arr.shape[:2]
    if hover:
        w.hover(hwnd, wd // 2, h // 2)
        arr, _ = w.grab(hwnd)
        if arr is None:
            return None, None
        h, wd = arr.shape[:2]
    y0, y1 = 6, min(72, h)
    sub = arr[y0:y1, :]
    dark = (sub.min(axis=2) < 150)
    col = dark.sum(axis=0)
    groups, start = [], None
    for i, v in enumerate(col):
        if v > 0 and start is None:
            start = i
        elif v == 0 and start is not None:
            if i - start >= 2:
                groups.append((start, i - 1))
            start = None
    if start is not None:
        groups.append((start, len(col) - 1))
    merged = []
    for g in groups:
        if merged and g[0] - merged[-1][1] <= 10:
            merged[-1] = (merged[-1][0], g[1])
        else:
            merged.append([g[0], g[1]])
    if not merged:
        return None, None
    widest = max(merged, key=lambda g: g[1] - g[0])
    if widest[1] - widest[0] < 60:
        return None, None
    cx = (widest[0] + widest[1]) // 2
    band = dark[:, widest[0]:widest[1] + 1]
    rows = [i for i, v in enumerate(band.sum(axis=1)) if v > 0]
    cy = y0 + (min(rows) + max(rows)) // 2 if rows else 24
    return cx, cy


def _click_origin(w, hwnd, stats, wait=3.0, retries=3):
    """点查看器里的「查看原图/查看原视频」，触发原文件下载。"""
    for i in range(retries):
        x, y = _origin_button_text(w, hwnd, hover=(i == 0))
        if x:
            w.click_img(hwnd, x, y, delay=0.4)
            stats["origin_clicks"] = stats.get("origin_clicks", 0) + 1
            time.sleep(wait)
            return True
        time.sleep(1.6)
    return False


def _viewer_next(w, hwnd, vrect):
    """点查看器右侧「下一张」箭头（悬停才显示）。"""
    r = wintypes.RECT()
    wc.user32.GetWindowRect(hwnd, ctypes.byref(r))
    width, height = r.right - r.left, r.bottom - r.top
    w.hover(hwnd, width - 45, height // 2)
    w.click_img(hwnd, width - 40, height // 2, delay=0.4)
    time.sleep(1.4)


def _open_media(w, panel_hwnd, ix, iy, stats, max_pages=3, max_misses=2):
    """点开一个媒体项，在查看器里点「查看原图/查看原视频」并翻页连续处理。"""
    w.click_img(panel_hwnd, ix, iy, delay=0.4)
    time.sleep(2.0)
    vh, vrect = _find_viewer()
    if not vh:
        w.esc(panel_hwnd)
        time.sleep(0.4)
        return
    try:
        if w.bg:
            # 查看器也移到屏外，避免弹到用户屏幕上
            vorigin = wc.move_offscreen(vh)
        else:
            w.focus(vh)
            vorigin = None
        if _click_origin(w, vh, stats):
            stats["downloaded_click"] = stats.get("downloaded_click", 0) + 1
        misses = 0
        for _ in range(max_pages):
            _viewer_next(w, vh, vrect)
            if _click_origin(w, vh, stats):
                stats["downloaded_click"] = stats.get("downloaded_click", 0) + 1
                misses = 0
            else:
                misses += 1
                if misses >= max_misses:
                    break
    finally:
        w.esc(vh)
        time.sleep(0.5)
        if w.bg and vorigin:
            try:
                wc.restore_pos(vh, vorigin)
            except Exception:
                pass


def _click_tab(w, panel_hwnd, which):
    """点面板标签「文件」或「图片与视频」。"""
    dx = TAB_MEDIA_DX if which == "media" else TAB_FILE_DX
    w.click_img(panel_hwnd, dx, PANEL_TAB_DY, delay=2.2)


def _sweep_panel(w, panel_hwnd, rect, max_clicks, cancel, stats):
    """在面板左栏逐条点开卡片并向上翻，直到没有新卡片或达到上限。"""
    pl, pt, pr, pb = rect
    x0, x1 = 20, int((pr - pl) * 0.45)
    y0, y1 = 150, pb - pt - 30
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    clicked = 0
    stale = 0
    last_sig = None

    def _sig(ys):
        return tuple(int(y // 20) for y in ys)

    while clicked < max_clicks and not (cancel and cancel()):
        arr, _ = w.grab(panel_hwnd)
        if arr is None:
            break
        ys = _bands(arr, x0, x1, y0, y1)
        sig = _sig(ys)
        if not ys or sig == last_sig:
            stale += 1
            if stale >= 3:
                break
        else:
            stale = 0
        last_sig = sig
        for y in ys:
            if clicked >= max_clicks or (cancel and cancel()):
                break
            _open_media(w, panel_hwnd, cx, y, stats)
            clicked += 1
            stats["clicked"] += 1
        w.scroll_up(panel_hwnd, cx, cy, steps=8)
    return clicked


# ================================================================ 文件列表
FILE_FIRST_ROW_DY = 220
FILE_ROW_H = 100
CTX_FIRST_ITEM_DY = 46


def _ctx_menu_top(w, panel_hwnd, ix, iy):
    """右键后在点击点附近找白色菜单浮层，返回图像坐标 (左边, 顶边)。"""
    arr, _ = w.grab(panel_hwnd)
    if arr is None:
        return None
    h, wd = arr.shape[:2]
    x0, y0 = max(0, ix - 40), max(0, iy - 60)
    x1, y1 = min(wd, ix + 420), min(h, iy + 520)
    sub = arr[y0:y1, x0:x1]
    white = (sub.min(axis=2) >= 250)
    rows = [i for i, v in enumerate(white.sum(axis=1)) if v > 80]
    if not rows:
        return None
    cols = [i for i, v in enumerate(white.sum(axis=0)) if v > 80]
    if not cols:
        return None
    return x0 + min(cols), y0 + min(rows)


def _sweep_files(w, panel_hwnd, rect, max_clicks, cancel, stats):
    """文件列表：逐行右键 → 点「下载」。文件明文落盘到 msg/file/<月>/<原名>。"""
    pl, pt, pr, pb = rect
    fx = int((pr - pl) * 0.35)
    y = FILE_FIRST_ROW_DY
    clicked = 0
    while clicked < max_clicks and not (cancel and cancel()):
        if y > (pb - pt) - 40:
            break
        w.right_click_img(panel_hwnd, fx, y, delay=0.9)
        top = _ctx_menu_top(w, panel_hwnd, fx, y)
        if top:
            mx, my = top
            w.click_img(panel_hwnd, mx + 60, my + CTX_FIRST_ITEM_DY, delay=2.0)
            clicked += 1
            stats["clicked"] += 1
        w.esc(panel_hwnd)
        time.sleep(0.4)
        y += FILE_ROW_H
    return clicked


# ================================================================ 单群下载
def _find_bubble_button(arr):
    """在微信窗口顶部右侧找「聊天记录」气泡图标，返回图像坐标 (x, y)。

    该图标是聊天头部右侧图标排里最靠左的一个（气泡+三点），
    在 y∈[55,115]、x∈[窗口宽*0.85, 窗口宽*0.93] 范围内取暗色像素质心。
    找不到时回退到 BG_BUBBLE_BTN。
    """
    if arr is None:
        return BG_BUBBLE_BTN
    h, w = arr.shape[:2]
    x0, x1 = int(w * 0.85), int(w * 0.93)
    y0, y1 = 55, min(115, h)
    sub = arr[y0:y1, x0:x1]
    dark = (sub.min(axis=2) < 140)
    ys, xs = np.nonzero(dark)
    if len(xs) < 20:
        return BG_BUBBLE_BTN
    return x0 + int(xs.mean()), y0 + int(ys.mean())


def _enter_group(name):
    """用搜索框定位并打开会话（前台操作，中文输入需要真实剪贴板）。"""
    ui_auto.click(SEARCH_BOX[0], SEARCH_BOX[1])
    time.sleep(0.35)
    ui_auto.hotkey("ctrl", "a")
    time.sleep(0.08)
    ui_auto.tap("backspace")
    time.sleep(0.15)
    ui_auto.paste(name)
    time.sleep(1.8)
    ui_auto.tap("enter")
    time.sleep(1.8)


def fetch_group(group_id, max_clicks=120, days=30, include_files=True, cancel=None,
                background=False):
    """对单个会话执行一轮「点开媒体触发下载」。返回统计。"""
    g = appdb.query_one("SELECT id, display_name FROM groups WHERE id=?", (group_id,))
    if not g:
        return {"group_id": group_id, "skipped": True, "reason": "会话不存在"}
    since = int(time.time()) - max(1, int(days)) * 86400
    before_rows = _pending_rows(group_id, since)
    before = _status_counts(before_rows)
    if before["pending"] <= 0:
        return {"group_id": group_id, "name": g["display_name"], "skipped": True,
                "reason": "没有未下载媒体", **before}

    media_resolve.invalidate()
    snap_before = _snap_media()
    if not desktop_interactive():
        return {"group_id": group_id, "name": g["display_name"], "skipped": True,
                "reason": "桌面已锁屏或不可交互", **before}

    w = Worker(background=background)
    if not w.begin():
        return {"group_id": group_id, "name": g["display_name"], "skipped": True,
                "reason": "微信窗口不可用", **before}

    stats = {"clicked": 0}
    try:
        # 切换会话：必须短暂前台（中文输入）
        if background:
            if w.origin:
                wc.restore_pos(w.hwnd, w.origin)
            ui_auto.activate()
            time.sleep(0.5)
        _enter_group(g["display_name"])
        if background:
            w.origin = wc.move_offscreen(w.hwnd)

        # 打开聊天记录面板
        if background:
            arr0, _ = w.grab(w.hwnd)
            bx, by = _find_bubble_button(arr0)
            w.click_img(w.hwnd, bx, by, delay=2.5)
        else:
            ui_auto.click(BUBBLE_BTN[0], BUBBLE_BTN[1])
            time.sleep(2.0)
        ph, prect = _find_panel()
        if not ph:
            return {"group_id": group_id, "name": g["display_name"], "skipped": True,
                    "reason": "聊天记录面板未打开", **before}

        # 图片与视频
        _click_tab(w, ph, "media")
        _sweep_panel(w, ph, prect, max_clicks, cancel, stats)

        # 文件
        if include_files:
            left = max(0, max_clicks - stats["clicked"])
            if left:
                _click_tab(w, ph, "file")
                _sweep_files(w, ph, prect, left, cancel, stats)

        # 关闭面板
        if _find_panel()[0]:
            w.esc(ph)
            time.sleep(0.5)
    except Exception as e:
        stats["error"] = str(e)[:200]
    finally:
        w.end()

    snap_after = _snap_media()
    new_files = {k: v for k, v in snap_after.items() if k not in snap_before}
    media_resolve.invalidate()
    after = _status_counts(_pending_rows(group_id, since))
    result = {"group_id": group_id, "name": g["display_name"],
              "clicked": stats["clicked"], "new_files": len(new_files),
              "pending_before": before["pending"], "pending_after": after["pending"],
              "downloaded": max(0, before["pending"] - after["pending"]),
              "background": background}
    if stats.get("error"):
        result["error"] = stats["error"]
    _remember(group_id, before["pending"], after["pending"], result)
    return result


def _remember(group_id, before, after, result):
    try:
        appdb.execute(
            "INSERT INTO media_fetch_state(group_id, pending_before, pending_after, clicked, new_files, updated_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(group_id) DO UPDATE SET "
            "pending_before=excluded.pending_before, pending_after=excluded.pending_after, "
            "clicked=excluded.clicked, new_files=excluded.new_files, updated_at=excluded.updated_at",
            (group_id, before, after, int(result.get("clicked") or 0),
             int(result.get("new_files") or 0), appdb.now()))
    except Exception:
        pass


# ================================================================ 批量入口
def fetch_all(group_ids=None, days=30, max_per_group=120, include_files=True,
              progress=None, cancel=None, background=None):
    """对所有（或指定）仍有未下载媒体的会话执行下载。"""
    if background is None:
        background = appdb.get_setting("media_background_mode", "1") == "1"
    if not desktop_interactive():
        return {"skipped": True, "reason": "桌面已锁屏或不可交互，已跳过媒体下载",
                "groups": 0, "clicked": 0, "new_files": 0}
    media_resolve.invalidate()
    since = int(time.time()) - max(1, int(days)) * 86400
    groups = appdb.query("SELECT id, display_name FROM groups ORDER BY id")
    if group_ids:
        wanted = {int(x) for x in group_ids}
        groups = [g for g in groups if g["id"] in wanted]

    todo = []
    for g in groups:
        rows = _pending_rows(g["id"], since)
        if not rows:
            continue
        c = _status_counts(rows)
        if c["pending"] > 0:
            todo.append((g, c["pending"]))
    todo.sort(key=lambda x: -x[1])
    total = len(todo)
    stats = {"groups": total, "done": 0, "clicked": 0, "new_files": 0,
             "downloaded": 0, "failed": 0, "errors": [], "background": background}
    if not total:
        if progress:
            progress({"phase": "media", "done": 0, "total": 0,
                      "message": "所有媒体均已下载"})
        return stats

    for i, (g, n) in enumerate(todo, 1):
        if cancel and cancel():
            break
        if progress:
            progress({"phase": "media", "group": g["display_name"], "index": i, "total": total,
                      "done": i - 1, "pending": n,
                      **{k: v for k, v in stats.items() if k != "errors"}})
        try:
            r = fetch_group(g["id"], max_clicks=max_per_group, days=days,
                            include_files=include_files, cancel=cancel, background=background)
        except Exception as e:
            stats["failed"] += 1
            if len(stats["errors"]) < 20:
                stats["errors"].append({"group": g["display_name"], "error": str(e)[:160]})
            continue
        stats["clicked"] += int(r.get("clicked") or 0)
        stats["new_files"] += int(r.get("new_files") or 0)
        stats["downloaded"] += int(r.get("downloaded") or 0)
        stats["done"] = i

    if progress:
        progress({"phase": "media", "done": total, "total": total,
                  **{k: v for k, v in stats.items() if k != "errors"}})
    return stats
