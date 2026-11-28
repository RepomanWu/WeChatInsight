import json
import re
from collections import Counter
from datetime import datetime, timedelta

from flask import render_template

from core import appdb
from services import llm, reports
from wechat import search

URL_RE = re.compile(r"https?://[^\s\)\]>，。；]+")
QUESTION_WORDS = ("?", "？", "吗", "怎么", "如何", "为什么", "有没有", "求助", "请问", "求推荐", "哪家", "哪个")
TYPE_LABELS = {"1": "文本", "3": "图片", "43": "视频", "49": "分享/文件", "34": "语音", "47": "表情", "10000": "系统", "10002": "系统"}
PERIOD_LABELS = {"day": "日报", "week": "周报", "month": "月报"}
PERIOD_UNITS = {"day": "天", "week": "周", "month": "月"}

# 技术类关注维度：总结默认围绕这些方向提炼，而不是平铺所有闲聊
TECH_TOPICS = [
    ("AI/大模型", ("AI", "大模型", "LLM", "ChatGPT", "GPT", "Claude", "DeepSeek", "智能体", "Agent")),
    ("GitHub/开源", ("GitHub", "开源", "commit", "源码", "Gitee", "Issue")),
    ("FFmpeg/音视频", ("FFmpeg", "编解码", "H.264", "H.265", "HEVC", "转码", "码率")),
    ("美国/国际时事", ("美国", "美联储", "关税", "俄乌", "中东", "以色列", "欧盟", "制裁")),
    ("能源/电力", ("能源", "电力", "光伏", "储能", "电池", "石油", "天然气", "核电")),
    ("股票/投资", ("股票", "股市", "A股", "美股", "港股", "基金", "财报", "估值", "涨停")),
    ("财务/理财", ("财务", "理财", "记账", "发票", "报销", "个税", "房贷", "利率")),
    ("技能/成长", ("技能", "学习", "效率", "教程", "面试", "简历", "副业")),
    ("新鲜事物", ("新品", "发布", "上线", "内测", "公测", "新版本", "新功能", "新产品")),
]

_ASCII_KW = re.compile(r"^[A-Za-z0-9 .+#\-/_]+$")
_ASCII_ALNUM = set("abcdefghijklmnopqrstuvwxyz0123456789")

_KW_TECH = {}
for _i, (_name, _kws) in enumerate(TECH_TOPICS):
    for _k in _kws:
        _KW_TECH.setdefault(_k.lower(), _i)

_ASCII_KWS = tuple((k, i) for k, i in _KW_TECH.items() if _ASCII_KW.match(k))
_CJK_KWS = tuple((k, i) for k, i in _KW_TECH.items() if not _ASCII_KW.match(k))
_TECH_NAMES = [name for name, _ in TECH_TOPICS]


def _tech_hits(low):
    """逐词子串匹配；ASCII 词做左右边界校验避免误判。

    注意：首字符集合预过滤实测无效（关键词首字母几乎都是常见字母，命中率接近 100%），故不加。
    """
    hits = set()
    for kw, idx in _CJK_KWS:
        if kw in low:
            hits.add(idx)
    for kw, idx in _ASCII_KWS:
        size = len(kw)
        pos = low.find(kw)
        while pos >= 0:
            end = pos + size
            if not ((pos and low[pos - 1] in _ASCII_ALNUM) or (end < len(low) and low[end] in _ASCII_ALNUM)):
                hits.add(idx)
                break
            pos = low.find(kw, pos + 1)
    return hits


# 提问词预编译成一个正则，一次扫描替代逐词 any()
_Q_RE = re.compile("|".join(re.escape(w) for w in QUESTION_WORDS))


MEDIA_KIND_LABELS = {
    "mp": "公众号", "link": "链接", "mini_program": "小程序", "music": "音乐", "file": "文件",
    "image": "图片", "video": "视频", "voice": "语音", "chat_history": "聊天记录",
    "finder": "视频号", "location": "位置", "other": "分享",
}
_MEDIA_ORDER = ["mp", "link", "mini_program", "file", "music", "image", "video", "voice", "chat_history", "finder", "location", "other"]
_MEDIA_CAP = {"day": 12, "week": 18, "month": 24}

