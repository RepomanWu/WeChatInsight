# -*- coding: utf-8 -*-
"""微信 4.x 图片 (.dat) 解密与可预览导出。

说明：
- 备份仍保存原始 .dat（用于哈希校验与删除安全），本模块只做“解密预览/导出”。
- V2 图片使用 AES-128-ECB + 单字节 XOR，AES 密钥来自微信进程内存（查看大图后驻留数分钟）。
  获取一次后缓存在 data/image_keys.json，之后可离线解密。
- V1 图片头部自带 16 字节 XOR 密钥，无需内存扫描。
"""
import ctypes
import glob
import json
import os
import re
import struct
import subprocess
import time
from ctypes import wintypes

from Crypto.Cipher import AES

from core import paths

V1_MAGIC = b"\x07\x08\x05\x56\x02\x05"
V2_MAGIC = b"\x07\x08\x56\x32\x08\x07"
V1_HEADER_SZ = 22  # 6B sig + 16B key
AES16_RE = re.compile(rb"[0-9a-zA-Z]{16,32}")
MIME = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}

HINT = ("无法获取图片密钥：请先保持微信登录，并在微信聊天中打开任意一张图片"
        "（点击看大图），然后点“获取图片密钥”重试。")


# ---------------------------------------------------------------- 基础工具
def _head(path, n):
    with open(path, "rb") as f:
        return f.read(n)


def _ext(data):
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] in (b"GIF",):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:4] == b"wxgf":
        return "wxgf"
    return "bin"


def _img_like(b):
    return _ext(b) in ("jpg", "png", "gif", "webp", "wxgf")


def _kb(key):
    kb = key if isinstance(key, (bytes, bytearray)) else str(key).encode("utf-8", "ignore")
    return bytes(kb[:16]).ljust(16, b"\x00")


def aligned_aes_block_size(aes_size):
    return aes_size + (16 - aes_size % 16) if aes_size % 16 else aes_size + 16


# ---------------------------------------------------------------- 密钥缓存
def _store_path():
    return os.path.join(paths.DATA_DIR, "image_keys.json")


def _load_store():
    try:
        with open(_store_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_store(d):
    paths.ensure_dir(os.path.dirname(_store_path()))
    with open(_store_path(), "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


def cached_keys():
    acct = paths.CFG.get("account")
    d = _load_store().get(acct) or {}
    return d.get("aes"), d.get("xor")


def _remember(aes, xor):
    acct = paths.CFG.get("account")
    s = _load_store()
    s[acct] = {"aes": aes, "xor": xor, "updated": int(time.time())}
    _save_store(s)


def status():
    acct = paths.CFG.get("account")
    d = _load_store().get(acct) or {}
    return {"has_key": bool(d.get("aes")), "account": acct,
            "updated": d.get("updated"), "xor": d.get("xor")}


# ---------------------------------------------------------------- 格式解析
def _parse(data):
    if data[:6] == V2_MAGIC:
        off, ver, fixed = 6, 2, None
    elif data[:6] == V1_MAGIC:
        off, ver, fixed = 6, 1, None
    else:
        return None
    if len(data) < 15:
        return None
    aes_size, xor_size = struct.unpack_from("<LL", data, off)
    return {"version": ver, "aes_size": aes_size, "xor_size": xor_size}


def _probe_from_data(data):
    if data[:6] == V2_MAGIC and len(data) >= 31:
        return data[15:31]
    if data[:6] == V1_MAGIC and len(data) >= V1_HEADER_SZ + 16:
        return data[V1_HEADER_SZ:V1_HEADER_SZ + 16]
    return b""


def _find_probe(prefer=None):
    """找一张全尺寸 V2 图片的密文首块作为 AES 密钥反测试样（跳过缩略图 _t/_h）。"""
    if prefer and prefer.lower().endswith(".dat") and os.path.isfile(prefer):
        pr = _probe_from_data(_head(prefer, 40))
        if pr:
            return pr
    base = os.path.join(paths.account_root(), "msg", "attach")
    fallback = b""
    for p in glob.iglob(os.path.join(base, "*", "*", "Img", "*.dat")):
        name = os.path.basename(p).lower()
        if name.endswith("_t.dat") or name.endswith("_h.dat"):
            continue
        head = _head(p, 40)
        if head[:6] == V2_MAGIC and len(head) >= 31:
            return head[15:31]
        if not fallback:
            fallback = _probe_from_data(head)
    return fallback


def _valid(aes, probe):
    if not aes or not probe:
        return False
    try:
        return _img_like(AES.new(_kb(aes), AES.MODE_ECB).decrypt(probe))
    except Exception:
        return False


def derive_xor_key(dat_path):
    if not dat_path or not dat_path.lower().endswith(".dat"):
        return None
    stem = dat_path[:-4]
    for cand in (stem + "_t.dat", stem + "_h.dat", dat_path):
        if os.path.isfile(cand):
            try:
                with open(cand, "rb") as f:
                    f.seek(0, 2)
                    n = f.tell()
                    back = min(n, 34)
                    f.seek(-back, 2)
                    tail = f.read()
                for off in range(len(tail) - 1):
                    key = tail[-2 - off] ^ 0xFF
                    if tail[-1 - off] ^ key == 0xD9:
                        return key
            except OSError:
                pass
    return None


# ---------------------------------------------------------------- 内存扫描
class _MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wintypes.DWORD), ("PartitionId", wintypes.WORD),
                ("RegionSize", ctypes.c_size_t), ("State", wintypes.DWORD),
                ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD)]


