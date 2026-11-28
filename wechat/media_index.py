import json
import os
import re
import sqlite3
from datetime import datetime

from core import appdb, paths
from wechat import bridge

MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def _month_of(ts):
    return datetime.fromtimestamp(int(ts)).strftime("%Y-%m")


def _month_ok(month, months):
    return not months or month in months


def _months_between(start_ts, end_ts):
    if not start_ts and not end_ts:
        return set()
    start = datetime.fromtimestamp(int(start_ts)) if start_ts else datetime(2010, 1, 1)
    end = datetime.fromtimestamp(int(end_ts)) if end_ts else datetime.now()
    months = set()
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        months.add(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return months


def _hardlink_con():
    p = os.path.join(paths.decrypted_db_root(), "hardlink", "hardlink.db")
    if not os.path.isfile(p):
        return None
    con = sqlite3.connect("file:" + p + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _find_file(month, name):
    base = os.path.join(paths.account_root(), "msg", "file", month)
    if not os.path.isdir(base) or not name:
        return None
    exact = os.path.join(base, name)
    if os.path.isfile(exact):
        return exact
    try:
        for n in os.listdir(base):
            if n == name or n.startswith(name + "(") or name in n:
                p = os.path.join(base, n)
                if os.path.isfile(p):
                    return p
    except OSError:
        pass
    return None


def _find_video(month, name, md5):
    base = os.path.join(paths.account_root(), "msg", "video", month)
    if not os.path.isdir(base):
        return None
    candidates = []
    if name:
        candidates += [name, name + ".mp4"]
    if md5:
        candidates += [md5 + ".mp4", md5 + "_raw.mp4"]
    for c in candidates:
        p = os.path.join(base, c)
        if os.path.isfile(p):
            return p
    return None


def inventory(group_id, start_ts=None, end_ts=None, kinds=("image", "file", "video"), include_thumbnails=True, include_unverified=None):
    """盘点媒体；group_id 为空时汇总所有纳管会话。"""
    if group_id:
        return _inventory_group(int(group_id), start_ts, end_ts, kinds, include_thumbnails, include_unverified)
    items = []
    for g in appdb.query("SELECT id FROM groups ORDER BY id"):
        try:
            items.extend(_inventory_group(g["id"], start_ts, end_ts, kinds,
                                          include_thumbnails, include_unverified))
        except ValueError:
            continue
    return items


def _inventory_group(group_id, start_ts=None, end_ts=None, kinds=("image", "file", "video"), include_thumbnails=True, include_unverified=None):
    group = appdb.query_one("SELECT * FROM groups WHERE id=?", (group_id,))
    if not group:
        raise ValueError("群组不存在")
    account = paths.account_root()
    months = _months_between(start_ts, end_ts)
    items = []
    seen = set()

    def add(kind, abs_path, month, msg_md5=None, verified=True, note=""):
        rel = os.path.relpath(abs_path, account)
        if rel in seen or not os.path.isfile(abs_path):
            return
        seen.add(rel)
        st = os.stat(abs_path)
        items.append({
            "kind": kind,
            "rel_source": rel,
            "abs_path": abs_path,
            "month": month,
            "name": os.path.basename(abs_path),
            "size": st.st_size,
            "msg_md5": msg_md5 or "",
            "verified": verified,
            "note": note,
        })

    if "image" in kinds:
        img_root = os.path.join(account, "msg", "attach", group["md5_username"])
        if os.path.isdir(img_root):
            for month in sorted(os.listdir(img_root)):
                md = os.path.join(img_root, month, "Img")
                if not MONTH_RE.match(month) or not _month_ok(month, months) or not os.path.isdir(md):
                    continue
                for fn in os.listdir(md):
                    p = os.path.join(md, fn)
                    if os.path.isfile(p):
                        if not include_thumbnails and fn.lower().endswith("_t.dat"):
                            continue
                        add("image", p, month, note="V2 加密 .dat" if fn.endswith(".dat") else "")

    con = _hardlink_con()
    try:
        # 时间过滤下推到 SQL：大群有数万条文件/视频消息，全量拉到 Python 再过滤很慢
        def _q(sql):
            where, args = [sql], [group_id]
            if start_ts:
                where.append("create_time>=?"); args.append(int(start_ts))
            if end_ts:
                where.append("create_time<?"); args.append(int(end_ts))
            return appdb.query(" AND ".join(where) + " ORDER BY create_time ASC", args)

        if "file" in kinds:
            rows = _q("SELECT * FROM messages WHERE group_id=? AND type='49' AND meta_json LIKE '%file_md5%'")
        else:
            rows = []
        for r in rows:
            month = _month_of(r["create_time"])
            if not _month_ok(month, months):
                continue
            meta = json.loads(r["meta_json"] or "{}")
            md5 = (meta.get("file_md5") or "").lower()
            name = meta.get("file_name") or ""
            if con and md5:
                hit = con.execute("SELECT file_name FROM file_hardlink_info_v4 WHERE md5=? LIMIT 1", (md5,)).fetchone()
                if hit:
                    name = hit["file_name"] or name
            p = _find_file(month, name)
            if p:
                add("file", p, month, md5)
            elif name:
                items.append({
                    "kind": "file", "rel_source": "", "abs_path": "", "month": month, "name": name,
                    "size": int(meta.get("file_size") or 0), "msg_md5": md5, "verified": False,
                    "note": "消息中存在，磁盘未找到",
                })

        if "video" in kinds:
            vrows = _q("SELECT * FROM messages WHERE group_id=? AND type='43'")
            for r in vrows:
                if not (not start_ts or r["create_time"] >= start_ts) or not (not end_ts or r["create_time"] < end_ts):
                    continue
                month = _month_of(r["create_time"])
                if not _month_ok(month, months):
                    continue
                meta = json.loads(r["meta_json"] or "{}")
                md5 = (meta.get("file_md5") or "").lower()
                name = ""
                if con and md5:
                    hit = con.execute("SELECT file_name FROM video_hardlink_info_v4 WHERE md5=? LIMIT 1", (md5,)).fetchone()
                    if hit:
                        name = hit["file_name"] or ""
                p = _find_video(month, name, md5)
                if p:
                    add("video", p, month, md5)
            # 共享目录 msg/video 中未匹配到本会话消息的视频无法按会话归属，
            # 默认不计入（避免每个会话都显示同一批全局视频）；仅在调用方显式要求时纳入。
            if include_unverified is None:
                include_unverified = appdb.get_setting("include_unverified_videos", "0") == "1"
            if include_unverified:
                vroot = os.path.join(account, "msg", "video")
                if os.path.isdir(vroot):
                    for month in sorted(os.listdir(vroot)):
                        if not MONTH_RE.match(month) or not _month_ok(month, months):
                            continue
                        for fn in os.listdir(os.path.join(vroot, month)):
                            if fn.endswith(".mp4") and not fn.endswith("_raw.mp4"):
                                add("video", os.path.join(vroot, month, fn), month, verified=False, note="未匹配到具体消息")
    finally:
        if con:
            con.close()

    return items


def cache_inventory(group_id):
    """缓存盘点；group_id 为空时汇总所有纳管会话（全局缓存只算一次）。"""
    if group_id:
        return _cache_inventory_group(group_id)
    out, seen = [], set()
    for g in appdb.query("SELECT id FROM groups ORDER BY id"):
        for it in _cache_inventory_group(g["id"], include_global=False):
            if it["path"] not in seen:
                seen.add(it["path"])
                out.append(it)
    for it in _global_cache_items():
        if it["path"] not in seen:
            seen.add(it["path"])
            out.append(it)
    return out


def _global_cache_items():
    account = paths.account_root()
    items = []
    for sub in ("cache", "temp"):
        base = os.path.join(account, sub)
        if not os.path.isdir(base):
            continue
        for dirpath, _, files in os.walk(base):
            for fn in files:
                p = os.path.join(dirpath, fn)
                try:
                    items.append({"path": p, "size": os.path.getsize(p), "note": "全局缓存"})
                except OSError:
                    pass
    return items


def _cache_inventory_group(group_id, include_global=True):
    group = appdb.query_one("SELECT * FROM groups WHERE id=?", (group_id,))
    if not group:
        return []
    account = paths.account_root()
    root = os.path.join(account, "msg", "attach", group["md5_username"])
    items = []
    if os.path.isdir(root):
        for dirpath, _, files in os.walk(root):
            for fn in files:
                p = os.path.join(dirpath, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if fn.endswith("_t.dat") or st.st_size == 0:
                    items.append({"path": p, "size": st.st_size, "note": "缩略图" if fn.endswith("_t.dat") else "空文件"})
    if include_global:
        items.extend(_global_cache_items())
    return items
