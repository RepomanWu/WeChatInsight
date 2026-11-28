"""群聊问答：在本地记录里检索相关消息，再交给大模型作答。

只读；只有问题里明确要求「生成日报/周报/总结」时，才调用 digest.generate_report
写一份新报告并返回链接。
"""
import re
from datetime import datetime, timedelta

from core import appdb
from services import digest, llm, reports
from wechat import search

MAX_QUESTION = 300
MAX_HITS = 40
HIT_BODY = 260
PROMPT_CHARS = 12000

_LIMIT_WORDS = ("聊了些什么", "聊了啥", "有什么", "有没有", "是什么", "为什么", "怎么", "如何",
                "什么", "哪些", "哪个", "谁", "多少", "是否", "大家", "群里", "聊天",
                "请问", "帮我", "帮忙", "麻烦", "看看", "看一下", "查一下", "查查", "说一下",
                "讲讲", "聊聊", "讨论", "提到", "总结一下", "整理一下", "生成", "日报", "周报",
                "总结", "报告", "记录", "内容", "情况", "相关", "关于", "一下", "最近")
_TIME_RE = re.compile(
    r"(?:\d{4}\s*[-/年]\s*)?\d{1,2}\s*[-/月]\s*\d{1,2}\s*日?"
    r"|(?:最近|近|过去)\s*(?:\d+|[一二两三四五六七八九十]+)\s*(?:天|日|周|个?月)"
    r"|今天|今日|昨天|昨日|前天|本周|这周|上周|本月|这个月|上个月|上月|全部|所有")
_STOP_CHARS = "".join(digest._STOP_CHARS)
_ASCII_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_+#./\-]{1,}")
_CJK_RUN = re.compile(r"[\u4e00-\u9fa5]{2,}")
_REPORT_RE = re.compile(
    r"(?:生成|做|出|写|整理|来一?[份个]?)[^。？?]{0,16}(?:日报|周报|总结|报告)"
    r"|(?:总结|汇总)(?:一下)?(?:今天|昨天|本周|这周|上周|最近)")
_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _num(text, default=7):
    text = str(text or "").strip()
    if text.isdigit():
        return int(text)
    if text in _CN_NUM:
        return _CN_NUM[text]
    if text.startswith("十") and len(text) == 2 and text[1] in _CN_NUM:
        return 10 + _CN_NUM[text[1]]
    return default


def resolve_group(value):
    """接受群 id 或群名片段，返回 groups 行。"""
    text = str(value or "").strip()
    if not text:
        raise ValueError("缺少 group 参数（群 id 或群名片段）")
    if text.isdigit():
        row = appdb.query_one("SELECT * FROM groups WHERE id=?", (int(text),))
        if not row:
            raise ValueError(f"找不到群 id={text}")
        return row
    rows = appdb.query("SELECT * FROM groups WHERE display_name LIKE ? ORDER BY id", (f"%{text}%",))
    if not rows:
        raise ValueError(f"没有匹配「{text}」的群")
    if len(rows) > 1:
        names = "、".join(f'{r["id"]}:{r["display_name"]}' for r in rows[:6])
        raise ValueError(f"「{text}」匹配到多个群：{names}，请用 id 指定")
    return rows[0]


