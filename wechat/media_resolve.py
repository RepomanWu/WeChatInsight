"""消息级媒体解析：把聊天记录里的图片/视频/文件消息解析为磁盘上的原文件。

三种媒体在微信 PC 端的落盘规则：
- 图片：msg/attach/<任一目录>/<month>/Img/<hash>.dat（原图）、<hash>_h.dat（高清）、
  <hash>_t.dat（缩略图）。hash 全局唯一，可能落在任意会话目录下。
- 视频：msg/video/<month>/<hash>_raw.mp4（原视频）、<hash>.mp4（压缩）、<hash>_thumb.jpg（封面）。
- 文件：msg/file/<month>/<原文件名>（明文），消息 meta.file_md5 经 hardlink.db 换真实名。

与消息的关联：文件名里的 32 位 hex hash 来自解密镜像表 Msg_<md5(username)> 的
packed_info_data 字段（不在 messages.meta_json 里），因此按 (shard, local_id) 批量回查镜像。
"""
import os
import re
import sqlite3
import time

from core import appdb, paths

HASH_RE = re.compile(rb"[0-9a-f]{32}")
MISSING_HINT = "本地未下载，请在微信中打开原图/视频后重试"

# 进程级磁盘索引缓存：{("image"|"video", month): {stem: abs_path}}
_index_cache = {"ts": 0.0, "image": {}, "video": {}}
_TTL = 300.0


def invalidate():
    _index_cache["ts"] = 0.0
    _index_cache["image"] = {}
    _index_cache["video"] = {}


def _fresh():
    if time.time() - _index_cache["ts"] < _TTL and (_index_cache["image"] or _index_cache["video"]):
        return
    _index_cache["ts"] = time.time()
    _index_cache["image"] = _scan_images()
    _index_cache["video"] = _scan_videos()


def _scan_images():
    """全盘扫 attach 下所有会话目录的 Img/<hash>.dat，得到 {basename: abs_path}。"""
    out = {}
    base = os.path.join(paths.account_root(), "msg", "attach")
    if not os.path.isdir(base):
        return out
    for d in os.listdir(base):
        dd = os.path.join(base, d)
        if not os.path.isdir(dd):
            continue
        for month in os.listdir(dd):
            md = os.path.join(dd, month, "Img")
            if not os.path.isdir(md):
                continue
            try:
                names = os.listdir(md)
            except OSError:
                continue
            for fn in names:
                if fn.endswith(".dat"):
                    out[fn] = os.path.join(md, fn)
    return out


def _scan_videos():
    """扫描 msg/video/<month>/，得到 {stem_hash: {raw, mp4, cover, jpg}}。"""
    out = {}
    base = os.path.join(paths.account_root(), "msg", "video")
    if not os.path.isdir(base):
        return out
    for month in os.listdir(base):
        md = os.path.join(base, month)
        if not os.path.isdir(md):
            continue
        try:
            names = os.listdir(md)
        except OSError:
            continue
        for fn in names:
            stem = fn
            role = None
            if fn.endswith("_raw.mp4"):
                stem, role = fn[:-8], "raw"
            elif fn.endswith(".mp4"):
                stem, role = fn[:-4], "mp4"
            elif fn.endswith("_thumb.jpg"):
                stem, role = fn[:-10], "cover"
            elif fn.endswith(".jpg"):
                stem, role = fn[:-4], "jpg"
            if not role:
                continue
            entry = out.setdefault(stem, {})
            entry["month"] = month
            entry[role] = os.path.join(md, fn)
    return out


def _mirror_path(shard):
    return os.path.join(paths.decrypted_db_root(), "message", shard)