def _k32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.VirtualQueryEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(_MBI), ctypes.c_size_t]
    k.VirtualQueryEx.restype = ctypes.c_size_t
    k.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    k.ReadProcessMemory.restype = wintypes.BOOL
    return k


def _wechat_pids():
    """返回微信主程序 PID（图片 AES 密钥仅驻留主进程内存）。
    优先 Weixin.exe（微信 4.x），回退 WeChat.exe（3.x）；不扫描 AppEx/OCR 等子进程，避免拖慢。"""
    def _pids_for(image):
        try:
            r = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq %s" % image, "/FO", "CSV", "/NH"],
                capture_output=True, text=True, errors="replace", timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            return []
        if image.lower() not in (r.stdout or "").lower():
            return []
        rows = []
        for line in (r.stdout or "").splitlines():
            parts = line.strip().strip('"').split('","')
            if len(parts) >= 2 and parts[1].isdigit():
                mem = 0
                if len(parts) >= 5:
                    digits = re.sub(r"[^0-9]", "", parts[4])
                    mem = int(digits) if digits else 0
                rows.append((mem, int(parts[1])))
        rows.sort(reverse=True)  # 占用内存大的主进程优先，命中更快
        return [pid for _, pid in rows]
    return _pids_for("Weixin.exe") or _pids_for("WeChat.exe")


def _candidate_keys(group):
    """从一个 16-32 字符的数字字母串中滑出所有 16 字符子串（密钥可能夹在长串中间）。"""
    if len(group) == 16:
        yield group
        return
    for s in range(len(group) - 15):
        yield group[s:s + 16]


_EXACT16_RE = re.compile(rb"(?<![0-9A-Za-z])[0-9A-Za-z]{16}(?![0-9A-Za-z])")


def _scan_pass(probe, timeout, exact_only, progress=None, cancel=None, restrict_private=True):
    """遍历微信主进程可读内存做一轮扫描。

    exact_only=True 只测独立的 16 字符数字字母串（绝大多数情况下密钥是独立串，命中极快）；
    exact_only=False 对更长的串做全部 16 字符滑窗（兜底）。
    restrict_private=True 只扫私有可写内存（堆），体积小、命中快；密钥通常就在堆里。
    """
    if not probe:
        return None
    k32 = _k32()
    deadline = time.monotonic() + max(3, timeout)
    scanned = 0
    for pid in _wechat_pids():
        if time.monotonic() >= deadline or (cancel and cancel()):
            break
        h = k32.OpenProcess(0x0010 | 0x0400, False, pid)
        if not h:
            continue
        try:
            addr = 0
            while time.monotonic() < deadline:
                if cancel and cancel():
                    return None
                mbi = _MBI()
                if k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)) == 0:
                    break
                size = mbi.RegionSize
                ok = (mbi.State == 0x1000 and (mbi.Protect & 0xFF) & 0xE6
                      and not (mbi.Protect & 0x100) and 0 < size < 0x2000000)
                if restrict_private:
                    ok = ok and (mbi.Type == 0x20000) and (mbi.Protect & 0xCC)
                if ok:
                    buf = ctypes.create_string_buffer(size)
                    br = ctypes.c_size_t(0)
                    if k32.ReadProcessMemory(h, ctypes.c_void_p(mbi.BaseAddress or 0), buf, size,
                                             ctypes.byref(br)) and br.value:
                        data = buf.raw[:br.value]
                        scanned += len(data)
                        if exact_only:
                            for m in _EXACT16_RE.finditer(data):
                                if _valid(m.group(), probe):
                                    return m.group().decode("ascii")
                        else:
                            for m in AES16_RE.finditer(data):
                                for k in _candidate_keys(m.group()):
                                    if _valid(k, probe):
                                        return k.decode("ascii")
                        if progress:
                            progress({"phase": "exact" if exact_only else "full",
                                      "scanned_mb": round(scanned / 1048576)})
                addr = (mbi.BaseAddress or 0) + size
        finally:
            k32.CloseHandle(h)
    return None