def parse_range(question, now=None):
    """从问题里解析时间范围，返回 (start_ts, end_ts, label)；start 为 None 表示全部。"""
    now = now or datetime.now()
    t0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    q = question or ""
    end = int(now.timestamp()) + 60

    if re.search(r"全部|所有|一直以来|从头", q):
        return None, end, "全部"

    m = re.search(r"(?:(\d{4})\s*[-/年]\s*)?(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*日?", q)
    if m:
        year = int(m.group(1)) if m.group(1) else now.year
        try:
            day = datetime(year, int(m.group(2)), int(m.group(3)))
        except ValueError:
            day = None
        if day:
            return int(day.timestamp()), int((day + timedelta(days=1)).timestamp()), day.strftime("%Y-%m-%d")

    m = re.search(r"(?:最近|近|过去)\s*(\d+|[一二两三四五六七八九十]+)\s*(天|日|周|个?月)", q)
    if m:
        n = max(_num(m.group(1)), 1)
        unit = m.group(2)
        if unit in ("天", "日"):
            start = t0 - timedelta(days=n - 1)
            label = f"最近 {n} 天"
        elif unit == "周":
            start = t0 - timedelta(days=n * 7 - 1)
            label = f"最近 {n} 周"
        else:
            start = t0 - timedelta(days=n * 30 - 1)
            label = f"最近 {n} 个月"
        return int(start.timestamp()), end, label

    if re.search(r"今天|今日", q):
        return int(t0.timestamp()), end, "今天"
    if re.search(r"昨天|昨日", q):
        return int((t0 - timedelta(days=1)).timestamp()), int(t0.timestamp()), "昨天"
    if "前天" in q:
        return int((t0 - timedelta(days=2)).timestamp()), int((t0 - timedelta(days=1)).timestamp()), "前天"
    if "上周" in q:
        monday = t0 - timedelta(days=t0.weekday())
        start = monday - timedelta(days=7)
        return int(start.timestamp()), int(monday.timestamp()), "上周"
    if re.search(r"本周|这周", q):
        monday = t0 - timedelta(days=t0.weekday())
        return int(monday.timestamp()), end, "本周"
    if re.search(r"上个月|上月", q):
        first = t0.replace(day=1)
        start = (first - timedelta(days=1)).replace(day=1)
        return int(start.timestamp()), int(first.timestamp()), "上个月"
    if re.search(r"本月|这个月", q):
        return int(t0.replace(day=1).timestamp()), end, "本月"

    return int((t0 - timedelta(days=6)).timestamp()), end, "近 7 天"


def keywords(question):
    """从问题里提取检索词（ASCII 词 + 中文片段），去掉时间词、疑问词和意图词。"""
    text = _TIME_RE.sub(" ", question or "")
    for w in _LIMIT_WORDS:
        text = text.replace(w, " ")
    text = re.sub(r"[？?！!，。、；;：:\s\"'“”‘’（）()]+", " ", text)

    out, seen = [], set()
    for w in _ASCII_WORD.findall(text):
        k = w.lower()
        if k not in seen:
            seen.add(k)
            out.append(w)
    for run in _CJK_RUN.findall(text):
        for part in re.split("[" + re.escape(_STOP_CHARS) + "]", run):
            if len(part) < 2 or part in digest._STOPWORDS:
                continue
            if part not in seen:
                seen.add(part)
                out.append(part)
    return out[:6]


def _where(gid, start, end, kws=None):
    where, args = [], []
    if gid:
        where.append("group_id=?")
        args.append(gid)
    if start:
        where.append("create_time >= ?")
        args.append(int(start))
    if end:
        where.append("create_time < ?")
        args.append(int(end))
    if kws:
        where.append("(" + " OR ".join(["body LIKE ?"] * len(kws)) + ")")
        args.extend([f"%{k}%" for k in kws])
    return (" AND ".join(where) or "1=1"), args


def _stats(gid, start, end):
    clause, args = _where(gid, start, end)
    total = appdb.query_one(f"SELECT COUNT(*) AS n FROM messages WHERE {clause}", args)["n"]
    senders = appdb.query(
        f"SELECT sender_name AS name, COUNT(*) AS n FROM messages WHERE {clause} "
        "AND sender_name IS NOT NULL AND sender_name<>'' "
        "GROUP BY sender_name ORDER BY n DESC LIMIT 5", args)
    if gid:
        topics = appdb.query("SELECT name FROM topics WHERE group_id=? ORDER BY id", (gid,))
    else:
        topics = appdb.query("SELECT name FROM topics ORDER BY id LIMIT 12")
    return {"messages": total, "senders": senders, "topics": [t["name"] for t in topics]}


def _search(gid, start, end, kws, limit=MAX_HITS):
    clause, args = _where(gid, start, end, kws)
    rows = appdb.query(
        f"SELECT * FROM messages WHERE {clause} ORDER BY create_time DESC, id DESC LIMIT ?",
        args + [int(limit)])
    rows.reverse()
    return [search.enrich(r) for r in rows]


def _pack(row, names=None):
    meta = row.get("meta") or {}
    body = (row.get("body") or "").strip()
    gid = row.get("group_id")
    return {
        "time": row.get("time"),
        "sender": row.get("sender_name") or "未知",
        "body": body if len(body) <= HIT_BODY else body[:HIT_BODY] + "…",
        "shard": row.get("shard"),
        "local_id": row.get("local_id"),
        "kind": meta.get("kind"),
        "link": meta.get("url"),
        "group_id": gid,
        "group": (names or {}).get(gid, ""),
    }