def _read_only(path):
    if not os.path.isfile(path):
        return None
    con = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def fetch_hashes(rows):
    """按 (shard, local_id) 从镜像表 packed_info_data 提取 32位hex hash。

    返回 {(shard, local_id): {hash_str, ...}}；镜像缺失/无字段时返回空集。
    """
    result = {}
    by_shard = {}
    for r in rows:
        shard = r.get("shard")
        if not shard:
            continue
        by_shard.setdefault(shard, []).append(int(r["local_id"]))
    for shard, lids in by_shard.items():
        group = appdb.query_one("SELECT table_name FROM groups WHERE id=?", (rows[0]["group_id"],))
        table = (group or {}).get("table_name") if group else None
        if not table:
            continue
        con = _read_only(_mirror_path(shard))
        if not con:
            continue
        try:
            names = {row["name"] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))}
            if not names:
                continue
            # 分批 IN 查询
            for i in range(0, len(lids), 200):
                chunk = lids[i:i + 200]
                marks = ",".join("?" * len(chunk))
                for row in con.execute(
                        f"SELECT local_id, packed_info_data FROM {table} WHERE local_id IN ({marks})", chunk):
                    data = row["packed_info_data"]
                    if not isinstance(data, bytes):
                        continue
                    hs = {m.decode("ascii") for m in HASH_RE.findall(data)}
                    if hs:
                        result[(shard, row["local_id"])] = hs
        finally:
            con.close()
    return result


def _find_file_attachment(month, name):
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


