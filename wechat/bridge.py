import glob
import hashlib
import importlib.util
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata

from core import appdb, paths

_modules = None
_decrypt_all = None


def load_modules():
    global _modules
    if _modules is not None:
        return _modules
    os.environ["WECHAT_DATA_ROOT"] = paths.CFG["wechat_data_root"]
    tool = paths.CFG["wechat_tool_dir"]
    if tool not in sys.path:
        sys.path.insert(0, tool)
    import db  # noqa: E402
    import message  # noqa: E402
    import appmsg  # noqa: E402
    import contacts  # noqa: E402
    _modules = {"db": db, "message": message, "appmsg": appmsg, "contacts": contacts}
    return _modules


def md5hex(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def table_name(wxid):
    return "Msg_" + md5hex(wxid)


# 非「真实会话」的系统/特殊账号，发现列表中应排除
SPECIAL_USERNAMES = {
    "service_officialaccounts", "@placeholder_foldgroup", "opencustomerservicemsg",
    "filehelper", "fmessage", "medianote", "floatbottle", "newsapp",
    "notifymessage", "weixin", "qqmail", "tmessage", "qmessage", "qqsync",
    "brandsessionholder", "brandservicesessionholder",
}


def classify_wxid(wxid):
    """会话类型：group / private / official / service / other。"""
    wxid = wxid or ""
    if wxid.endswith("@chatroom"):
        return "group"
    if wxid.startswith("gh_"):
        return "official"
    if "kefu" in wxid or "@openim" in wxid:
        return "service"
    if not wxid or "@" in wxid or wxid in SPECIAL_USERNAMES:
        return "other"
    return "private"


# 会话类型的中文名与备份根目录下的子目录名（备份文件按类型分开存放）
CHAT_TYPE_LABEL = {"group": "群聊", "private": "私聊", "official": "公众号",
                   "service": "客服", "other": "其他"}
CHAT_TYPE_DIR = {"group": "群聊", "private": "私聊", "official": "公众号",
                 "service": "客服", "other": "其他"}
# 下拉/列表里的显示顺序：群聊在前，其次私聊、客服、公众号
CHAT_TYPE_ORDER = {"group": 0, "private": 1, "service": 2, "official": 3}


def chat_type_label(chat_type):
    return CHAT_TYPE_LABEL.get(chat_type or "", chat_type or "其他")


def chat_type_dir(chat_type):
    return CHAT_TYPE_DIR.get(chat_type or "", "其他")


def name_sort_key(name):
    """会话名称的 A-Z 排序键。

    中文按拼音首字母归到对应字母组（没有拼音数据时退化为 Unicode 码点，
    仍能保证中文名稳定地排在英文名之后），这样英文/数字开头的名称不会被
    “最近添加”的顺序打散。符号、emoji 开头的名称排在最后。
    """
    s = unicodedata.normalize("NFKC", str(name or "")).strip()
    i = 0
    while i < len(s) and not s[i].isalnum():
        i += 1
    head = s[i:i + 1]
    if not head:
        return (2, "", s)
    if head.isdigit():
        return (0, "0", s.lower())
    if "a" <= head.lower() <= "z":
        return (0, head.lower(), s.lower())
    return (1, "", s.lower())


def sort_groups(rows, by="name"):
    """按名称 A-Z（默认）或类型优先给会话行排序；原地排序并返回。"""
    if by == "type":
        rows.sort(key=lambda r: (CHAT_TYPE_ORDER.get(r.get("chat_type"), 9), name_sort_key(r.get("display_name"))))
    else:
        rows.sort(key=lambda r: name_sort_key(r.get("display_name")))
    return rows


_dup_slug_cache = None


def _dup_slugs():
    """所有重名的 slug 集合（一条 SQL 算完，模块级缓存；groups 表变更不频繁）。"""
    global _dup_slug_cache
    if _dup_slug_cache is None:
        _dup_slug_cache = {r["slug"] for r in appdb.query(
            "SELECT slug FROM groups GROUP BY slug HAVING COUNT(*) > 1")}
    return _dup_slug_cache


def invalidate_slug_cache():
    global _dup_slug_cache
    _dup_slug_cache = None


def backup_folder(group):
    """某个会话在备份根目录下的子目录：<类型>/<名称>。

    同名会话（例如两个人都叫「张伟」）slug 相同会写进同一个文件夹，互相覆盖，
    所以重名时给 folder 加上 wxid 后缀区分。
    """
    slug = group.get("slug") or ""
    suffix = ""
    if slug in _dup_slugs():
        short = re.sub(r"[^0-9A-Za-z_-]+", "", group.get("username") or "")[-12:]
        suffix = "-" + (short or str(group.get("id")))
    return os.path.join(chat_type_dir(group.get("chat_type")), (slug + suffix) or "group")


def list_chatrooms():
    mods = load_modules()
    db = mods["db"]
    mapping = db.get_name2id()
    tables = existing_message_tables()
    out = []
    for table, wxid in mapping.items():
        if "@chatroom" not in wxid:
            continue
        # 仅纳入本机确有本地消息表的会话；已彻底删除的会话其解密消息表已清除，不再列出
        if table not in tables:
            continue
        try:
            name = mods["contacts"].resolve_contact_name(wxid)
        except Exception:
            name = wxid
        out.append({"username": wxid, "display_name": name, "table_name": table,
                    "md5": md5hex(wxid), "chat_type": "group"})
    out.sort(key=lambda x: x["display_name"])
    return out


def existing_message_tables():
    """所有消息分片里真实存在的 Msg_<md5> 表名集合（用于判断会话是否有本地消息）。"""
    mods = load_modules()
    db = mods["db"]
    out = set()
    for dbp in db.get_message_dbs():
        try:
            con = sqlite3.connect(dbp)
            for (n,) in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"):
                out.add(n)
            con.close()
        except Exception:
            pass
    return out


def list_contact_sessions(types=("private", "official", "service")):
    """从 SessionTable 发现非群会话（私聊 / 客服 / 公众号），仅纳入确有消息表的会话。"""
    mods = load_modules()
    db = mods["db"]
    try:
        data_dir = db.find_data_dir()
    except Exception:
        return []
    session_db = os.path.join(data_dir, "session", "session.db")
    if not os.path.isfile(session_db):
        return []
    tables = existing_message_tables()
    try:
        my_id = db.get_my_wxid()
    except Exception:
        my_id = ""
    con = sqlite3.connect(session_db)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT username, last_timestamp FROM SessionTable "
            "WHERE username IS NOT NULL AND username<>'' AND last_timestamp>0 "
            "ORDER BY last_timestamp DESC"
        ).fetchall()
    except Exception:
        rows = []
    finally:
        con.close()
    out = []
    for r in rows:
        wxid = r["username"]
        ctype = classify_wxid(wxid)
        if ctype not in types or wxid == my_id:
            continue
        tn = table_name(wxid)
        if tn not in tables:
            continue
        try:
            name = mods["contacts"].resolve_contact_name(wxid)
        except Exception:
            name = wxid
        if not name or name == wxid:
            if ctype == "official":
                name = "公众号 " + wxid.split("@")[0]
            elif ctype == "service":
                name = "客服 " + wxid.split("@")[0]
        out.append({"username": wxid, "display_name": name, "table_name": tn,
                    "md5": md5hex(wxid), "chat_type": ctype,
                    "last_timestamp": int(r["last_timestamp"] or 0)})
    return out


