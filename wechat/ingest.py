import json
import os
import re
import time

from core import appdb, paths
from core.progress import StepTracker, strip_steps
from wechat import bridge

INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def slugify(name):
    s = INVALID.sub("_", name).strip().strip(".")
    return (s[:40] or "group")


def ensure_group(wxid, display_name=None, chat_type=None, tables=None):
    row = appdb.query_one("SELECT * FROM groups WHERE username=?", (wxid,))
    if row:
        return row
    # 只允许加入本机确实存在本地消息表的会话；已彻底删除的会话其解密消息表已被清除，
    # 这里直接拒绝，避免被重新导入成 0 条的“幽灵”会话。
    # tables 可由批量加入时预先算好传入，避免每个会话都重扫一遍消息分片。
    if bridge.table_name(wxid) not in (tables if tables is not None else bridge.existing_message_tables()):
        raise ValueError("该会话在本机没有可导入的本地消息（可能已被彻底删除，或尚未在此电脑上打开过）。请在微信中打开该会话后再试。")
    mods = bridge.load_modules()
    name = display_name or mods["contacts"].resolve_contact_name(wxid)
    ctype = chat_type or bridge.classify_wxid(wxid)
    appdb.execute(
        "INSERT INTO groups(username, display_name, slug, table_name, md5_username, added_at, chat_type) VALUES(?,?,?,?,?,?,?)",
        (wxid, name, slugify(name), bridge.table_name(wxid), bridge.md5hex(wxid), appdb.now(), ctype),
    )
    bridge.invalidate_slug_cache()
    return appdb.query_one("SELECT * FROM groups WHERE username=?", (wxid,))


def list_groups(order="name"):
    """已纳管会话列表。order="name" 按名称 A-Z（下拉/选择器用）；"added" 按加入时间倒序。"""
    rows = appdb.query("SELECT * FROM groups ORDER BY added_at DESC")
    # sync_state 的「最后更新时间」一条 GROUP BY 全算出来，避免逐会话查 478 次
    last_sync = {r["group_id"]: r["t"] for r in appdb.query(
        "SELECT group_id, MAX(updated_at) AS t FROM sync_state GROUP BY group_id")}
    for r in rows:
        stat = appdb.query_one(
            "SELECT COUNT(*) AS n, MIN(create_time) AS first_ts, MAX(create_time) AS last_ts FROM messages WHERE group_id=?",
            (r["id"],),
        )
        r.update(stat or {})
        if not r.get("last_sync_at"):
            # 旧数据没有记录同步时间时，用该会话各分片最后一次增量位点更新时间兜底
            r["last_sync_at"] = last_sync.get(r["id"])
        r["type_label"] = bridge.chat_type_label(r.get("chat_type"))
        r["type_dir"] = bridge.chat_type_dir(r.get("chat_type"))
    return bridge.sort_groups(rows, by="type" if order == "type" else ("added" if order == "added" else "name"))


def group_options(with_all=True):
    """给下拉用的精简会话列表：按「群聊 / 私聊 / 客服 / 公众号」分组，组内 A-Z。"""
    out = []
    if with_all:
        out.append({"id": "", "display_name": "全部会话", "chat_type": "_all", "type_label": "全部"})
    for g in list_groups(order="type"):
        out.append({"id": g["id"], "display_name": g["display_name"], "username": g["username"],
                    "chat_type": g["chat_type"], "type_label": g["type_label"], "n": g.get("n") or 0})
    return out


def available_groups():
    managed = {r["username"] for r in appdb.query("SELECT username FROM groups")}
    items = bridge.list_chatrooms() + bridge.list_contact_sessions()
    return [g for g in items if g["username"] not in managed]


def _decode_type(mods, local_type, hexstr):
    msg = mods["message"]
    typ = msg.normalize_type(str(local_type or ""))
    meta = {}
    try:
        raw = msg.decode_message_hex(hexstr) if hexstr else ""
    except Exception:
        raw = ""
    if typ in ("10000", "10002"):
        sysmsg = msg.parse_system_message(raw, default_event="recall" if typ == "10002" else "")
        return typ, sysmsg.get("text") or "[系统消息]", meta
    if typ == "3":
        return typ, "[图片]", meta
    if typ == "43":
        m = re.search(r'(?:md5|newmd5|rawmd5)="([0-9a-fA-F]{32})"', raw or "")
        if m:
            meta["file_md5"] = m.group(1).lower()
        return typ, "[视频]", meta
    if typ == "34":
        return typ, "[语音]", meta
    if typ == "47":
        return typ, "[表情]", meta
    if typ == "42":
        return typ, "[名片]", meta
    if typ == "48":
        return typ, "[位置]", meta
    if typ == "49":
        try:
            parsed = mods["appmsg"].parse_app_message(raw, local_type)
        except Exception:
            return typ, "[分享卡片]", meta
        for k in ("label", "title", "url", "app_type", "kind", "file_name", "file_ext", "file_size", "file_md5"):
            if parsed.get(k) not in (None, ""):
                meta[k] = parsed.get(k)
        return typ, parsed.get("summary") or "[分享卡片]", meta
    return typ, (raw or "").strip(), meta