def _rule_answer(group_name, label, kws, stats, hits):
    head = f"「{group_name}」{label}共 {stats['messages']} 条消息"
    if stats["senders"]:
        head += "，" + "、".join(f'{s["name"]}({s["n"]})' for s in stats["senders"][:3]) + " 发言最多"
    lines = [head + "。"]
    if kws:
        lines.append(f"按关键词「{'、'.join(kws)}」命中 {len(hits)} 条相关消息。")
    if hits:
        lines.append("")
        for h in hits[-10:]:
            lines.append(f"- {h['time'][5:16]} {h['sender']}：{h['body'][:90]}")
    elif stats["messages"]:
        lines.append("没有命中具体关键词，可以换个说法，或打开「会话与查询」按日期浏览。")
    else:
        lines.append("该时间段内没有入库消息。")
    return "\n".join(lines)


def answer(group, question, use_llm=True, allow_report=True):
    """回答一个关于群聊的问题；group 为空表示全部会话。返回结构化结果。"""
    if isinstance(group, str) and group.strip().lower() in ("", "all", "*", "全部", "全部会话"):
        group = None
    if group and not isinstance(group, dict):
        group = resolve_group(group)
    gid = int(group["id"]) if group else None
    question = (question or "").strip()
    if not question:
        raise ValueError("问题不能为空")
    question = question[:MAX_QUESTION]

    start, end, label = parse_range(question)
    kws = keywords(question)
    hits = _search(gid, start, end, kws) if kws else []
    fallback = False
    if not hits:
        hits = _search(gid, start, end, None, 20)
        fallback = True

    stats = _stats(gid, start, end)
    names = None
    if gid is None:
        names = {g["id"]: g["display_name"] for g in
                 appdb.query("SELECT id, display_name FROM groups")}
    packed = [_pack(h, names) for h in hits]
    group_name = (group.get("display_name") if group else None) or "全部会话"

    llm_text = ""
    if use_llm and llm.available() and stats["messages"]:
        lines = [
            f"群聊：{group_name}",
            f"时间范围：{label}",
            f"统计：{stats['messages']} 条消息，{len(stats['senders'])} 位活跃发言人",
            f"已配置主题：{'、'.join(stats['topics']) or '无'}",
        ]
        if kws:
            lines.append(f"检索词：{'、'.join(kws)}" + ("（未命中，以下为该时段最近消息）" if fallback else ""))
        lines.append("相关消息：")
        for h in packed:
            lines.append(f"[{h['time']}] {h['sender']}：{h['body']}")
        material = "\n".join(lines)[:PROMPT_CHARS]
        system = ("你是微信群聊记录问答助手。只依据用户给出的群聊资料作答，中文、结论先行、分点简洁；"
                  "资料里没有的直接说没有，不要编造。引用消息时标注时间和发言人。")
        llm_text = llm.ask(system, f"{material}\n\n问题：{question}")

    reply = llm_text or _rule_answer(group_name, label, kws, stats, packed)

    report = None
    if gid and allow_report and _REPORT_RE.search(question):
        period = "week" if ("周报" in question or (end - (start or end)) >= 3 * 86400) else "day"
        rep_start = start
        if rep_start is None:
            first = appdb.query_one("SELECT MIN(create_time) AS t FROM messages WHERE group_id=?", (gid,))
            rep_start = int(first["t"] or (end - 7 * 86400))
        try:
            saved = digest.generate_report(gid, rep_start, end, period, None,
                                           use_llm and llm.available(), None)
            meta = reports.get_report(saved["id"]) or {}
            report = {"id": saved["id"], "title": meta.get("title") or "",
                      "url": f"/reports/{saved['id']}"}
            reply += f"\n\n已生成{'周报' if period == 'week' else '日报'}：{report['title']}（打开链接查看）"
        except Exception as e:
            reply += f"\n\n报告生成失败：{e}"
    elif not gid and allow_report and _REPORT_RE.search(question):
        reply += "\n\n（全部会话模式下暂不直接生成报告，请选择具体会话后再生成）"

    return {
        "group": {"id": gid, "name": group_name},
        "question": question,
        "range": {"start": start, "end": end, "label": label},
        "keywords": kws,
        "stats": stats,
        "hits": packed[:30],
        "fallback": fallback,
        "answer": reply,
        "llm_used": bool(llm_text),
        "report": report,
    }
