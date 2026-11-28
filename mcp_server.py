#!/usr/bin/env python
"""WeChatInsight MCP server（stdio）。

把本地群聊存档与报告库暴露成 MCP 工具，供 CowAgent 等 Agent 客户端调用。

用法：
    python mcp_server.py              # MCP stdio 服务（给 Agent 用）
    python mcp_server.py --tools      # 打印工具清单
    python mcp_server.py --selftest   # 对本地库逐个试跑工具（不写报告）

读写边界：只有 generate_report 会向报告库写入一份新报告，其余工具只读。
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import appdb  # noqa: E402
from services import reports  # noqa: E402
from wechat import search  # noqa: E402

SERVER_NAME = "wechatinsight"
SERVER_VERSION = "1.0.1"
PROTOCOL_VERSION = "2024-11-05"

MAX_BODY = 800
MAX_REPORT_CHARS = 20000
KINDS = ("image", "voice", "video", "file", "link", "mp", "mini_program", "music",
         "chat_history", "finder")


# ---------------- helpers ----------------

def _fmt(ts):
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return None


def _day(ts):
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
    except Exception:
        return None


def _trim(text, limit):
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…[已截断]"


def _groups():
    return appdb.query("SELECT id, display_name, chat_type, last_sync_at FROM groups ORDER BY id")


def _resolve_group(value):
    """接受群 id 或群名片段，返回 groups 行。"""
    if value is None or str(value).strip() == "":
        raise ValueError("缺少 group 参数（群 id 或群名片段）")
    text = str(value).strip()
    if text.isdigit():
        row = appdb.query_one("SELECT * FROM groups WHERE id=?", (int(text),))
        if not row:
            raise ValueError(f"找不到群 id={text}，可用 list_groups 查看")
        return row
    rows = appdb.query("SELECT * FROM groups WHERE display_name LIKE ? ORDER BY id",
                       (f"%{text}%",))
    if not rows:
        raise ValueError(f"没有匹配「{text}」的群，可用 list_groups 查看")
    if len(rows) > 1:
        names = "、".join(f'{r["id"]}:{r["display_name"]}' for r in rows[:8])
        raise ValueError(f"「{text}」匹配到多个群：{names}，请用 id 指定")
    return rows[0]


def _parse_day(text):
    """返回 (时间戳, 是否按日期解析)；空值返回 (None, False)。"""
    if text is None or str(text).strip() == "":
        return None, False
    text = str(text).strip()
    if re.fullmatch(r"\d{9,11}", text):
        return int(text), False
    try:
        return int(datetime.strptime(text, "%Y-%m-%d").timestamp()), True
    except ValueError:
        raise ValueError(f"日期格式应为 YYYY-MM-DD：{text}")


def _range(start, end, default_days=7):
    s, _ = _parse_day(start)
    e, end_is_day = _parse_day(end)
    if s is None:
        s = int((datetime.now() - timedelta(days=default_days)).timestamp())
    if e is None:
        e = int(datetime.now().timestamp()) + 86400
    elif end_is_day:
        e += 86400  # 含 end 当天
    return s, e


# ---------------- tools ----------------

def tool_list_groups(args):
    out = []
    for g in _groups():
        agg = appdb.query_one(
            "SELECT COUNT(*) AS n, MIN(create_time) AS a, MAX(create_time) AS b "
            "FROM messages WHERE group_id=?", (g["id"],))
        out.append({
            "id": g["id"],
            "name": g["display_name"],
            "chat_type": g.get("chat_type"),
            "messages": agg["n"] or 0,
            "first_message": _fmt(agg["a"]),
            "last_message": _fmt(agg["b"]),
            "last_sync": _fmt(g.get("last_sync_at")),
        })
    return {"count": len(out), "groups": out}


def _readable_body(row):
    """去掉 49 类消息里的原始 XML / 引用串，只留可读文本或卡片标题。"""
    body = (row.get("body") or "").strip()
    meta = row.get("meta") or {}
    cut = len(body)
    for token in ("<?xml", "<msg>", "<msg ", "[↩"):
        pos = body.find(token)
        if pos != -1:
            cut = min(cut, pos)
    if cut < len(body):
        head = body[:cut].strip().rstrip(":：|").strip()
        if head:
            return head
    if body.startswith(("<?xml", "<msg")):
        title = (meta.get("title") or "").strip()
        label = (meta.get("label") or meta.get("kind") or "").strip()
        url = (meta.get("url") or "").strip()
        if title:
            return f"[{label or '分享'}] {title}" + (f" {url}" if url else "")
        return f"[{label or '非文本消息'}]"
    url = (meta.get("url") or "").strip()
    if url and body.endswith(url):
        body = body[:-len(url)].rstrip(" |·-").strip()
    return body or f"[{meta.get('kind') or '分享'}]"


def _pack_item(r):
    body = _readable_body(r)
    item = {
        "time": r.get("time"),
        "sender": r.get("sender_name"),
        "type": r.get("type"),
        "body": _trim(body, MAX_BODY),
        "truncated": len(body) > MAX_BODY,
        "shard": r.get("shard"),
        "local_id": r.get("local_id"),
    }
    meta = r.get("meta") or {}
    if meta.get("kind"):
        item["kind"] = meta["kind"]
    if meta.get("url"):
        item["link"] = meta["url"]
    return item


def tool_search_messages(args):
    group = _resolve_group(args.get("group"))
    start, end = _range(args.get("start"), args.get("end"))
    limit = min(max(int(args.get("limit") or 50), 1), 200)
    offset = max(int(args.get("offset") or 0), 0)
    kind = args.get("kind") or None
    if kind and kind not in KINDS:
        raise ValueError(f"kind 只支持：{', '.join(KINDS)}")
    order = args.get("order") or "newest"
    if order not in ("newest", "oldest"):
        raise ValueError("order 只支持 newest / oldest")
    res = search.search_messages(
        group["id"], start, end,
        q=(args.get("query") or None),
        sender=(args.get("sender") or None),
        kind=kind, limit=limit, offset=offset,
        desc=(order == "newest"),
    )
    items = [_pack_item(r) for r in res["items"]]
    return {
        "group": {"id": group["id"], "name": group["display_name"]},
        "range": {"start": _fmt(start), "end": _fmt(end)},
        "total": res["total"],
        "returned": len(items),
        "has_more": res["total"] > offset + len(items),
        "items": items,
    }


def tool_get_stats(args):
    group = _resolve_group(args.get("group"))
    days = min(max(int(args.get("days") or 7), 1), 365)
    since = int((datetime.now() - timedelta(days=days)).timestamp())
    total = appdb.query_one(
        "SELECT COUNT(*) AS n, MIN(create_time) AS a, MAX(create_time) AS b "
        "FROM messages WHERE group_id=?", (group["id"],))
    senders = appdb.query(
        "SELECT sender_name AS name, COUNT(*) AS count FROM messages "
        "WHERE group_id=? AND sender_name IS NOT NULL AND sender_name<>'' "
        "GROUP BY sender_name ORDER BY count DESC LIMIT 10", (group["id"],))
    daily = appdb.query(
        "SELECT date(create_time,'unixepoch','localtime') AS day, COUNT(*) AS count "
        "FROM messages WHERE group_id=? AND create_time>=? GROUP BY day ORDER BY day",
        (group["id"], since))
    types = appdb.query(
        "SELECT COALESCE(type,'') AS type, COUNT(*) AS count FROM messages "
        "WHERE group_id=? GROUP BY type ORDER BY count DESC LIMIT 12", (group["id"],))
    topics = []
    for t in appdb.query("SELECT name, keywords_json FROM topics WHERE group_id=? ORDER BY id",
                         (group["id"],)):
        try:
            keywords = json.loads(t.get("keywords_json") or "[]")
        except Exception:
            keywords = []
        topics.append({"name": t["name"], "keywords": keywords})
    return {
        "group": {"id": group["id"], "name": group["display_name"]},
        "messages_total": total["n"] or 0,
        "first_message": _fmt(total["a"]),
        "last_message": _fmt(total["b"]),
        "recent_days": days,
        "daily_counts": daily,
        "top_senders": senders,
        "type_counts": types,
        "topics": topics,
    }


def tool_list_reports(args):
    gid = None
    if args.get("group") not in (None, ""):
        gid = _resolve_group(args.get("group"))["id"]
    period = args.get("period") if args.get("period") in ("day", "week") else None
    limit = min(max(int(args.get("limit") or 10), 1), 50)
    rows = reports.list_reports(args.get("query") or None, gid,
                                limit=limit, period_type=period)
    return {
        "count": len(rows),
        "reports": [{
            "id": r["id"],
            "title": r["title"],
            "group": r.get("group_name"),
            "period_type": r.get("period_type"),
            "period": f'{r.get("period_start")} ~ {r.get("period_end")}',
            "created_at": _fmt(r.get("created_at")),
            "summary": _trim(r.get("summary"), 300),
            "has_markdown": r.get("exists", False),
        } for r in rows],
    }


def tool_get_report(args):
    rid = args.get("id")
    report = None
    if rid not in (None, ""):
        if not str(rid).isdigit():
            raise ValueError("id 必须是报告 id，或改用 group/period 取最新一份")
        report = reports.get_report(int(rid))
    else:
        gid = None
        if args.get("group") not in (None, ""):
            gid = _resolve_group(args.get("group"))["id"]
        period = args.get("period") if args.get("period") in ("day", "week") else None
        rows = reports.list_reports(None, gid, limit=1, period_type=period)
        report = reports.get_report(rows[0]["id"]) if rows else None
    if not report:
        raise ValueError("找不到报告，可先调用 list_reports")
    markdown = ""
    md_path = report.get("md_path") or ""
    if os.path.isfile(md_path):
        with open(md_path, "r", encoding="utf-8", errors="replace") as f:
            markdown = f.read()
    return {
        "id": report["id"],
        "title": report["title"],
        "group": report.get("group_name"),
        "period_type": report.get("period_type"),
        "period": f'{report.get("period_start")} ~ {report.get("period_end")}',
        "created_at": _fmt(report.get("created_at")),
        "llm_used": bool(report.get("llm_used")),
        "summary": _trim(report.get("summary"), 2000),
        "markdown": _trim(markdown, MAX_REPORT_CHARS),
        "markdown_truncated": len(markdown) > MAX_REPORT_CHARS,
    }


def tool_get_context(args):
    group = _resolve_group(args.get("group"))
    shard = args.get("shard")
    local_id = args.get("local_id")
    if not shard or local_id in (None, ""):
        raise ValueError("需要 shard 与 local_id（search_messages 结果里带）")
    if not str(local_id).isdigit():
        raise ValueError("local_id 必须是整数")
    before = min(max(int(args.get("before") or 20), 0), 100)
    after = min(max(int(args.get("after") or 20), 0), 100)
    res = search.context(group["id"], str(shard), int(local_id), before, after)
    if not res["target"]:
        raise ValueError("找不到这条消息，请确认 group / shard / local_id")
    return {
        "group": {"id": group["id"], "name": group["display_name"]},
        "target": _pack_item(res["target"]),
        "before": [_pack_item(r) for r in res["before"]],
        "after": [_pack_item(r) for r in res["after"]],
    }


def tool_generate_report(args):
    group = _resolve_group(args.get("group"))
    period = args.get("period") or "day"
    if period not in ("day", "week"):
        raise ValueError("period 只支持 day / week")
    today0 = int(datetime.now().replace(hour=0, minute=0, second=0,
                                       microsecond=0).timestamp())
    start_ts, _ = _parse_day(args.get("start"))
    end_ts, end_is_day = _parse_day(args.get("end"))
    if end_ts is None:
        end_ts = today0 + 86400  # 默认含今天
    elif end_is_day:
        end_ts += 86400
    if start_ts is None:
        start_ts = end_ts - (86400 if period == "day" else 7 * 86400)
    if end_ts <= start_ts:
        raise ValueError("end 必须晚于 start")
    if end_ts - start_ts > 31 * 86400:
        raise ValueError("区间不要超过 31 天")

    use_llm = args.get("use_llm", True)
    if isinstance(use_llm, str):
        use_llm = use_llm.strip().lower() not in ("0", "false", "no", "off")
    else:
        use_llm = bool(use_llm)
    topic_ids = args.get("topic_ids") or None
    if topic_ids is not None:
        topic_ids = [int(t) for t in topic_ids]

    # 渲染模板依赖 Flask 应用上下文
    from app import app as flask_app
    from services import digest
    with flask_app.app_context():
        saved = digest.generate_report(group["id"], start_ts, end_ts, period,
                                       topic_ids, use_llm, args.get("title") or None)
    rep = reports.get_report(saved["id"]) or {}
    return {
        "id": saved["id"],
        "slug": saved.get("slug"),
        "title": rep.get("title"),
        "group": group["display_name"],
        "period_type": period,
        "range": {"start": _fmt(start_ts), "end": _fmt(end_ts - 1)},
        "llm_used": bool(rep.get("llm_used")),
        "stats": (rep.get("meta") or {}).get("stats") or {},
        "summary": _trim(rep.get("summary"), 800),
        "dir": rep.get("dir_path"),
    }


HANDLERS = {
    "list_groups": tool_list_groups,
    "search_messages": tool_search_messages,
    "get_context": tool_get_context,
    "get_stats": tool_get_stats,
    "list_reports": tool_list_reports,
    "get_report": tool_get_report,
    "generate_report": tool_generate_report,
}

TOOLS = [
    {
        "name": "list_groups",
        "description": "列出已纳管的微信群/私聊，含消息总量、时间范围、最近同步时间。"
                       "不知道群 id 时先调这个。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "search_messages",
        "description": "在指定群的本地聊天记录里检索消息（只读）。支持关键词、日期范围、发送人、"
                       "资源类型筛选，按时间正序返回；用 offset 翻页。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": ["string", "integer"], "description": "群 id 或群名片段"},
                "query": {"type": "string", "description": "正文关键词（包含匹配）"},
                "start": {"type": "string", "description": "起始日期 YYYY-MM-DD，默认近 7 天"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD（含当天）"},
                "sender": {"type": "string", "description": "发送人昵称，精确匹配"},
                "kind": {"type": "string", "enum": list(KINDS), "description": "资源类型筛选"},
                "order": {"type": "string", "enum": ["newest", "oldest"], "default": "newest",
                          "description": "newest=从最近的消息往前取（默认），oldest=按时间正序取"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "required": ["group"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_stats",
        "description": "群聊概况：消息总量、首末消息时间、每日消息量、活跃发言人 Top10、"
                       "消息类型分布、已配置主题。用于判断活跃度或写报告前摸底。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": ["string", "integer"], "description": "群 id 或群名片段"},
                "days": {"type": "integer", "minimum": 1, "maximum": 365, "default": 7,
                         "description": "统计最近多少天的每日分布"},
            },
            "required": ["group"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_reports",
        "description": "查询报告库（日报/周报），可按群、关键词、周期筛选，按生成时间倒序。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": ["string", "integer"], "description": "群 id 或群名片段，省略则查全部"},
                "query": {"type": "string", "description": "标题/摘要关键词"},
                "period": {"type": "string", "enum": ["day", "week"], "description": "报告周期"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_report",
        "description": "取一份报告的完整内容（摘要 + Markdown 正文）。可用 id，"
                       "或用 group/period 取最新一份。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": ["integer", "string"], "description": "报告 id（list_reports 返回）"},
                "group": {"type": ["string", "integer"], "description": "群 id 或群名片段（未给 id 时生效）"},
                "period": {"type": "string", "enum": ["day", "week"], "description": "未给 id 时按周期取最新"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_context",
        "description": "取某条消息的前后文（追问细节、核对原文、看回复链时用）。"
                       "shard 与 local_id 直接取 search_messages 结果里的字段。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": ["string", "integer"], "description": "群 id 或群名片段"},
                "shard": {"type": "string", "description": "消息所在分片（search_messages 返回）"},
                "local_id": {"type": ["integer", "string"], "description": "消息本地 id（search_messages 返回）"},
                "before": {"type": "integer", "minimum": 0, "maximum": 100, "default": 20},
                "after": {"type": "integer", "minimum": 0, "maximum": 100, "default": 20},
            },
            "required": ["group", "shard", "local_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "generate_report",
        "description": "按群和日期区间生成一份日报/周报并写入报告库（唯一会写数据的工具）。"
                       "use_llm=true 会调用大模型，耗时和 token 消耗较高；只想快速出规则版时设 false。"
                       "生成后用 get_report 取全文。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": ["string", "integer"], "description": "群 id 或群名片段"},
                "period": {"type": "string", "enum": ["day", "week"], "default": "day"},
                "start": {"type": "string", "description": "起始日期 YYYY-MM-DD；省略则按周期回溯"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD（含当天），默认今天"},
                "use_llm": {"type": "boolean", "default": True, "description": "是否调用大模型生成"},
                "title": {"type": "string", "description": "自定义报告标题"},
                "topic_ids": {"type": "array", "items": {"type": "integer"},
                              "description": "只统计指定主题 id（可选）"},
            },
            "required": ["group"],
            "additionalProperties": False,
        },
    },
]


# ---------------- MCP stdio ----------------

def _send(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _log(text):
    if os.environ.get("WECHATINSIGHT_MCP_DEBUG") == "1":
        sys.stderr.write(str(text) + "\n")
        sys.stderr.flush()


def _reply(mid, result):
    _send({"jsonrpc": "2.0", "id": mid, "result": result})


def _fail(mid, code, message):
    _send({"jsonrpc": "2.0", "id": mid,
           "error": {"code": code, "message": message}})


def _serve():
    appdb.init_db()
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        if line.lower().startswith(("content-length:", "content-type:")):
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            _fail(None, -32700, "JSON 解析失败")
            continue
        if not isinstance(msg, dict):
            continue
        method = msg.get("method")
        mid = msg.get("id")
        if method is None:
            continue  # 客户端返回的响应，忽略
        if mid is None:
            continue  # 通知（initialized / cancelled 等）无需响应
        try:
            if method == "initialize":
                params = msg.get("params") or {}
                version = params.get("protocolVersion") or PROTOCOL_VERSION
                _reply(mid, {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                })
            elif method == "ping":
                _reply(mid, {})
            elif method == "tools/list":
                _reply(mid, {"tools": TOOLS})
            elif method == "tools/call":
                params = msg.get("params") or {}
                name = params.get("name")
                arguments = params.get("arguments") or {}
                handler = HANDLERS.get(name)
                if not handler:
                    _reply(mid, {"content": [{"type": "text", "text": f"未知工具：{name}"}],
                                 "isError": True})
                    continue
                if not isinstance(arguments, dict):
                    _reply(mid, {"content": [{"type": "text", "text": "arguments 必须是对象"}],
                                 "isError": True})
                    continue
                _log(f"call {name} {arguments}")
                try:
                    data = handler(arguments)
                except Exception as e:
                    _reply(mid, {"content": [{"type": "text", "text": f"错误：{e}"}],
                                 "isError": True})
                    continue
                _reply(mid, {"content": [{"type": "text",
                                          "text": json.dumps(data, ensure_ascii=False, indent=2)}],
                             "isError": False})
            else:
                _fail(mid, -32601, f"不支持的方法：{method}")
        except Exception as e:  # 兜底，避免服务退出
            _log(f"internal error: {e}")
            _fail(mid, -32603, str(e))


def _selftest():
    appdb.init_db()
    groups = _groups()
    print(json.dumps(tool_list_groups({}), ensure_ascii=False, indent=2))
    if not groups:
        print("\n[selftest] 还没有纳管群，跳过其余工具")
        return
    gid = groups[0]["id"]
    for name, args in (
        ("search_messages", {"group": gid, "limit": 2}),
        ("get_stats", {"group": gid, "days": 7}),
        ("list_reports", {"limit": 3}),
        ("get_report", {}),
    ):
        print(f"\n[selftest] {name} ...")
        try:
            out = HANDLERS[name](args)
            print(json.dumps(out, ensure_ascii=False, indent=2)[:1500])
        except Exception as e:
            print(f"失败：{e}")
    # generate_report 会写入报告库，自检不跑
    print("\n[selftest] get_context ...")
    try:
        anchor = tool_search_messages({"group": gid, "limit": 1})["items"][0]
        out = tool_get_context({"group": gid, "shard": anchor["shard"],
                                "local_id": anchor["local_id"], "before": 2, "after": 2})
        print(json.dumps(out, ensure_ascii=False, indent=2)[:1200])
    except Exception as e:
        print(f"失败：{e}")


if __name__ == "__main__":
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    if "--tools" in sys.argv:
        print(json.dumps(TOOLS, ensure_ascii=False, indent=2))
    elif "--selftest" in sys.argv:
        _selftest()
    else:
        _serve()