_CJK_RE = re.compile(r"[\u4e00-\u9fa5]{2,}")
_STOPWORDS = set("""
我们 你们 他们 她们 这个 那个 什么 就是 可以 没有 自己 现在 然后 觉得 还是 一个 不是 但是 因为 所以 如果 真的 这么 那么
怎么 知道 时候 已经 需要 可能 大家 今天 明天 昨天 哈哈 呵呵 这样 一样 多少 东西 问题 直接 比较 其实 有点 感觉 看到
用户 支持 谢谢 收到 好的 起来 出来 应该 一下 一点 一直 这种 那种 还有 也是 都是 只要 只有 不过 而且 或者 虽然
事情 时间 地方 工作 公司 朋友 孩子 老婆 老公 手机 电脑 微信 图片 视频 文件 链接 消息 群里 发言 两个 三个 第一 第二 最后
""".split())
_STOP_CHARS = set("的了是在我你他她它也就不是有和吗呢吧啊哦嗯还都要会说去来上下一这那很太又再才只把被给让得地着过个们之与而其以为而于对从向到")


def _cjk_bigrams(text):
    for run in _CJK_RE.findall(text):
        for i in range(len(run) - 1):
            yield run[i:i + 2]


_DAY_KEY_CACHE = {}


def _bucket_key(day_key, period_type):
    """按「YYYY-MM-DD」日期键（由 SQLite 预算）取所属周期的 (key, label)。

    同一区间内 day_key 只有几十到上百个不同值，缓存后 datetime 解析次数从「每条消息一次」
    降到「每天一次」。period_type 也进缓存键，避免日报/周报/月报互相污染。
    """
    ck = (day_key, period_type)
    hit = _DAY_KEY_CACHE.get(ck)
    if hit is not None:
        return hit
    dt = datetime.strptime(day_key, "%Y-%m-%d")
    if period_type == "month":
        value = (dt.strftime("%Y-%m"), dt.strftime("%Y年%m月"))
    elif period_type == "day":
        value = (dt.strftime("%Y-%m-%d"), dt.strftime("%m-%d"))
    else:
        iso = dt.isocalendar()
        monday = dt - timedelta(days=dt.weekday())
        sunday = monday + timedelta(days=6)
        value = (monday.strftime("%Y-%m-%d"), f"{monday.strftime('%m-%d')}~{sunday.strftime('%m-%d')}")
    _DAY_KEY_CACHE[ck] = value
    return value


def _meta(row):
    """解析 meta_json（纯函数，不往 Row 里写缓存；Row 不可变）。"""
    try:
        return json.loads(row["meta_json"]) if row["meta_json"] else {}
    except Exception:
        return {}


def _media_kind(typ, meta, body):
    """把消息归到可展示的资源类型：公众号/链接/小程序/音乐/文件/图片/视频/语音/聊天记录…"""
    if typ == "3":
        return "image"
    if typ == "34":
        return "voice"
    if typ == "43":
        return "video"
    if typ != "49":
        return None
    kind = (meta.get("kind") or "").lower()
    if kind in ("link", "text_share", "forwarded", "group_notice", "payment", "red_packet"):
        return "mp" if "mp.weixin.qq.com" in (meta.get("url") or body or "") else "link"
    if kind == "image_share":
        return "image"
    if kind == "video_link":
        return "video"
    if kind in ("finder", "finder_live"):
        return "finder"
    if kind == "chat_history":
        return "chat_history"
    if kind == "mini_program":
        return "mini_program"
    if kind == "music":
        return "music"
    if kind == "file":
        return "file"
    if kind == "live_location":
        return "location"
    if kind == "quote":
        return None
    return "other"


def _media_item(row, meta, kind):
    meta = meta or {}
    body = (row["body"] or "").strip()
    title = (meta.get("title") or "").strip()
    if not title:
        if kind == "file":
            title = (meta.get("file_name") or body or "[文件]").strip()
        elif kind == "image":
            title = "[图片]"
        elif kind == "video":
            title = "[视频]"
        elif kind == "voice":
            title = "[语音]"
        else:
            title = body
    return {
        "time": search.ts_str(row["create_time"]), "ts": int(row["create_time"]),
        "sender": row["sender_name"] or "未知", "kind": kind,
        "label": MEDIA_KIND_LABELS.get(kind, "分享"),
        "title": (title or "")[:140],
        "desc": (meta.get("description") or "")[:180],
        "url": (meta.get("url") or "")[:500],
        "thumb": (meta.get("thumb_url") or "")[:500],
        "size": int(meta.get("file_size") or 0),
        "shard": row["shard"], "local_id": row["local_id"],
    }