def scan_key(probe, timeout=60, progress=None):
    """单轮扫描（先精确、后全量兜底），供简单调用。"""
    key = _scan_pass(probe, timeout, True, progress)
    if key:
        return key
    return _scan_pass(probe, timeout, False, progress)


# ---------------------------------------------------------------- 密钥解析
def ensure_key(dat_path=None, refresh=False, timeout=180, progress=None, cancel=None):
    probe = _find_probe(dat_path)
    if not probe:
        raise RuntimeError("未找到微信图片密文样本（可能该账户尚无图片）")
    aes, xor = cached_keys()
    if not refresh and _valid(aes, probe):
        if xor is None:
            xor = derive_xor_key(dat_path)
        return aes, xor
    deadline = time.monotonic() + max(15, timeout)
    key = None
    did_fallback = False
    while time.monotonic() < deadline and not (cancel and cancel()):
        remaining = deadline - time.monotonic()
        key = _scan_pass(probe, min(remaining, 50), True, progress, cancel, restrict_private=True)
        if key:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 5:
            break
        key = _scan_pass(probe, min(remaining, 120), False, progress, cancel, restrict_private=True)
        if key:
            break
        # 兜底：不限内存类型再做一次精确匹配（较慢），仅在时间充裕时跑一次
        remaining = deadline - time.monotonic()
        if not did_fallback and remaining > 45:
            did_fallback = True
            key = _scan_pass(probe, remaining, True, progress, cancel, restrict_private=False)
            if key:
                break
        time.sleep(0.5)
    if not key:
        return None, None
    if xor is None:
        xor = derive_xor_key(dat_path)
    _remember(key, xor)
    return key, xor


# ---------------------------------------------------------------- 解密
def decrypt_bytes(data, aes=None, xor=None):
    info = _parse(data)
    if not info:
        return data, _ext(data)  # 已是明文
    if info["version"] == 1:
        # V1：头部 6B 签名 + 16B 密钥，正文单字节 XOR
        key = data[6:22]
        xk = (xor if xor is not None else derive_xor_key("")) or 0
        body = data[V1_HEADER_SZ:]
        out = bytes(b ^ (xk & 0xFF) for b in body)
        return out, _ext(out)
    if not aes:
        raise RuntimeError(HINT)
    blk = aligned_aes_block_size(info["aes_size"])
    aes_data = data[15:15 + blk]
    raw_end = len(data) - info["xor_size"] if info["xor_size"] else len(data)
    raw = data[15 + blk:raw_end]
    xseg = data[raw_end:] if info["xor_size"] else b""
    pt = AES.new(_kb(aes), AES.MODE_ECB).decrypt(aes_data)
    if pt:
        p = pt[-1]
        if 1 <= p <= 16 and pt[-p:] == bytes([p]) * p:
            pt = pt[:-p]
    out = pt + raw + bytes(b ^ ((xor or 0) & 0xFF) for b in xseg)
    return out, _ext(out)


def _ffmpeg_exe():
    """返回可用的 ffmpeg 路径：优先 imageio-ffmpeg 自带二进制，其次 PATH。"""
    try:
        import imageio_ffmpeg
        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and os.path.isfile(p):
            return p
    except Exception:
        pass
    import shutil
    return shutil.which("ffmpeg")