def _hardlink_con():
    p = os.path.join(paths.decrypted_db_root(), "hardlink", "hardlink.db")
    if not os.path.isfile(p):
        return None
    con = sqlite3.connect("file:" + p + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def resolve_one(row, hash_set):
    """把单个消息行解析为 media dict；hash_set 是该消息的 hash 集合（可能为空）。"""
    typ = str(row.get("type") or "")
    meta = row.get("meta") or row.get("meta_json") or {}
    if isinstance(meta, str):
        try:
            import json
            meta = json.loads(meta or "{}")
        except Exception:
            meta = {}
    ct = int(row.get("create_time") or 0)

    def rel(p):
        return os.path.relpath(p, paths.account_root()) if p else ""

    if typ == "3":
        return _resolve_image(row, hash_set, rel)
    if typ == "43":
        return _resolve_video(row, hash_set, rel)
    if typ == "49":
        return _resolve_file(row, meta, ct, rel)
    return None


def _resolve_image(row, hash_set, rel):
    _fresh()
    idx = _index_cache["image"]
    h = next(iter(hash_set), None) if hash_set else None
    if not h:
        return {"kind": "image", "type": "3", "status": "missing", "full_rel": "", "thumb_rel": "",
                "download_rel": "", "name": "", "size": 0, "hint": MISSING_HINT}
    dat = idx.get(h + ".dat")
    hdat = idx.get(h + "_h.dat")   # _h.dat 才是真原图（高清），.dat 多为压缩版（wxgf）
    tdat = idx.get(h + "_t.dat")
    # 优先真原图 _h.dat，其次压缩版 .dat
    if hdat:
        return {"kind": "image", "type": "3", "status": "full", "full_rel": rel(hdat),
                "thumb_rel": rel(tdat or dat or hdat), "download_rel": rel(hdat), "name": h + "_h.dat",
                "size": os.path.getsize(hdat), "hint": ""}
    if dat:
        return {"kind": "image", "type": "3", "status": "full", "full_rel": rel(dat),
                "thumb_rel": rel(tdat or dat), "download_rel": rel(dat), "name": h + ".dat",
                "size": os.path.getsize(dat), "hint": ""}
    if tdat:
        return {"kind": "image", "type": "3", "status": "thumb", "full_rel": "", "thumb_rel": rel(tdat),
                "download_rel": "", "name": h + "_t.dat", "size": os.path.getsize(tdat),
                "hint": "本地仅保存了缩略图，请在微信中打开原图后重试"}
    return {"kind": "image", "type": "3", "status": "missing", "full_rel": "", "thumb_rel": "",
            "download_rel": "", "name": "", "size": 0, "hint": MISSING_HINT}


def _resolve_video(row, hash_set, rel):
    _fresh()
    idx = _index_cache["video"]
    h = next(iter(hash_set), None) if hash_set else None
    if not h:
        return {"kind": "video", "type": "43", "status": "missing", "full_rel": "", "thumb_rel": "",
                "download_rel": "", "name": "", "size": 0, "hint": MISSING_HINT}
    entry = idx.get(h)
    if entry:
        raw = entry.get("raw")
        mp4 = entry.get("mp4")
        cover = entry.get("cover") or entry.get("jpg")
        if raw:
            return {"kind": "video", "type": "43", "status": "full", "full_rel": rel(raw),
                    "thumb_rel": rel(cover) if cover else "", "download_rel": rel(raw),
                    "name": os.path.basename(raw), "size": os.path.getsize(raw), "hint": "",
                    "original": True}
        if mp4:
            return {"kind": "video", "type": "43", "status": "full", "full_rel": rel(mp4),
                    "thumb_rel": rel(cover) if cover else "", "download_rel": rel(mp4),
                    "name": os.path.basename(mp4), "size": os.path.getsize(mp4), "hint": "",
                    "original": False}
        if cover:
            return {"kind": "video", "type": "43", "status": "thumb", "full_rel": "", "thumb_rel": rel(cover),
                    "download_rel": "", "name": os.path.basename(cover), "size": os.path.getsize(cover),
                    "hint": "本地仅保存了封面，请在微信中打开该视频后重试"}
    return {"kind": "video", "type": "43", "status": "missing", "full_rel": "", "thumb_rel": "",
            "download_rel": "", "name": "", "size": 0, "hint": MISSING_HINT}


def _resolve_file(row, meta, ct, rel):
    md5 = (meta.get("file_md5") or "").lower()
    name = meta.get("file_name") or ""
    if not md5 and not name:
        return {"kind": "file", "type": "49", "status": "missing", "full_rel": "", "thumb_rel": "",
                "download_rel": "", "name": name, "size": int(meta.get("file_size") or 0),
                "hint": "无法定位该文件"}
    if md5:
        con = _hardlink_con()
        if con:
            try:
                hit = con.execute("SELECT file_name FROM file_hardlink_info_v4 WHERE md5=? LIMIT 1", (md5,)).fetchone()
                if hit and hit["file_name"]:
                    name = hit["file_name"] or name
            finally:
                con.close()
    from datetime import datetime
    month = datetime.fromtimestamp(int(ct)).strftime("%Y-%m") if ct else ""
    p = _find_file_attachment(month, name)
    if p:
        return {"kind": "file", "type": "49", "status": "full", "full_rel": rel(p), "thumb_rel": "",
                "download_rel": rel(p), "name": os.path.basename(p), "size": os.path.getsize(p), "hint": ""}
    return {"kind": "file", "type": "49", "status": "missing", "full_rel": "", "thumb_rel": "",
            "download_rel": "", "name": name, "size": int(meta.get("file_size") or 0),
            "hint": "本地未下载该附件，请在微信中打开后重试"}


def _wants_media(row):
    if int(row.get("has_media") or 0) != 1:
        return False
    typ = str(row.get("type") or "")
    if typ in ("3", "43"):
        return True
    if typ == "49":
        meta = row.get("meta") or row.get("meta_json") or {}
        if isinstance(meta, str):
            try:
                import json
                meta = json.loads(meta or "{}")
            except Exception:
                meta = {}
        return bool(meta.get("file_md5") or meta.get("file_name"))
    return False


def attach_media(items):
    """给消息列表批量附加 media 字段（原地修改并返回 items）。"""
    if not items:
        return items
    media_rows = [r for r in items if _wants_media(r)]
    if not media_rows:
        return items
    hashes = fetch_hashes(media_rows)
    for r in items:
        if not _wants_media(r):
            continue
        hs = hashes.get((r.get("shard"), int(r.get("local_id") or 0))) or set()
        m = resolve_one(r, hs)
        if m:
            r["media"] = m
    return items


# ---------------------------------------------------------------- 批量导出
def export_group_media(group_id, start_ts, end_ts, target_dir, kinds=None, progress=None, cancel=None):
    """按时间范围导出某群的原始媒体：图片解密为 jpg/png、视频拷原视频、文件拷原样。

    返回 {total, ok, failed, skipped, missing, target}。缺失文件计入 missing 不算失败。
    """
    from core.progress import StepTracker
    invalidate()  # 导出前强制刷新磁盘索引
    kinds = kinds or ["image", "video", "file"]
    where = ["group_id=? AND create_time>=? AND create_time<?"]
    args = [group_id, int(start_ts or 0), int(end_ts or 0)]
    rows = appdb.query(
        f"SELECT * FROM messages WHERE {' AND '.join(where)} ORDER BY create_time ASC", args)
    candidates = [r for r in rows if _wants_media(r)]
    total = len(candidates)

    tr = StepTracker(progress, [("scan", "扫描媒体消息"), ("export", "导出媒体")])
    tr.begin("scan")
    tr.done(f"发现 {total} 条媒体消息", total=total)
    if not total:
        tr.finish(result={"total": 0, "ok": 0, "failed": 0, "skipped": 0, "missing": 0, "target": target_dir})
        return {"total": 0, "ok": 0, "failed": 0, "skipped": 0, "missing": 0, "target": target_dir}

    hashes = fetch_hashes(candidates)
    stats = {"total": total, "ok": 0, "failed": 0, "skipped": 0, "missing": 0, "target": target_dir}
    root = target_dir
    os.makedirs(root, exist_ok=True)
    tr.begin("export", done=0, total=total)
    for idx, row in enumerate(candidates, 1):
        if cancel and cancel():
            raise RuntimeError("已取消")
        typ = str(row.get("type") or "")
        kind = {"3": "image", "43": "video", "49": "file"}.get(typ, "")
        if kind not in kinds:
            stats["skipped"] += 1
            tr.update(done=idx, total=total, **stats)
            continue
        hs = hashes.get((row.get("shard"), int(row.get("local_id") or 0))) or set()
        m = resolve_one(row, hs)
        try:
            if not m or m["status"] == "missing":
                stats["missing"] += 1
            elif m["status"] == "thumb":
                stats["skipped"] += 1
            else:
                dst_dir = os.path.join(root, kind + "s")
                os.makedirs(dst_dir, exist_ok=True)
                src = os.path.join(paths.account_root(), m["full_rel"])
                if not os.path.isfile(src):
                    stats["missing"] += 1
                elif kind == "image" and src.lower().endswith(".dat"):
                    _export_image(src, dst_dir, m, stats)
                else:
                    dst = os.path.join(dst_dir, os.path.basename(m["full_rel"]))
                    if not (os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src)):
                        with open(src, "rb") as fi, open(dst, "wb") as fo:
                            fo.write(fi.read())
                        stats["ok"] += 1
                    else:
                        stats["skipped"] += 1
        except Exception:
            stats["failed"] += 1
        tr.update(done=idx, total=total, **{k: v for k, v in stats.items() if k != "total"})
    tr.done(f"导出 {stats['ok']} · 跳过 {stats['skipped']} · 缺失 {stats['missing']} · 失败 {stats['failed']}",
            done=total, total=total, **{k: v for k, v in stats.items() if k != "total"})
    tr.finish(result=stats)
    return stats