def _bucket_sample(row, body):
    return {
        "time": search.ts_str(row["create_time"]), "sender": row["sender_name"] or "未知",
        "body": (body or "")[:220], "shard": row["shard"], "local_id": row["local_id"],
    }


def build_digest(group_id, start_ts, end_ts, period_type="week", topic_ids=None, use_llm=True):
    group = appdb.query_one("SELECT * FROM groups WHERE id=?", (group_id,))
    if not group:
        raise ValueError("群组不存在")
    if period_type not in PERIOD_UNITS:
        period_type = "week"
    # 只取需要的列，并让 SQLite 预算好本地日期键；Python 端按 day_key 查缓存算周期，
    # 避免 10 万+ 行逐行 datetime.fromtimestamp（实测 15.5 万行 1.6s → 几十 ms）。
    # iter_rows 直接返回 Row 游标，省掉逐行 dict 构造。
    rows = appdb.iter_rows(
        "SELECT id, shard, local_id, create_time, sender_name, type, body, meta_json, "
        "date(create_time, 'unixepoch', 'localtime') AS day_key, "
        "CAST(strftime('%H', create_time, 'unixepoch', 'localtime') AS INTEGER) AS hour "
        "FROM messages WHERE group_id=? AND create_time>=? AND create_time<? ORDER BY create_time ASC",
        (group_id, int(start_ts), int(end_ts)),
    )
    total = 0
    senders = Counter()
    types = Counter()
    hours = Counter()

    topic_rows = []
    for t in appdb.query("SELECT * FROM topics WHERE group_id=? ORDER BY id", (group_id,)):
        if topic_ids and t["id"] not in topic_ids:
            continue
        kws = json.loads(t["keywords_json"])
        # 每个主题的关键词预编译成一个正则，一次扫描替代逐词 any()
        topic_rows.append((t, kws, re.compile("|".join(re.escape(k) for k in kws)) if kws else None))

    focus_rows = appdb.query("SELECT * FROM focus_senders WHERE group_id=? ORDER BY id", (group_id,))
    focus_names = {r["sender_name"] for r in focus_rows}

    # 全区间聚合（技术焦点 / 关注人 / 资源 / 提问 / 链接）；样例先存原始行，最后统一格式化
    tech_total = Counter()
    tech_examples = {}
    focus_total = Counter()
    focus_words = {}
    focus_samples = {}
    media_total = Counter()
    media_global = {}
    links = Counter()
    questions = []
    seen_questions = set()
    topic_stats = {t["id"]: {"count": 0, "examples": [], "seen": set()} for t, _, _ in topic_rows}

    # 把整段聊天记录按 天 / 周 / 月 切分，逐周期汇总主题、技术与资源
    buckets = {}
    media_cap = _MEDIA_CAP.get(period_type, 18)
    # 关键词统计每周期最多采样这么多条文本；超过后 bigram 计数已足够稳定，省掉后续切分开销
    _WORD_CAP = 4000
    for r in rows:
        total += 1
        ct = r["create_time"]
        hours[r["hour"]] += 1
        typ = r["type"]
        sender = r["sender_name"] or "未知"
        senders[sender] += 1
        types[TYPE_LABELS.get(typ, typ or "其他")] += 1
        key, label = _bucket_key(r["day_key"], period_type)
        b = buckets.get(key)
        if b is None:
            b = buckets[key] = {
                "key": key, "label": label, "count": 0,
                "start_ts": ct, "end_ts": ct,
                "_senders": Counter(), "_topics": Counter(), "_words": Counter(), "_tech": Counter(),
                "_questions_raw": [], "_qcount": 0, "_samples_raw": [], "_links": 0,
                "_media_raw": [], "_media_count": Counter(),
                "_focus": Counter(), "_focus_raw": [], "_wc": 0,
            }
        b["count"] += 1
        if ct < b["start_ts"]:
            b["start_ts"] = ct
        if ct > b["end_ts"]:
            b["end_ts"] = ct
        b["_senders"][sender] += 1
        body = (r["body"] or "").strip()

        meta = None
        kind = None
        if typ == "3":
            kind = "image"
        elif typ == "34":
            kind = "voice"
        elif typ == "43":
            kind = "video"
        elif typ == "49":
            meta = _meta(r)
            kind = _media_kind(typ, meta, body)
        if kind:
            b["_media_count"][kind] += 1
            raw = b["_media_raw"]
            raw.append((r, meta, kind))
            if len(raw) > media_cap:
                del raw[:-media_cap]
            media_total[kind] += 1
            glist = media_global.setdefault(kind, [])
            if len(glist) < 40:
                glist.append((r, meta, kind))

        # 只有文本(1)与分享(49)的 body 含真实内容；图片/语音/视频/表情/系统的 body 都是占位符，
        # 对它们跑关键词/提问/链接匹配是纯浪费，直接跳过（约省 30% 文本处理量）。
        if body and (typ == "1" or typ == "49"):
            for t, keywords, kre in topic_rows:
                if kre is not None and kre.search(body):
                    b["_topics"][t["name"]] += 1
                    st = topic_stats[t["id"]]
                    st["count"] += 1
                    fingerprint = body[:30]
                    if len(st["examples"]) < 6 and fingerprint not in st["seen"]:
                        st["seen"].add(fingerprint)
                        st["examples"].append((r, body[:220]))
            low = body.lower()
            for i in _tech_hits(low):
                name = _TECH_NAMES[i]
                b["_tech"][name] += 1
                tech_total[name] += 1
                ex = tech_examples.setdefault(name, [])
                if len(ex) < 3:
                    ex.append((r, body[:220]))
            if typ == "1" and len(body) <= 500 and b["_wc"] < _WORD_CAP:
                b["_wc"] += 1
                b["_words"].update(_cjk_bigrams(body))
            # 只有含 http 的才跑 URL 正则，省掉绝大多数文本的 findall
            if "http" in body:
                for u in URL_RE.findall(body):
                    u = u.rstrip(".,;)]")
                    b["_links"] += 1
                    links[u] += 1
            if _Q_RE.search(body):
                b["_qcount"] += 1
                if len(b["_questions_raw"]) < 3:
                    b["_questions_raw"].append((r, body[:240]))
                fingerprint = body[:40]
                if fingerprint not in seen_questions:
                    seen_questions.add(fingerprint)
                    questions.append((r, body[:240]))
                    del questions[:-40]
            if typ == "1" and len(body) >= 6:
                sr = b["_samples_raw"]
                sr.append((r, body))
                if len(sr) > 6:
                    del sr[:-6]

        if sender in focus_names:
            b["_focus"][sender] += 1
            focus_total[sender] += 1
            fr = b["_focus_raw"]
            fr.append((sender, r, body or "[非文本消息]"))
            if len(fr) > 14:
                del fr[:-14]
            focus_words.setdefault(sender, Counter()).update(_cjk_bigrams(body))
            samples = focus_samples.setdefault(sender, [])
            if len(samples) < 10:
                samples.append((r, body or "[非文本消息]"))

    if total == 0:
        raise ValueError("该区间内没有消息，无法生成报告")

    bucket_list = []
    # 时间倒序：最近的周期排在最前
    for key in sorted(buckets, reverse=True):
        b = buckets[key]
        top_s = [{"name": n, "count": c} for n, c in b["_senders"].most_common(3)]
        top_t = [{"name": n, "count": c} for n, c in b["_topics"].most_common(6)]
        tech = [{"name": n, "count": c} for n, c in b["_tech"].most_common(6)]
        keywords = []
        for w, c in b["_words"].most_common(300):
            if c < 4 or w in _STOPWORDS or any(ch in _STOP_CHARS for ch in w):
                continue
            keywords.append(w)
            if len(keywords) >= 6:
                break
        media_counts = [{"kind": k, "label": MEDIA_KIND_LABELS.get(k, k), "count": c}
                        for k, c in sorted(b["_media_count"].items(), key=lambda x: -x[1])]
        media = [_media_item(r, meta, kind) for r, meta, kind in b["_media_raw"]]
        focus = [{
            "name": n, "count": c,
            "samples": [_bucket_sample(r, body) for s, r, body in b["_focus_raw"] if s == n][-2:],
        } for n, c in b["_focus"].most_common(4)]
        topic_text = "、".join(f"{x['name']}({x['count']})" for x in top_t)
        if not topic_text:
            topic_text = "、".join(keywords) or "未命中主题"
        summary = f"{b['label']}：{b['count']} 条消息，{len(b['_senders'])} 人发言；活跃成员 {'、'.join(x['name'] for x in top_s) or '—'}；"
        if tech:
            summary += "技术焦点 " + "、".join(f"{x['name']}({x['count']})" for x in tech[:4]) + "；"
        summary += f"主题 {topic_text}；"
        if media_counts:
            summary += "分享 " + "、".join(f"{x['label']}{x['count']}" for x in media_counts[:6]) + "；"
        if focus:
            summary += "关注人 " + "、".join(f"{x['name']}({x['count']})" for x in focus) + "；"
        summary += f"提问 {b['_qcount']} 条。"
        search_text = " ".join([
            b["label"], summary, " ".join(keywords),
            " ".join(x["name"] for x in top_s),
            " ".join(m["title"] for m in media),
        ])
        bucket_list.append({
            "key": key, "label": b["label"], "count": b["count"],
            "time_range": f"{search.ts_str(b['start_ts'])} ~ {search.ts_str(b['end_ts'])}",
            "sender_count": len(b["_senders"]), "top_senders": top_s,
            "topics": top_t, "keywords": keywords, "tech": tech,
            "questions": [_bucket_sample(r, body) for r, body in b["_questions_raw"]],
            "samples": [_bucket_sample(r, body) for r, body in b["_samples_raw"]],
            "focus": focus, "media": media, "media_counts": media_counts,
            "files": b["_media_count"].get("file", 0), "links": b["_links"],
            "search_text": search_text, "summary": summary,
        })

    questions = [_bucket_sample(r, body) for r, body in questions]

    # 周期数量可控时，用 LLM 逐个周期提炼“聊了什么”；各周期互不依赖，并发跑
    if use_llm and llm.available() and len(bucket_list) <= 15:
        from concurrent.futures import ThreadPoolExecutor
        def _one(b):
            return b, llm.summarize({
                "group": group["display_name"], "period": b["label"], "range": b["time_range"],
                "total": b["count"], "top_senders": b["top_senders"], "topics": b["topics"],
                "tech_focus": b["tech"], "keywords": b["keywords"], "questions": b["questions"],
                "resources": [f"{m['label']}：{m['title']}" for m in b["media"][:10]],
                "focus_senders": b["focus"], "samples": b["samples"],
            })
        with ThreadPoolExecutor(max_workers=4) as ex:
            for b, text in ex.map(_one, bucket_list):
                if text:
                    b["summary"] = text

    topics = []
    for t, _keywords, _kre in topic_rows:
        st = topic_stats[t["id"]]
        topics.append({"id": t["id"], "name": t["name"], "count": st["count"],
                       "examples": [_bucket_sample(r, body) for r, body in st["examples"]]})

    files = [m for m in (_media_item(*x) for x in media_global.get("file", [])) if m["title"]][:120]
    link_list = [{"url": u, "count": n} for u, n in links.most_common(60)]

    tech_list = [{"name": name, "count": count,
                  "examples": [_bucket_sample(r, body) for r, body in tech_examples.get(name, [])]}
                 for name, count in tech_total.most_common()]

    focus_list = []
    for name, count in focus_total.most_common():
        words = []
        for w, c in focus_words.get(name, Counter()).most_common(200):
            if c < 2 or w in _STOPWORDS or any(ch in _STOP_CHARS for ch in w):
                continue
            words.append(w)
            if len(words) >= 6:
                break
        focus_list.append({"name": name, "count": count, "keywords": words,
                           "samples": [_bucket_sample(r, body) for r, body in focus_samples.get(name, [])]})

    media_groups = []
    for kind in _MEDIA_ORDER:
        if not media_total.get(kind):
            continue
        media_groups.append({
            "kind": kind, "label": MEDIA_KIND_LABELS.get(kind, kind),
            "count": media_total[kind],
            "items": [_media_item(*x) for x in media_global.get(kind, [])],
        })

    top_senders = [{"name": n, "count": c, "pct": round(c * 100 / total, 1) if total else 0} for n, c in senders.most_common(15)]
    type_list = [{"name": n, "count": c} for n, c in types.most_common()]
    hour_list = [{"hour": h, "count": hours.get(h, 0)} for h in range(24)]
    start_label = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d")
    # end_ts 可能是「次日 0 点」（旧语义）或「当天 23:59:59」（新分段控件），
    # 回退 1 秒保证落在区间内，两种语义都能得到正确的最后一天。
    end_label = datetime.fromtimestamp(end_ts - 1).strftime("%Y-%m-%d")

    topic_text = "、".join(f"{t['name']}({t['count']})" for t in topics if t["count"]) or "未设置主题"
    tech_text = "、".join(f"{t['name']}({t['count']})" for t in tech_list[:6]) or "无明显技术热点"
    rule_summary = (
        f"{start_label} 至 {end_label}，{group['display_name']} 共 {total} 条消息，{len(senders)} 人发言。"
        f"技术焦点：{tech_text}。主题命中：{topic_text}。"
        f"提问 {len(questions)} 条，资源 {sum(media_total.values())} 个（含链接/公众号/文件/图片等）。"
    )

    llm_text = ""
    if use_llm and total:
        samples = []
        for t in tech_list[:4]:
            samples.extend(t["examples"][:2])
        for t in topics:
            samples.extend(t["examples"][:2])
        if not samples:
            samples = [_bucket_sample(r, r["body"]) for r in rows[-30:]]
        llm_text = llm.summarize({
            "group": group["display_name"], "range": f"{start_label} ~ {end_label}",
            "total": total, "top_senders": top_senders[:10], "tech_focus": tech_list[:6],
            "topics": topics, "focus_senders": focus_list,
            "questions": questions[-15:], "files": [f["title"] for f in files[:20]],
            "resources": [f"{g['label']}×{g['count']}" for g in media_groups],
            "samples": samples[:20],
        })

    data = {
        "group": group, "start_ts": start_ts, "end_ts": end_ts, "period_type": period_type,
        "period_label": PERIOD_LABELS.get(period_type, "周报"),
        "bucket_unit": PERIOD_UNITS.get(period_type, "周"),
        "start_label": start_label, "end_label": end_label, "total": total,
        "sender_count": len(senders), "top_senders": top_senders, "types": type_list,
        "buckets": bucket_list, "buckets_asc": list(reversed(bucket_list)),
        "hours": hour_list, "topics": topics, "questions": questions,
        "links": link_list, "files": files, "rule_summary": rule_summary,
        "tech": tech_list, "tech_text": tech_text,
        "focus": focus_list, "focus_names": [f["name"] for f in focus_list],
        "media_groups": media_groups, "media_total": sum(media_total.values()),
        "llm_text": llm_text, "llm_used": 1 if llm_text else 0,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    return data


def generate_report(group_id, start_ts, end_ts, period_type="week", topic_ids=None, use_llm=True, title=None):
    data = build_digest(group_id, start_ts, end_ts, period_type, topic_ids, use_llm)
    if title:
        data["title"] = title
    else:
        data["title"] = f"{data['group']['display_name']} · {data['start_label']} 至 {data['end_label']} · {data['period_label']}"
    html = render_template("report.html", d=data)
    md = _markdown(data)
    source = []
    for t in data["topics"]:
        for e in t["examples"]:
            source.append({"type": "topic", "topic": t["name"], **e})
    for t in data["tech"]:
        for e in t["examples"]:
            source.append({"type": "tech", "topic": t["name"], **e})
    for f in data["focus"]:
        for e in f["samples"]:
            source.append({"type": "focus", "topic": f["name"], **e})
    for q in data["questions"]:
        source.append({"type": "question", **q})
    for g in data["media_groups"]:
        for m in g["items"]:
            source.append({"type": "media", **m})
    saved = reports.save(data, html, md, source)
    # 调度器推送需要的摘要字段随结果一起返回，避免再读一遍整份 meta.json（可达数 MB）
    saved["brief"] = {
        "title": data["title"], "total": data["total"], "sender_count": data["sender_count"],
        "tech_text": data["tech_text"], "summary": data["llm_text"] or data["rule_summary"],
    }
    return saved


def _media_md(items, limit=12):
    lines = []
    for m in items[:limit]:
        line = f"- [{m['label']}] {m['time']} {m['sender']}：{m['title']}"
        if m["url"]:
            line += f" {m['url']}"
        lines.append(line)
    return lines


def _markdown(d):
    lines = [f"# {d['title']}", "", f"- 群：{d['group']['display_name']}", f"- 区间：{d['start_label']} ~ {d['end_label']}",
             f"- 消息：{d['total']} 条，{d['sender_count']} 人发言",
             f"- 技术焦点：{d['tech_text']}", "", "## 摘要", "", d["llm_text"] or d["rule_summary"], ""]
    lines += ["## 分时段消息量", ""]
    lines += [f"- {b['label']}：{b['count']}" for b in d["buckets_asc"]]
    lines += ["", f"## 按{d['bucket_unit']}汇总的聊天主题内容（时间倒序）", ""]
    for b in d["buckets"]:
        lines += [f"### {b['label']}（{b['count']} 条 · {b['time_range']}）", "", b["summary"], ""]
        if b["tech"]:
            lines += ["技术焦点：" + "、".join(f"{t['name']}({t['count']})" for t in b["tech"]), ""]
        if b["topics"]:
            lines += ["主题：" + "、".join(f"{t['name']}({t['count']})" for t in b["topics"]), ""]
        elif b["keywords"]:
            lines += ["高频词：" + "、".join(b["keywords"]), ""]
        for s in b["samples"]:
            lines += [f"- {s['time']} {s['sender']}：{s['body']}"]
        if b["focus"]:
            lines += ["", "关注人动态："]
            for f in b["focus"]:
                lines += [f"- {f['name']}（{f['count']} 条）" + "".join(f"：{s['body']}" for s in f["samples"])]
        if b["media"]:
            lines += ["", "资源与分享："]
            lines += _media_md(b["media"])
        lines += [""]
    if d["tech"]:
        lines += ["", "## 技术焦点", ""]
        for t in d["tech"]:
            lines += [f"### {t['name']}（{t['count']} 条）", ""]
            lines += [f"- {e['time']} {e['sender']}：{e['body']}" for e in t["examples"]]
            lines += [""]
    if d["focus"]:
        lines += ["", "## 特殊关注人", ""]
        for f in d["focus"]:
            lines += [f"### {f['name']}（{f['count']} 条）", ""]
            if f["keywords"]:
                lines += ["话题高频词：" + "、".join(f["keywords"]), ""]
            lines += [f"- {e['time']}：{e['body']}" for e in f["samples"][:6]]
            lines += [""]
    lines += ["", "## 发言 Top", ""]
    lines += [f"- {s['name']}：{s['count']} 条（{s['pct']}%）" for s in d["top_senders"]]
    for t in d["topics"]:
        lines += ["", f"## 主题：{t['name']}（{t['count']} 条）", ""]
        lines += [f"- {e['time']} {e['sender']}：{e['body']}" for e in t["examples"]]
    lines += ["", "## 提问与求助", ""]
    lines += [f"- {q['time']} {q['sender']}：{q['body']}" for q in d["questions"][-20:]]
    if d["media_groups"]:
        lines += ["", "## 资源汇总", ""]
        for g in d["media_groups"]:
            lines += [f"### {g['label']}（{g['count']}）", ""]
            lines += _media_md(g["items"], 20)
            lines += [""]
    lines += ["", "## 文件", ""]
    lines += [f"- {f['time']} {f['sender']}：{f['title']}" for f in d["files"][:40]]
    lines += ["", "## 链接", ""]
    lines += [f"- {l['url']}" for l in d["links"][:30]]
    lines += ["", f"> 生成时间：{d['generated_at']}；LLM：{'是' if d['llm_used'] else '否'}"]
    return "\n".join(lines)
