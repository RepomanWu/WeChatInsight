import json
import time
from datetime import datetime

from core import appdb
from wechat import media_resolve


def ts_str(ts):
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def enrich(row):
    row["time"] = ts_str(row.get("create_time"))
    try:
        row["meta"] = json.loads(row["meta_json"]) if row.get("meta_json") else {}
    except Exception:
        row["meta"] = {}
    return row


def _kind_clause(kind):
    """资源类型筛选：图片/语音/视频/文件/链接/公众号/小程序/音乐/聊天记录/视频号。"""
    return {
        "image": "type='3'",
        "voice": "type='34'",
        "video": "type='43'",
        "file": "type NOT IN ('3','34','43') AND meta_json LIKE '%\"file_md5\"%'",
        "mp": "body LIKE '%mp.weixin.qq.com%'",
        "link": "meta_json LIKE '%\"kind\": \"link\"%' AND body NOT LIKE '%mp.weixin.qq.com%'",
        "mini_program": "meta_json LIKE '%\"kind\": \"mini_program\"%'",
        "music": "meta_json LIKE '%\"kind\": \"music\"%'",
        "chat_history": "meta_json LIKE '%\"kind\": \"chat_history\"%'",
        "finder": "(meta_json LIKE '%\"kind\": \"finder\"%' OR meta_json LIKE '%\"kind\": \"finder_live\"%')",
    }.get(kind)


def build_filter(group_id, start_ts=None, end_ts=None, q=None, topic_id=None, type_filter=None,
                 sender=None, kind=None):
    where = ["group_id=?"]
    args = [group_id]
    if start_ts:
        where.append("create_time >= ?")
        args.append(int(start_ts))
    if end_ts:
        where.append("create_time < ?")
        args.append(int(end_ts))
    if type_filter:
        where.append("type = ?")
        args.append(str(type_filter))
    if sender:
        where.append("sender_name = ?")
        args.append(sender)
    if kind:
        clause = _kind_clause(kind)
        if clause:
            where.append(f"({clause})")
    if topic_id:
        topic = appdb.query_one("SELECT * FROM topics WHERE id=?", (topic_id,))
        if topic:
            keywords = json.loads(topic["keywords_json"])
            if keywords:
                where.append("(" + " OR ".join(["body LIKE ?"] * len(keywords)) + ")")
                args.extend([f"%{k}%" for k in keywords])
    if q:
        where.append("body LIKE ?")
        args.append(f"%{q}%")
    return " AND ".join(where), args


def search_messages(group_id, start_ts=None, end_ts=None, q=None, topic_id=None,
                    type_filter=None, limit=100, offset=0, sender=None, kind=None, desc=False):
    """desc=True 时从最新消息往前取（仍按时间正序返回），用于“最近 N 条”场景。"""
    clause, args = build_filter(group_id, start_ts, end_ts, q, topic_id, type_filter, sender, kind)
    total = appdb.query_one(f"SELECT COUNT(*) AS n FROM messages WHERE {clause}", args)["n"]
    order = "DESC" if desc else "ASC"
    rows = appdb.query(
        f"SELECT * FROM messages WHERE {clause} ORDER BY create_time {order}, id {order} LIMIT ? OFFSET ?",
        args + [int(limit), int(offset)],
    )
    if desc:
        rows.reverse()
    items = [enrich(r) for r in rows]
    return {"total": total, "items": media_resolve.attach_media(items)}


def list_senders(group_id, limit=300):
    return appdb.query(
        "SELECT sender_name AS name, COUNT(*) AS count FROM messages "
        "WHERE group_id=? AND sender_name IS NOT NULL AND sender_name<>'' "
        "GROUP BY sender_name ORDER BY count DESC LIMIT ?",
        (group_id, int(limit)),
    )


def context(group_id, shard, local_id, before=20, after=20):
    target = appdb.query_one(
        "SELECT * FROM messages WHERE group_id=? AND shard=? AND local_id=?",
        (group_id, shard, local_id),
    )
    if not target:
        return {"target": None, "before": [], "after": []}
    prev = appdb.query(
        "SELECT * FROM messages WHERE group_id=? AND (create_time < ? OR (create_time = ? AND id < ?)) "
        "ORDER BY create_time DESC, id DESC LIMIT ?",
        (group_id, target["create_time"], target["create_time"], target["id"], int(before)),
    )
    prev.reverse()
    nxt = appdb.query(
        "SELECT * FROM messages WHERE group_id=? AND (create_time > ? OR (create_time = ? AND id > ?)) "
        "ORDER BY create_time ASC, id ASC LIMIT ?",
        (group_id, target["create_time"], target["create_time"], target["id"], int(after)),
    )
    target_row = enrich(target)
    before = media_resolve.attach_media([enrich(r) for r in prev])
    after = media_resolve.attach_media([enrich(r) for r in nxt])
    return {
        "target": target_row,
        "before": before,
        "after": after,
    }


def export_messages(group_id, start_ts=None, end_ts=None, q=None, topic_id=None, fmt="md",
                    sender=None, kind=None):
    clause, args = build_filter(group_id, start_ts, end_ts, q, topic_id, None, sender, kind)
    rows = appdb.query(
        f"SELECT * FROM messages WHERE {clause} ORDER BY create_time ASC, id ASC",
        args,
    )
    lines = []
    if fmt == "csv":
        lines.append("time,sender,type,content")
        for r in rows:
            content = (r.get("body") or "").replace('"', '""')
            lines.append(f'"{ts_str(r["create_time"])}","{r.get("sender_name") or ""}","{r.get("type")}","{content}"')
    else:
        for r in rows:
            lines.append(f'- **{ts_str(r["create_time"])} · {r.get("sender_name") or "未知"}**：{(r.get("body") or "").replace(chr(10), " ")}')
    return "\n".join(lines)