def wxgf_to_image(data):
    """把 WXGF（微信私有 HEVC 裸流）转成可预览的 jpg/png/gif。

    返回 (bytes, ext)；ffmpeg 不可用或转码失败返回 (None, None)。
    WXGF 结构：前 4 字节 'wxgf' + 若干字节头部，其后为 HEVC 裸流（含 VPS/SPS/PPS NAL）。
    实测从 offset 12 开始按 hevc 裸流解码可稳定出首帧。
    """
    if not data or data[:4] != b"wxgf":
        return None, None
    ffmpeg = _ffmpeg_exe()
    if not ffmpeg:
        return None, None
    import subprocess
    import tempfile
    tmp = tempfile.mkdtemp(prefix="wxgf_")
    try:
        # 定位第一个 NAL 起始码，优先从这里切（比固定 12 更稳）
        start = data.find(b"\x00\x00\x00\x01")
        if start < 0:
            start = 12
        raw = data[start:]
        src = os.path.join(tmp, "in.h265")
        with open(src, "wb") as f:
            f.write(raw)
        # 先尝试输出 gif（多帧动图），失败再出首帧 jpg
        for ext, args in (("gif", ["-f", "gif"]), ("jpg", ["-frames:v", "1", "-f", "image2"])):
            dst = os.path.join(tmp, "out." + ext)
            try:
                subprocess.run([ffmpeg, "-y", "-f", "hevc", "-i", src] + args + [dst],
                               capture_output=True, timeout=40,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception:
                continue
            if os.path.isfile(dst) and os.path.getsize(dst) > 0:
                with open(dst, "rb") as f:
                    return f.read(), ext
        return None, None
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def decrypt_file_preview(dat_path):
    """解密 .dat 并保证返回可预览格式：wxgf 自动经 ffmpeg 转 jpg/gif。

    返回 (bytes, ext)；无法预览时 ext 为 'wxgf'/'bin'（调用方据此提示）。
    """
    data, ext = decrypt_file(dat_path)
    if ext in ("jpg", "png", "gif", "webp"):
        return data, ext
    if ext == "wxgf":
        out, oext = wxgf_to_image(data)
        if out:
            return out, oext
    return data, ext


def sniff_decrypted_ext(dat_path):
    """轻量嗅探：只读文件头部少量字节并解密首块，返回可预览的扩展名。

    返回 "jpg/png/gif/webp"（可预览），或 "wxgf"/"bin"（WXAM/WXGF 动图/表情等特殊格式，
    浏览器无法直接预览），无法判断（如缺少密钥）时返回 None。用于备份时智能跳过无预览价值的图片。
    """
    try:
        head = _head(dat_path, 48)
    except OSError:
        return None
    info = _parse(head)
    if not info:
        ext = _ext(head)
        return None if ext == "bin" else ext
    try:
        if info["version"] == 1:
            need = V1_HEADER_SZ + 24
            if len(head) < need:
                head = _head(dat_path, need)
            xk = (derive_xor_key(dat_path) or 0) & 0xFF
            return _ext(bytes(b ^ xk for b in head[V1_HEADER_SZ:]))
        aes, _xor = cached_keys()
        if not aes:
            return None
        if not _valid(aes, _probe_from_data(head)):
            return None
        blk = aligned_aes_block_size(info["aes_size"])
        need = 15 + blk + 4
        if len(head) < need:
            head = _head(dat_path, need)
        pt = AES.new(_kb(aes), AES.MODE_ECB).decrypt(head[15:15 + blk])
        if pt:
            p = pt[-1]
            if 1 <= p <= 16 and pt[-p:] == bytes([p]) * p:
                pt = pt[:-p]
        return _ext(pt)
    except Exception:
        return None


def decrypt_file(dat_path):
    with open(dat_path, "rb") as f:
        data = f.read()
    if not data:
        raise ValueError("空文件")
    info = _parse(data)
    if not info:
        return data, _ext(data)
    if info["version"] == 1:
        return decrypt_bytes(data, None, derive_xor_key(dat_path))
    aes, xor = cached_keys()
    probe = _probe_from_data(data)
    if not _valid(aes, probe):
        aes, xor = ensure_key(dat_path, refresh=True, timeout=90)
    if not aes:
        raise RuntimeError(HINT)
    if xor is None:
        xor = derive_xor_key(dat_path)
    return decrypt_bytes(data, aes, xor)


# ---------------------------------------------------------------- 批量导出
def _safe(name):
    return re.sub(r'[\\/:*?"<>|]+', "_", str(name)).strip() or "group"


def _cleanup_empty_files(root):
    """删除导出目录下遗留的 0 字节空文件，并清理因此产生的空目录（保留 root 本身）。"""
    if not root or not os.path.isdir(root):
        return 0
    removed = 0
    for dirpath, _, files in os.walk(root):
        for fn in files:
            fp = os.path.join(dirpath, fn)
            try:
                if os.path.getsize(fp) == 0:
                    os.remove(fp)
                    removed += 1
            except OSError:
                pass
    root_real = os.path.realpath(root)
    for dirpath, _, _ in os.walk(root, topdown=False):
        if os.path.realpath(dirpath) == root_real:
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
        except OSError:
            pass
    return removed


def export_group_images(group_id, start_ts, end_ts, target_dir, progress=None, cancel=None):
    from core import appdb
    from core.progress import StepTracker
    from wechat import bridge, media_index

    tr = StepTracker(progress, [
        ("scan", "扫描待导出图片"),
        ("clean", "清理旧空文件"),
        ("key", "准备解密密钥"),
        ("export", "导出图片"),
    ])
    tr.begin("scan")
    items = [i for i in media_index.inventory(group_id, start_ts, end_ts, ("image",), include_thumbnails=False)
             if i.get("abs_path")]
    stats = {"total": len(items), "ok": 0, "failed": 0, "skipped": 0, "unsupported": 0}
    tr.done(f"发现 {len(items)} 张", total=len(items), stats=stats)
    tr.begin("clean")
    try:
        stats["empty_removed"] = _cleanup_empty_files(target_dir)
    except Exception:
        stats["empty_removed"] = 0
    tr.done(f"清理 {stats['empty_removed']} 个空文件", stats=stats)
    if not items:
        tr.finish(stats=stats)
        return stats
    row = appdb.query_one("SELECT * FROM groups WHERE id=?", (group_id,))
    sub = bridge.backup_folder(row) if row else _safe(str(group_id))
    root = os.path.join(target_dir, sub)

    tr.begin("key")
    first_dat = next((i["abs_path"] for i in items if str(i["abs_path"]).lower().endswith(".dat")), None)
    aes, xor = cached_keys()
    if not _valid(aes, _find_probe(first_dat)):
        aes, xor = ensure_key(first_dat, refresh=True, timeout=90)
    if not aes:
        raise RuntimeError(HINT)
    tr.done("密钥已就绪")

    tr.begin("export", done=0, total=len(items), stats=stats)
    for idx, it in enumerate(items, 1):
        if cancel and cancel():
            raise RuntimeError("已取消")
        p = it["abs_path"]
        try:
            if not os.path.isfile(p):
                stats["failed"] += 1
                continue
            dst_dir = os.path.join(root, it.get("month") or "", "images")
            os.makedirs(dst_dir, exist_ok=True)
            if str(p).lower().endswith(".dat"):
                _pxor = derive_xor_key(p)
                if _pxor is None:
                    _pxor = xor
                out, ext = decrypt_bytes(open(p, "rb").read(), aes, _pxor)
                if not out:
                    # 解密结果为空：不写空文件，直接跳过
                    stats["skipped"] += 1
                    continue
                if ext not in ("jpg", "png", "gif", "webp"):
                    stats["unsupported"] += 1
                    continue
                dst = os.path.join(dst_dir, os.path.splitext(it["name"])[0] + "." + ext)
                if os.path.isfile(dst) and os.path.getsize(dst) == len(out):
                    stats["skipped"] += 1
                    continue
                with open(dst, "wb") as f:
                    f.write(out)
                stats["ok"] += 1
            else:
                if os.path.getsize(p) == 0:
                    # 空源文件：不生成空文件，直接跳过
                    stats["skipped"] += 1
                    continue
                ext = os.path.splitext(it["name"])[1].lstrip(".").lower() or "bin"
                dst = os.path.join(dst_dir, os.path.splitext(it["name"])[0] + "." + ext)
                if os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(p):
                    stats["skipped"] += 1
                    continue
                with open(p, "rb") as fi, open(dst, "wb") as fo:
                    fo.write(fi.read())
                stats["ok"] += 1
        except Exception:
            stats["failed"] += 1
        tr.update(done=idx, total=len(items), stats=stats)
    # 清理本次因跳过/失败产生的空目录
    try:
        _cleanup_empty_files(target_dir)
    except Exception:
        pass
    tr.done(f"导出 {stats['ok']} 张 · 跳过 {stats['skipped']} · 失败 {stats['failed']}",
            done=len(items), total=len(items), stats=stats)
    stats["target"] = root
    tr.finish(stats=stats)
    return stats