def _export_image(src, dst_dir, media, stats):
    from wechat import imagedec
    aes, xor = imagedec.cached_keys()
    if not aes:
        probe = None
        try:
            import glob
            for p in glob.glob(os.path.join(paths.account_root(), "msg", "attach", "*", "*", "Img", "*.dat")):
                head = open(p, "rb").read(40)
                if head[:6] == imagedec.V2_MAGIC:
                    probe = head[15:31]
                    break
        except Exception:
            probe = None
        if probe:
            aes, xor = imagedec.ensure_key(None, refresh=False, timeout=30)
        if not aes:
            stats["failed"] += 1
            return
    try:
        data = open(src, "rb").read()
        out, ext = imagedec.decrypt_bytes(data, aes, imagedec.derive_xor_key(src) or xor)
        if not out:
            stats["skipped"] += 1
            return
        # wxgf（微信私有 HEVC 图片）经 ffmpeg 转成 jpg/gif 再导出
        if ext == "wxgf":
            conv, cext = imagedec.wxgf_to_image(out)
            if conv:
                out, ext = conv, cext
        if ext not in ("jpg", "png", "gif", "webp"):
            stats["skipped"] += 1
            return
        dst = os.path.join(dst_dir, os.path.splitext(os.path.basename(src))[0] + "." + ext)
        if not (os.path.isfile(dst) and os.path.getsize(dst) == len(out)):
            with open(dst, "wb") as f:
                f.write(out)
            stats["ok"] += 1
        else:
            stats["skipped"] += 1
    except Exception:
        stats["failed"] += 1