def resolve_name(wxid):
    mods = load_modules()
    try:
        return mods["contacts"].resolve_nickname(wxid)
    except Exception:
        return wxid


def my_wxid():
    mods = load_modules()
    return mods["db"].get_my_wxid()


def _load_decrypt_all():
    """复用 wechat-decrypt 的 decrypt_all.py 解密实现（避免另写一份加解密逻辑）。"""
    global _decrypt_all
    if _decrypt_all is not None:
        return _decrypt_all
    script = os.path.join(paths.CFG["wechat_tool_dir"], "scripts", "windows", "decrypt_all.py")
    spec = importlib.util.spec_from_file_location("wechat_decrypt_all", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _decrypt_all = mod
    return mod


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _decrypt_with_snapshot(raw, src, dst):
    """微信持续写 WAL 时直接读源库会反复失败，这里先复制稳定副本再解密。

    read_snapshot 要求读取前后文件元数据不变，微信活跃写入时几乎必然变化，
    3 次重试后抛 ValueError，导致解密镜像长期停留在旧版本（表现为"扫描 0 条"）。
    复制到临时目录后源库不再变动，解密成功率显著提高。
    """
    decrypt_all = _load_decrypt_all()
    tmpdir = tempfile.mkdtemp(prefix="wi_decrypt_")
    try:
        tmp = os.path.join(tmpdir, os.path.basename(src))
        shutil.copy2(src, tmp)
        wal = src + "-wal"
        if os.path.exists(wal):
            try:
                shutil.copy2(wal, tmp + "-wal")
            except OSError:
                pass
        return decrypt_all.decrypt_db(raw, tmp, dst)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def refresh_decrypted_shards(progress=None, cancel_check=None):
    """源微信库比解密镜像新时重新解密对应消息分片。

    应用读取的是 wechat-decrypt 的明文镜像，微信持续写入的是加密源库；
    若不同步前刷新，点击“同步新消息”永远读不到最新聊天记录。
    """
    key_path = os.path.join(paths.CFG["wechat_tool_dir"], "key_windows.txt")
    src_msg = os.path.join(paths.account_root(), "db_storage", "message")
    dst_msg = os.path.join(paths.decrypted_db_root(), "message")
    if not (os.path.isfile(key_path) and os.path.isdir(src_msg)):
        return {"refreshed": [], "failed": []}
    with open(key_path, "r", encoding="ascii") as f:
        raw = bytes.fromhex(f.read().strip())
    stale = []
    for src in sorted(glob.glob(os.path.join(src_msg, "message_*.db"))):
        name = os.path.basename(src)
        if not re.fullmatch(r"message_\d+\.db", name):
            continue
        dst = os.path.join(dst_msg, name)
        # WAL 里的新消息也要算作“源库已更新”
        if max(_mtime(src), _mtime(src + "-wal")) <= _mtime(dst) + 0.5:
            continue
        stale.append((name, src, dst))
    refreshed, failed = [], []
    decrypt_all = _load_decrypt_all() if stale else None
    for i, (name, src, dst) in enumerate(stale):
        if cancel_check and cancel_check():
            break
        if progress:
            progress({"phase": "decrypt", "shard": name, "index": i + 1,
                      "total": len(stale), "scanned": 0, "inserted": 0})
        # 微信写 WAL 时快照可能不稳定，单次失败不可靠 —— 重试几次再放弃
        ok = False
        last_err = ""
        for _attempt in range(3):
            try:
                ok = decrypt_all.decrypt_db(raw, src, dst)
                if ok:
                    break
            except Exception as e:
                last_err = f"{type(e).__name__}: {str(e)[:120]}"
            time.sleep(0.8)
        # 直接解密失败（微信持续写入导致快照不稳定）→ 复制稳定副本再解密
        if not ok:
            for _attempt in range(2):
                try:
                    ok = _decrypt_with_snapshot(raw, src, dst)
                    if ok:
                        last_err = ""
                        break
                except Exception as e:
                    last_err = f"{type(e).__name__}: {str(e)[:120]}"
                time.sleep(0.5)
        if ok:
            # 明文镜像不应带 WAL/SHM，清理掉避免读到过期日志
            for suffix in ("-wal", "-shm"):
                try:
                    os.remove(dst + suffix)
                except OSError:
                    pass
        (refreshed if ok else failed).append(name if ok else f"{name}（{last_err or '解密失败'}）")
    if refreshed:
        load_modules()["db"].reset_caches()
    return {"refreshed": refreshed, "failed": failed}


def decrypt_status():
    key_ok = os.path.isfile(os.path.join(paths.CFG["wechat_tool_dir"], "key_windows.txt"))
    db_root = paths.decrypted_db_root()
    dbs = 0
    if os.path.isdir(os.path.join(db_root, "message")):
        dbs = len([n for n in os.listdir(os.path.join(db_root, "message")) if n.startswith("message_") and n.endswith(".db")])
    return {"key_ok": key_ok, "decrypted_db_root": db_root, "db_count": dbs}


_WECHAT_MAIN = ("weixin.exe", "wechat.exe")


def _tasklist_wechat():
    """返回当前「个人微信」主进程 [(name_lower, pid), ...]（精确匹配进程名）。

    注意：WeChatAppEx.exe / WeChatOCR.exe 为微信与「企业微信(WXWork)」共享的小程序
    /OCR 运行时，企业微信运行时会拉起同名的 WeChatAppEx.exe。为避免把企业微信误判成
    个人微信，这里只识别个人微信主程序 Weixin.exe/WeChat.exe。
    """
    try:
        out = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, errors="replace", timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
    except Exception:
        return []
    procs = []
    for line in (out or "").splitlines():
        parts = [p.strip().strip('"') for p in line.split('","')]
        if len(parts) >= 2:
            name = parts[0].strip('"').lower()
            if name in _WECHAT_MAIN:
                try:
                    procs.append((name, int(parts[1])))
                except ValueError:
                    pass
    return procs


def wechat_main_running():
    return bool(_tasklist_wechat())


_run_cache = {"ts": 0.0, "value": False}
_RUN_CACHE_TTL = 5.0  # 秒：tasklist 一次约 500ms，页面渲染期间复用结果


def wechat_running():
    """个人微信主程序（Weixin.exe/WeChat.exe）是否仍在运行。

    结果缓存 5 秒：每次都要 fork 一个 tasklist 子进程（~500ms），仪表盘/媒体页
    等一次请求里可能查多次，缓存后一次请求只付一次代价。
    注意：删除前的硬检查走 ensure_wechat_closed_for_delete → wechat_main_running（不缓存）。
    """
    import time as _t
    now = _t.monotonic()
    if now - _run_cache["ts"] < _RUN_CACHE_TTL:
        return _run_cache["value"]
    value = wechat_main_running()
    _run_cache.update(ts=now, value=value)
    return value


def ensure_wechat_closed_for_delete():
    """删除前的安全检查：个人微信主程序仍在运行则拦截（必须完全退出，含托盘）。

    仅以个人微信主进程为准；企业微信拉起的 WeChatAppEx/WeChatOCR 不会被误判。
    """
    if wechat_main_running():
        raise RuntimeError("微信主程序仍在运行，请完全退出微信（含托盘）后再清理。")


def health():
    acct = paths.account_root()
    dec = decrypt_status()
    usage = shutil.disk_usage(acct if os.path.isdir(acct) else paths.APP_ROOT)
    return {
        "ok": dec["key_ok"] and dec["db_count"] > 0 and os.path.isdir(acct),
        "account_root": acct,
        "account_exists": os.path.isdir(acct),
        "key_ok": dec["key_ok"],
        "decrypted_db_root": dec["decrypted_db_root"],
        "db_count": dec["db_count"],
        "wechat_running": wechat_running(),
        "disk_free_gb": round(usage.free / 1024 ** 3, 1),
        "backup_root": paths.CFG["backup_root"],
        "cloud_sync_dir": paths.CFG.get("cloud_sync_dir") or "",
        "report_root": paths.CFG["report_root"],
    }