def sync_group(group_id, progress=None, cancel_check=None, refresh=True, rebuild_fts=False, track_steps=True):
    """同步单个会话的消息。

    rebuild_fts 默认 False：FTS5 全量重建 34 万行是秒级开销，单群同步时不再每次重建，
    改由 sync_all 结束时统一重建一次（检索路径目前未用 FTS，重建只是保险）。
    """
    tr = (StepTracker(progress, [
        ("refresh", "刷新解密镜像"),
        ("read", "读取并写入消息"),
        ("fts", "重建全文索引"),
    ]) if track_steps else None)

    def emit(**kw):
        if tr is not None:
            tr.update(**kw)
        elif progress:
            progress(kw)

    # 同步前先把源微信库中更新过的分片重新解密，否则读到的仍是陈旧镜像
    refreshed = []
    if refresh:
        if tr is not None:
            tr.begin("refresh")
        try:
            refreshed = bridge.refresh_decrypted_shards(
                (lambda p: tr.update(**strip_steps(p))) if tr is not None else progress,
                cancel_check).get("refreshed", [])
        except Exception:
            pass
        if tr is not None:
            tr.done(f"刷新 {len(refreshed)} 个分片" if refreshed else "镜像已是最新")
    elif tr is not None:
        tr.skip("refresh", "已统一刷新")
    mods = bridge.load_modules()
    db = mods["db"]
    group = appdb.query_one("SELECT * FROM groups WHERE id=?", (group_id,))
    if not group:
        raise ValueError("群组不存在")
    table, wxid = group["table_name"], group["username"]
    my_id = bridge.my_wxid()
    dbs = db.get_message_dbs()
    inserted = scanned = 0
    name_cache = {}

    def sender_name(sender):
        if not sender:
            return ""
        if sender == my_id:
            return "我"
        if sender not in name_cache:
            name_cache[sender] = bridge.resolve_name(sender)
        return name_cache[sender]

    if tr is not None:
        tr.begin("read", scanned=0, inserted=0, group=group["display_name"])
    for shard in dbs:
        if cancel_check and cancel_check():
            break
        shard_name = os.path.basename(shard)
        names = {r["name"] for r in db.query(shard, "SELECT name FROM sqlite_master WHERE type='table'")}
        if table not in names:
            continue
        # sync_state 统一用分片文件名（basename）作为键，避免与完整路径不一致导致每次全量重扫
        state = appdb.query_one("SELECT max_local_id FROM sync_state WHERE group_id=? AND shard=?", (group_id, shard_name))
        last = int(state["max_local_id"]) if state and state["max_local_id"] else 0
        id2wxid = {int(r["rowid"]): r["user_name"] for r in db.query(shard, "SELECT rowid, user_name FROM Name2Id")}
        sql = (
            f"SELECT local_id, server_id, create_time, local_type, real_sender_id, "
            f"hex(message_content) AS msg_hex FROM {table} WHERE local_id > {last} ORDER BY local_id ASC"
        )
        batch = []
        max_local = last
        max_ct = 0
        for row in db.iter_query(shard, sql, batch_size=500):
            scanned += 1
            typ, body, meta = _decode_type(mods, row.get("local_type"), row.get("msg_hex"))
            sender = id2wxid.get(int(row.get("real_sender_id") or 0), "")
            ct = int(row.get("create_time") or 0)
            max_local = max(max_local, int(row.get("local_id") or 0))
            max_ct = max(max_ct, ct)
            batch.append((
                group_id, shard_name, int(row.get("local_id") or 0), int(row.get("server_id") or 0),
                ct, sender, sender_name(sender), 1 if sender == my_id else 0, typ, body,
                json.dumps(meta, ensure_ascii=False) if meta else None,
                1 if typ in ("3", "43", "34") or meta.get("file_md5") else 0,
            ))
            if len(batch) >= 500:
                inserted += _flush(batch)
                batch.clear()
                emit(scanned=scanned, inserted=inserted, shard=shard_name, group=group["display_name"])
                if cancel_check and cancel_check():
                    break
        if batch:
            inserted += _flush(batch)
        if max_local > last:
            appdb.execute(
                "INSERT INTO sync_state(group_id, shard, max_local_id, max_create_time, updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(group_id, shard) DO UPDATE SET max_local_id=excluded.max_local_id, max_create_time=excluded.max_create_time, updated_at=excluded.updated_at",
                (group_id, shard_name, max_local, max_ct, int(time.time())),
            )
        emit(scanned=scanned, inserted=inserted, shard=shard_name, group=group["display_name"])
    if tr is not None:
        tr.done(f"扫描 {scanned} · 入库 {inserted}", scanned=scanned, inserted=inserted,
                group=group["display_name"])
    if rebuild_fts:
        if tr is not None:
            tr.begin("fts")
        try:
            appdb.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        except Exception:
            pass
        if tr is not None:
            tr.done()
    elif tr is not None:
        tr.skip("fts", "稍后统一重建")
    # 记录本次同步完成时间（即使没有新消息也更新），用于列表展示“最后同步”
    appdb.execute("UPDATE groups SET last_sync_at=? WHERE id=?", (appdb.now(), group_id))
    return {"scanned": scanned, "inserted": inserted, "decrypt_refreshed": refreshed}


def sync_all(progress=None, cancel_check=None, group_ids=None, fetch_media=False):
    """一键同步全部已纳管会话：解密镜像只刷新一次，FTS 索引最后统一重建。

    group_ids 非空时只同步这些会话（批量加入后用）。
    fetch_media=True 时在同步完成后模拟微信客户端逐条点开图片/视频/文件，
    触发微信下载原文件（增量：只处理仍未下载的媒体）。
    """
    tr = StepTracker(progress, [
        ("refresh", "刷新解密镜像"),
        ("groups", "逐会话同步消息"),
        ("fts", "统一重建全文索引"),
        ("media", "下载原图/原视频/原文件"),
    ])
    refreshed = []
    refresh_failed = []
    refresh_error = ""
    tr.begin("refresh")
    try:
        _rr = bridge.refresh_decrypted_shards(
            lambda p: tr.update(**strip_steps(p)), cancel_check) or {}
        refreshed = _rr.get("refreshed", [])
        refresh_failed = _rr.get("failed", []) or []
    except Exception as e:
        # 解密失败不能静默吞掉：否则读到陈旧镜像也会"0 条新消息、0 推送"且无任何提示
        refresh_error = str(e)[:300]
    if refresh_error:
        tr.done(f"刷新解密镜像失败：{refresh_error}")
    elif refresh_failed:
        tr.done(f"刷新 {len(refreshed)} 个分片 · {len(refresh_failed)} 个失败：{', '.join(refresh_failed[:5])}")
    else:
        tr.done(f"刷新 {len(refreshed)} 个分片" if refreshed else "镜像已是最新")

    groups = appdb.query("SELECT id, display_name FROM groups ORDER BY added_at DESC")
    if group_ids:
        wanted = {int(g) for g in group_ids}
        groups = [g for g in groups if g["id"] in wanted]
    total = len(groups)
    scanned = inserted = 0
    details = []
    tr.begin("groups", done=0, total=total, groups=total, scanned=0, inserted=0)
    for i, g in enumerate(groups, 1):
        if cancel_check and cancel_check():
            break
        tr.update(done=i - 1, total=total, groups=total, index=i,
                  group=g["display_name"], scanned=scanned, inserted=inserted)

        def sub_progress(p, _g=g, _i=i):
            payload = strip_steps(p)
            payload.update({"phase": "group", "group": _g["display_name"], "index": _i, "total": total,
                            "group_index": _i, "group_total": total})
            tr.update(**payload)

        try:
            r = sync_group(g["id"], sub_progress, cancel_check, refresh=False,
                           rebuild_fts=False, track_steps=False)
        except Exception as e:
            details.append({"id": g["id"], "group": g["display_name"], "error": str(e)[:200]})
            continue
        scanned += r.get("scanned", 0)
        inserted += r.get("inserted", 0)
        details.append({"id": g["id"], "group": g["display_name"],
                        "scanned": r.get("scanned", 0), "inserted": r.get("inserted", 0)})
    tr.done(f"同步 {total} 个会话 · 扫描 {scanned} · 入库 {inserted}",
            done=total, total=total, groups=total, scanned=scanned, inserted=inserted)

    tr.begin("fts")
    try:
        appdb.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    except Exception:
        pass
    tr.done()
    # 同步后刷新媒体磁盘索引，让新下载的原图/原视频立即可见
    try:
        from wechat import media_resolve
        media_resolve.invalidate()
    except Exception:
        pass

    media_result = None
    if fetch_media:
        tr.begin("media", message="正在模拟微信客户端下载原文件")
        try:
            from wechat import media_sync
            media_result = media_sync.fetch_all(
                group_ids=group_ids, progress=lambda p: tr.update(**strip_steps(p)),
                cancel=cancel_check)
            if media_result.get("skipped"):
                tr.done(media_result.get("reason") or "已跳过")
            else:
                tr.done(f"处理 {media_result.get('groups', 0)} 个会话 · "
                        f"点开 {media_result.get('clicked', 0)} 项 · "
                        f"新落盘 {media_result.get('new_files', 0)} 个原文件")
        except Exception as e:
            tr.done(f"媒体下载失败：{str(e)[:200]}")
    else:
        tr.skip("media", "未启用")

    result = {"groups": total, "scanned": scanned, "inserted": inserted,
              "decrypt_refreshed": refreshed, "details": details[:80]}
    if media_result is not None:
        result["media"] = media_result
    if refresh_error:
        result["refresh_error"] = refresh_error
    if refresh_failed:
        result["decrypt_failed"] = refresh_failed
    tr.finish(result=result)
    return result


def _flush(batch):
    """写入一批消息，返回真正新增的行数（重复行会被 OR IGNORE 跳过）。"""
    con = appdb.connect()
    before = con.total_changes
    con.executemany(
        "INSERT OR IGNORE INTO messages(group_id, shard, local_id, server_id, create_time, sender_wxid, sender_name, is_me, type, body, meta_json, has_media) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        batch,
    )
    con.commit()
    return con.total_changes - before
