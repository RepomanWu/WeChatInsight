import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from urllib.parse import urlencode

import requests
from flask import Flask, Response, abort, jsonify, redirect, render_template, request, send_file, session, url_for

from core import appdb, paths
from jobs import pool
from services import backup, digest, hard_delete, llm, qa, quarantine, reports, scheduler
from wechat import bridge, imagedec, ingest, media_index, media_resolve, search

app = Flask(__name__, template_folder="templates", static_folder="static")
APP_VERSION = "1.0.1"
app.config["JSON_AS_ASCII"] = False
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

_secret_file = os.path.join(paths.DATA_DIR, ".secret")
if os.path.isfile(_secret_file):
    with open(_secret_file, "r", encoding="utf-8") as f:
        app.secret_key = f.read().strip()
else:
    key = secrets.token_hex(32)
    with open(_secret_file, "w", encoding="utf-8") as f:
        f.write(key)
    app.secret_key = key
appdb.init_db()


@app.before_request
def _guard():
    if request.remote_addr not in ("127.0.0.1", "::1"):
        abort(403)
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.path != "/api/qa/bot":
        token = request.headers.get("X-CSRF-Token") or request.form.get("_csrf")
        if not token or token != session.get("csrf"):
            abort(403, "CSRF 校验失败")


@app.context_processor
def _inject():
    return {"csrf_token": lambda: session.get("csrf", ""), "cfg": paths.CFG, "app_version": APP_VERSION}


@app.template_filter("ts")
def _ts_filter(value):
    try:
        return datetime.fromtimestamp(int(value)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _ts(date_str, end=False):
    if not date_str:
        return None
    d = datetime.strptime(date_str, "%Y-%m-%d")
    if end:
        d = d + timedelta(days=1)
    return int(d.timestamp())


def _range_args(args):
    start = _ts(args.get("start"))
    end = _ts(args.get("end"), end=True)
    if not end:
        end = int(datetime.now().timestamp()) + 86400
    if not start:
        start = int((datetime.now() - timedelta(days=7)).timestamp())
    return start, end


def _preset_range(days):
    end = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    start = end - timedelta(days=days)
    return int(start.timestamp()), int(end.timestamp())


# ---------------- pages ----------------

@app.route("/")
def dashboard():
    groups = ingest.list_groups()
    stats = {
        "groups": len(groups),
        "messages": appdb.query_one("SELECT COUNT(*) AS n FROM messages")["n"],
        "reports": appdb.query_one("SELECT COUNT(*) AS n FROM reports")["n"],
        "backups": appdb.query_one("SELECT COUNT(*) AS n FROM backup_runs")["n"],
    }
    return render_template("dashboard.html", health=bridge.health(), stats=stats,
                           reports=reports.list_reports(limit=6),
                           jobs=appdb.query("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 5"))


@app.route("/chats")
def chats():
    return render_template("chats.html", groups=ingest.list_groups(order="added"),
                           available=ingest.available_groups()[:800])


@app.route("/chats/<int:gid>")
def chat_detail(gid):
    group = appdb.query_one("SELECT * FROM groups WHERE id=?", (gid,))
    if not group:
        abort(404)
    topics = appdb.query("SELECT * FROM topics WHERE group_id=? ORDER BY id", (gid,))
    focus = appdb.query("SELECT * FROM focus_senders WHERE group_id=? ORDER BY id", (gid,))
    # 该会话最早/最晚一条消息的时间，供「生成总结」在「全部」模式下自动确定报告区间
    span = appdb.query_one("SELECT MIN(create_time) AS first_ts, MAX(create_time) AS last_ts FROM messages WHERE group_id=?",
                           (gid,)) or {}
    return render_template("chat_detail.html", group=group, topics=topics, focus=focus,
                           senders=search.list_senders(gid),
                           first_ts=span.get("first_ts"), last_ts=span.get("last_ts"))


def _grouped_options():
    """给下拉框用：按「群聊/私聊/客服/公众号」分组、组内 A-Z 的会话列表。"""
    groups = ingest.list_groups(order="type")
    grouped = {}
    for g in groups:
        grouped.setdefault(g["type_label"] or "其他", []).append(g)
    ordered = [(t, grouped[t]) for t in ("群聊", "私聊", "客服", "公众号", "其他") if t in grouped]
    ordered += [(t, items) for t, items in grouped.items() if t not in ("群聊", "私聊", "客服", "公众号")]
    return groups, ordered


@app.route("/topics")
def topics_page():
    groups, grouped = _grouped_options()
    raw = request.args.get("group_id", "")
    show_all = raw == "all"
    if show_all:
        gid = None
    else:
        gid = request.args.get("group_id", type=int) or (groups[0]["id"] if groups else None)
    if gid:
        topics = appdb.query("SELECT * FROM topics WHERE group_id=? ORDER BY id", (gid,))
    else:
        topics = appdb.query(
            "SELECT t.*, g.display_name AS group_name FROM topics t "
            "LEFT JOIN groups g ON g.id=t.group_id ORDER BY t.group_id, t.id")
    for t in topics:
        t["keywords"] = ", ".join(json.loads(t["keywords_json"]))
    return render_template("topics.html", groups=groups, grouped_groups=grouped,
                           group_id=gid, topics=topics, show_all=show_all)


@app.route("/media")
def media_page():
    q_summary = quarantine.summary()
    runs = backup.list_runs(20)
    for r in runs:
        r["stats_text"] = _run_stats_text(r.get("stats_json"))
        # 历史行直接带出类型徽标与存放目录：优先用新批次 stats_json 里的字段，
        # 旧批次没有就从 groups 表 join 出来的 chat_type/slug 兜底
        try:
            _st = json.loads(r.get("stats_json") or "{}")
        except Exception:
            _st = {}
        r["type_label"] = _st.get("type_label") or bridge.chat_type_label(r.get("chat_type"))
        r["folder"] = _st.get("folder") or (
            (bridge.chat_type_dir(r.get("chat_type")) + "\\" + r.get("slug", "")) if r.get("slug") else "")
        r["chat_type"] = (r.get("chat_type") or "")
    groups, grouped = _grouped_options()
    # 备份子目录预算：<备份根>/<类型>/<会话名>[.重名后缀]
    folders = {str(g["id"]): bridge.backup_folder(g) for g in groups}
    return render_template("media.html", grouped_groups=grouped,
                           group_data=json.dumps(groups, ensure_ascii=False),
                           folder_data=json.dumps(folders, ensure_ascii=False),
                           cfg=paths.CFG, runs=runs,
                           quarantine_items=quarantine.list_quarantine(limit=200),
                           q_summary=q_summary)


@app.route("/reports")
def reports_page():
    q = request.args.get("q", "").strip()
    gid = request.args.get("group_id", type=int)
    period = request.args.get("period") or None
    since = _ts(request.args.get("since") or "")
    until = _ts(request.args.get("until") or "", end=True)
    per_page = 20
    total = reports.count_reports(q, gid, period, since, until)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, request.args.get("page", type=int) or 1), pages)
    rows = reports.list_reports(q, gid, limit=per_page, period_type=period,
                                since_ts=since, until_ts=until,
                                offset=(page - 1) * per_page)
    base_qs = urlencode([(k, v) for k, v in request.args.items() if k != "page"])
    groups, grouped = _grouped_options()
    return render_template("reports.html", groups=groups, grouped_groups=grouped, q=q,
                           reports=rows, total=total, page=page, pages=pages,
                           per_page=per_page, base_qs=base_qs,
                           filters={"q": q, "group_id": gid, "period": period,
                                    "since": request.args.get("since", ""),
                                    "until": request.args.get("until", "")})


@app.route("/reports/<int:rid>")
def report_detail(rid):
    r = reports.get_report(rid)
    if not r:
        abort(404)
    return render_template("report_detail.html", report=r)


@app.route("/reports/<int:rid>/view")
def report_view(rid):
    r = reports.get_report(rid)
    if not r or not os.path.isfile(r["html_path"]):
        abort(404)
    return send_file(r["html_path"])


@app.route("/reports/<int:rid>/download")
def report_download(rid):
    zp = reports.export_zip(rid)
    if not zp:
        abort(404)
    return send_file(zp, as_attachment=True, download_name=os.path.basename(zp))


@app.route("/settings")
def settings_page():
    groups = appdb.query(
        "SELECT id, display_name, chat_type FROM groups ORDER BY display_name")
    return render_template("settings.html", settings=appdb.all_settings(),
                           cfg=paths.CFG, push_groups=groups)


def _run_stats_text(raw):
    """把备份批次的统计 JSON 压成一行可读文字。"""
    try:
        d = json.loads(raw or "{}")
    except Exception:
        return raw or ""
    if not isinstance(d, dict):
        return str(d)
    labels = (("count", "发现"), ("verified", "成功"), ("skipped", "跳过"),
              ("failed", "失败"), ("deleted", "删除"), ("bytes", "字节"))
    parts = []
    if d.get("type_label"):
        parts.append(d["type_label"])
    if d.get("folder"):
        parts.append("→ " + str(d["folder"]))
    body = " · ".join(f"{lbl} {(_fmt_bytes(d[k]) if k == 'bytes' else d[k])}"
                      for k, lbl in labels if d.get(k) is not None)
    if body:
        parts.append(body)
    return "　".join(parts) or "—"


_JOB_KEY_LABELS = (
    ("groups", "会话"), ("scanned", "扫描"), ("inserted", "入库"), ("created", "报告"),
    ("verified", "成功"), ("deleted", "删除"), ("failed", "失败"), ("skipped", "跳过"),
    ("count", "发现"), ("bytes", "字节"), ("scanned_mb", "扫描MB"), ("period", "周期"),
    ("ok", "成功"), ("unsupported", "不支持"), ("backed_up", "备份"),
    ("media_total", "媒体"), ("messages_deleted", "消息"), ("decrypted_dropped", "明文表"),
)


def _fmt_bytes(n):
    try:
        n = float(n)
    except Exception:
        return str(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return (f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}")
        n /= 1024.0


def _job_progress_text(raw):
    """把任务的 progress_json 压成一行可读文字（不把数据结构直接展示给用户）。"""
    try:
        d = json.loads(raw or "{}")
    except Exception:
        return (raw or "")[:120]
    if not isinstance(d, dict) or not d:
        return "—"
    res = d.get("result") if isinstance(d.get("result"), dict) else d
    meta = dict(res)
    if isinstance(res.get("stats"), dict):
        meta.update(res["stats"])
    parts = []
    steps = d.get("steps") if isinstance(d.get("steps"), list) else []
    step_total = d.get("step_total") or len(steps)
    if step_total:
        idx = d.get("step_index")
        if d.get("failed_step") and idx:
            parts.append(f"中断于 {idx}/{step_total} 步 · {d['failed_step']}")
        elif d.get("finished"):
            done_n = sum(1 for s in steps if isinstance(s, dict) and s.get("state") in ("done", "skipped"))
            parts.append(f"{done_n or step_total}/{step_total} 步完成")
        elif idx:
            label = d.get("step_label") or ""
            parts.append(f"{idx}/{step_total} 步" + (f" · {label}" if label else ""))
    if d.get("group") and d.get("group_total"):
        parts.append(f"会话 {d.get('group_index')}/{d['group_total']}")
    elif d.get("group") and res is not d:
        parts.append(str(d["group"]))
    if res is d:
        if d.get("group") and not d.get("group_total"):
            parts.append(str(d["group"]))
        if d.get("total") is not None and not d.get("group_total"):
            parts.append(f"{d.get('index') or d.get('done') or 0}/{d['total']}")
    for key, label in _JOB_KEY_LABELS:
        val = meta.get(key)
        if val is None or isinstance(val, dict):
            continue
        if isinstance(val, (list, tuple)):
            val = len(val)
        if key == "bytes":
            val = _fmt_bytes(val)
        parts.append(f"{label} {val}")
    if not parts and d.get("phase"):
        parts.append(f"阶段 {d['phase']}")
    return " · ".join(parts) or "—"


@app.route("/jobs")
def jobs_page():
    per_page = 20
    total = appdb.query_one("SELECT COUNT(*) AS n FROM jobs")["n"]
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, request.args.get("page", type=int) or 1), pages)
    rows = appdb.query("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ? OFFSET ?",
                       (per_page, (page - 1) * per_page))
    for j in rows:
        j["progress_text"] = _job_progress_text(j.get("progress_json"))
    return render_template("jobs.html", jobs=rows, total=total, page=page,
                           pages=pages, per_page=per_page)


@app.route("/qa")
def qa_page():
    if not appdb.get_setting("qa_bot_token"):
        appdb.set_setting("qa_bot_token", secrets.token_hex(16))
    groups, grouped = _grouped_options()
    return render_template("qa.html", groups=groups, grouped_groups=grouped,
                           bot_token=appdb.get_setting("qa_bot_token"),
                           llm_ready=llm.available())


# ---------------- APIs ----------------

@app.get("/api/health")
def api_health():
    data = bridge.health()
    data["version"] = APP_VERSION
    return jsonify(data)


@app.get("/api/groups")
def api_groups():
    """?order=type|name|added，默认按类型分组 + A-Z。"""
    order = request.args.get("order", "type")
    return jsonify(ingest.list_groups(order=order if order in ("type", "name", "added") else "type"))


@app.post("/api/groups/add")
def api_group_add():
    data = request.get_json(force=True)
    wxid = data.get("username", "").strip()
    if not wxid:
        abort(400)
    try:
        group = ingest.ensure_group(wxid, data.get("display_name"), data.get("chat_type"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    job_id = pool.submit("sync", {"group_id": group["id"]})
    return jsonify({"group": group, "job_id": job_id})


@app.post("/api/groups/add_batch")
def api_group_add_batch():
    data = request.get_json(force=True)
    items = data.get("items")
    if not isinstance(items, list) or not items:
        return jsonify({"error": "没有选择会话"}), 400
    if len(items) > 500:
        return jsonify({"error": "一次最多加入 500 个会话"}), 400
    added, existed, failed = [], 0, []
    # 一次性算出本机已有的消息表与已纳管会话，避免逐个会话重复扫描分片（几百个会话时会非常慢）
    tables = bridge.existing_message_tables()
    managed = {r["username"] for r in appdb.query("SELECT username FROM groups")}
    for it in items:
        wxid = str((it or {}).get("username") or "").strip()
        if not wxid:
            continue
        if wxid in managed:
            existed += 1
            continue
        try:
            g = ingest.ensure_group(wxid, it.get("display_name"), it.get("chat_type"), tables=tables)
        except sqlite3.IntegrityError:
            # 并发请求/重复点击时可能已被另一请求插入，视为已存在
            existed += 1
            continue
        except Exception as e:
            failed.append({"username": wxid, "error": str(e)[:200]})
            continue
        managed.add(wxid)
        added.append(g)
    if not added:
        msg = "所选会话都已在列表中" if existed else "所选会话都无法加入"
        return jsonify({"error": msg, "existed": existed, "failed": failed}), 400
    job_id = pool.submit("sync_all", {"group_ids": [g["id"] for g in added]})
    return jsonify({
        "added": len(added), "existed": existed, "failed": failed, "job_id": job_id,
        "groups": [{"id": g["id"], "username": g["username"], "display_name": g["display_name"],
                    "chat_type": g["chat_type"]} for g in added],
    })


@app.post("/api/groups/<int:gid>/sync")
def api_group_sync(gid):
    if not appdb.query_one("SELECT id FROM groups WHERE id=?", (gid,)):
        abort(404)
    data = request.get_json(silent=True) or {}
    return jsonify({"job_id": pool.submit(
        "sync", {"group_id": gid, "fetch_media": bool(data.get("fetch_media", True))})})


@app.post("/api/groups/sync_all")
def api_groups_sync_all():
    if not appdb.query_one("SELECT id FROM groups LIMIT 1"):
        return jsonify({"error": "还没有纳管会话"}), 400
    if appdb.query_one("SELECT id FROM jobs WHERE state='running' AND kind IN ('sync','sync_all')"):
        return jsonify({"error": "已有同步任务在运行，请稍后再试"}), 409
    data = request.get_json(silent=True) or {}
    return jsonify({"job_id": pool.submit(
        "sync_all", {"fetch_media": bool(data.get("fetch_media", True))})})


@app.post("/api/media/fetch")
def api_media_fetch():
    """手动触发：模拟微信客户端点开所有未下载的图片/视频/文件（增量）。"""
    data = request.get_json(silent=True) or {}
    if appdb.query_one("SELECT id FROM jobs WHERE kind='media_fetch' AND state IN ('queued','running')"):
        return jsonify({"error": "已有媒体下载任务在运行"}), 409
    params = {
        "group_ids": [int(g) for g in data.get("group_ids") or []] or None,
        "days": int(data.get("days") or 30),
        "max_per_group": int(data.get("max_per_group") or 120),
        "include_files": bool(data.get("include_files", True)),
        "background": data.get("background"),
    }
    return jsonify({"job_id": pool.submit("media_fetch", params)})


@app.get("/api/media/fetch/status")
def api_media_fetch_status():
    """未下载媒体概览：哪些会话还有多少待下载。"""
    from wechat import media_sync
    from core import unattended
    days = request.args.get("days", type=int) or 30
    groups = media_sync.pending_groups(days=days)
    total = sum(g["pending"] for g in groups)
    return jsonify({"days": days, "total_pending": total, "groups": groups,
                    "interactive": media_sync.desktop_interactive(),
                    "background": appdb.get_setting("media_background_mode", "1") == "1",
                    "env": unattended.status()})


@app.post("/api/media/keepalive")
def api_media_keepalive():
    """RDP 会话保持：把当前会话切回 console，断开 RDP 后仍保持解锁运行。"""
    from core import unattended
    ok, msg = unattended.keep_session_alive()
    return jsonify({"ok": ok, "message": msg, "env": unattended.status()})


@app.post("/api/schedule/run")
def api_schedule_run():
    data = request.get_json(silent=True) or {}
    period = data.get("period") if data.get("period") in ("day", "week", "all") else "day"
    if appdb.query_one("SELECT id FROM jobs WHERE kind='schedule_run' AND state IN ('queued','running')"):
        return jsonify({"error": "已有定时任务在运行，请稍后再试"}), 409
    if data.get("sync") and appdb.query_one(
            "SELECT id FROM jobs WHERE state='running' AND kind IN ('sync','sync_all')"):
        return jsonify({"error": "已有同步任务在运行，请稍后再试"}), 409
    params = {
        "period": period,
        "sync": bool(data.get("sync", True)),
        "push": bool(data.get("push", True)),
        "trigger": "manual",
    }
    if data.get("group_ids"):
        params["group_ids"] = [int(g) for g in data["group_ids"]]
    return jsonify({"job_id": pool.submit("schedule_run", params)})


@app.get("/api/schedule/status")
def api_schedule_status():
    return jsonify(scheduler.status())


_ver_cache = {"url": "", "ts": 0.0, "latest": "", "notes": "", "download": "", "error": ""}


def _ver_tuple(v):
    parts = []
    for p in str(v or "").replace("-", ".").split("."):
        m = re.match(r"\d+", p.strip())
        parts.append(int(m.group(0)) if m else 0)
    return tuple(parts) or (0,)


@app.get("/api/version")
def api_version():
    """当前版本 + 版本清单检查（settings.update_url 为空则不检查）。"""
    url = (appdb.get_setting("update_url") or "").strip()
    refresh = request.args.get("refresh") in ("1", "true")
    info = {"latest": "", "notes": "", "download": "", "error": ""}
    if url:
        cached = _ver_cache
        if not refresh and cached["url"] == url and time.time() - cached["ts"] < 1800:
            info = {k: cached[k] for k in info}
        else:
            try:
                r = requests.get(url, timeout=8)
                r.raise_for_status()
                j = r.json()
                info = {
                    "latest": str(j.get("version") or "").strip(),
                    "notes": str(j.get("notes") or j.get("changelog") or "")[:400],
                    "download": str(j.get("download") or j.get("url") or "").strip(),
                    "error": "",
                }
            except Exception as e:
                info["error"] = f"检查失败：{e}"[:220]
            _ver_cache.update({"url": url, "ts": time.time(), **info})
    latest = info.pop("latest")
    return jsonify({
        "current": APP_VERSION,
        "latest": latest,
        "has_update": bool(latest and _ver_tuple(latest) > _ver_tuple(APP_VERSION)),
        **info,
    })


@app.get("/api/groups/<int:gid>/messages")
def api_messages(gid):
    start, end = _range_args(request.args)
    result = search.search_messages(
        gid, start, end,
        q=request.args.get("q") or None,
        topic_id=request.args.get("topic_id", type=int),
        type_filter=request.args.get("type") or None,
        sender=request.args.get("sender") or None,
        kind=request.args.get("kind") or None,
        limit=min(int(request.args.get("limit", 200)), 1000),
        offset=int(request.args.get("offset", 0)),
    )
    result.update({"start": start, "end": end})
    return jsonify(result)


@app.get("/api/messages/context")
def api_context():
    gid = request.args.get("group_id", type=int)
    return jsonify(search.context(
        gid, request.args.get("shard", ""), int(request.args.get("local_id", 0)),
        int(request.args.get("before", 20)), int(request.args.get("after", 20)),
    ))


@app.post("/api/qa")
def api_qa():
    data = request.get_json(force=True)
    gid = int(data.get("group_id") or 0)
    return jsonify(qa.answer(gid or None, data.get("question"), bool(data.get("use_llm", True)),
                             bool(data.get("allow_report", True))))


@app.post("/api/qa/bot")
def api_qa_bot():
    """给 CowAgent / 飞书事件订阅转发的本地接口，用 X-QA-Token 鉴权（不走 CSRF）。"""
    data = request.get_json(silent=True) or {}
    expect = appdb.get_setting("qa_bot_token")
    token = request.headers.get("X-QA-Token") or data.get("token")
    if not expect or token != expect:
        abort(403, "X-QA-Token 无效")
    group = data.get("group") or data.get("group_id")
    question = data.get("question") or data.get("text")
    result = qa.answer(group, question, bool(data.get("use_llm", True)),
                       bool(data.get("allow_report", True)))
    result["reply"] = result["answer"]
    return jsonify(result)


@app.post("/api/qa/token")
def api_qa_token():
    token = secrets.token_hex(16)
    appdb.set_setting("qa_bot_token", token)
    return jsonify({"token": token})


@app.get("/api/export")
def api_export():
    gid = request.args.get("group_id", type=int)
    start, end = _range_args(request.args)
    fmt = request.args.get("format", "md")
    text = search.export_messages(gid, start, end, q=request.args.get("q") or None,
                                  topic_id=request.args.get("topic_id", type=int), fmt=fmt,
                                  sender=request.args.get("sender") or None,
                                  kind=request.args.get("kind") or None)
    filename = f"chat-{gid}-{datetime.now().strftime('%Y%m%d-%H%M')}.{('csv' if fmt == 'csv' else 'md')}"
    path = os.path.join(paths.DATA_DIR, "exports")
    os.makedirs(path, exist_ok=True)
    p = os.path.join(path, filename)
    with open(p, "w", encoding="utf-8-sig" if fmt == "csv" else "utf-8") as f:
        f.write(text)
    return send_file(p, as_attachment=True, download_name=filename)


@app.get("/api/topics")
def api_topics():
    gid = request.args.get("group_id", type=int)
    rows = appdb.query("SELECT * FROM topics WHERE group_id=? ORDER BY id", (gid,))
    for r in rows:
        r["keywords"] = json.loads(r["keywords_json"])
    return jsonify(rows)


@app.post("/api/topics")
def api_topic_save():
    data = request.get_json(force=True)
    gid = int(data["group_id"])
    name = (data.get("name") or "").strip()
    keywords = [k.strip() for k in (data.get("keywords") or []) if k.strip()]
    if not name or not keywords:
        abort(400)
    tid = data.get("id")
    if tid:
        appdb.execute("UPDATE topics SET name=?, keywords_json=? WHERE id=?", (name, json.dumps(keywords, ensure_ascii=False), int(tid)))
        return jsonify({"id": int(tid)})
    cur = appdb.execute("INSERT INTO topics(group_id, name, keywords_json, created_at) VALUES(?,?,?,?)",
                        (gid, name, json.dumps(keywords, ensure_ascii=False), appdb.now()))
    return jsonify({"id": cur.lastrowid})


@app.delete("/api/topics/<int:tid>")
def api_topic_delete(tid):
    appdb.execute("DELETE FROM topics WHERE id=?", (tid,))
    return jsonify({"ok": True})


@app.post("/api/reports/generate")
def api_report_generate():
    data = request.get_json(force=True)
    gid = int(data["group_id"])
    # 「全部」模式没有明确起止：自动从该会话最早一条消息开始，到现在为止
    if data.get("start_ts") is None:
        row = appdb.query_one("SELECT MIN(create_time) AS t FROM messages WHERE group_id=?", (gid,))
        if not row or not row["t"]:
            return jsonify({"error": "该会话还没有入库消息，无法生成报告"}), 400
        start = int(row["t"])
    else:
        start = int(data["start_ts"])
    end = int(data["end_ts"]) if data.get("end_ts") is not None else appdb.now()
    if end <= start:
        return jsonify({"error": "结束时间必须晚于开始时间"}), 400
    period = data.get("period_type", "week")
    try:
        result = digest.generate_report(gid, start, end, period, data.get("topic_ids"),
                                       bool(data.get("use_llm", True)), data.get("title"))
    except sqlite3.OperationalError as e:
        # 通常是后台任务（同步/备份/删除）正在写库，等它跑完再试
        if "locked" in str(e).lower():
            return jsonify({"error": "后台有任务正在写数据库，请等任务中心里的任务跑完再生成"}), 409
        raise
    return jsonify(result)


@app.post("/api/reports/generate_all")
def api_report_generate_all():
    """一键生成全部周报：后台任务，前端用 trackTask 显示「第 N/M 个会话」。"""
    data = request.get_json(silent=True) or {}
    return jsonify({"job_id": pool.submit("report_all", {
        "use_llm": bool(data.get("use_llm", False)),
        "period": "week",
    })})


@app.get("/api/reports")
def api_reports():
    return jsonify(reports.list_reports(
        request.args.get("q"), request.args.get("group_id", type=int),
        period_type=request.args.get("period") or None,
        since_ts=_ts(request.args.get("since") or ""),
        until_ts=_ts(request.args.get("until") or "", end=True)))


@app.get("/api/focus")
def api_focus_list():
    gid = request.args.get("group_id", type=int)
    return jsonify(appdb.query("SELECT * FROM focus_senders WHERE group_id=? ORDER BY id", (gid,)))


@app.post("/api/focus")
def api_focus_add():
    data = request.get_json(force=True)
    gid = int(data["group_id"])
    name = (data.get("sender_name") or "").strip()
    if not name:
        abort(400)
    cur = appdb.execute(
        "INSERT OR IGNORE INTO focus_senders(group_id, sender_name, note, created_at) VALUES(?,?,?,?)",
        (gid, name, (data.get("note") or "").strip() or None, appdb.now()))
    return jsonify({"id": cur.lastrowid, "sender_name": name})


@app.delete("/api/focus/<int:fid>")
def api_focus_delete(fid):
    appdb.execute("DELETE FROM focus_senders WHERE id=?", (fid,))
    return jsonify({"ok": True})


@app.get("/api/senders")
def api_senders():
    gid = request.args.get("group_id", type=int)
    return jsonify(search.list_senders(gid, int(request.args.get("limit", 300))))


@app.post("/api/reports/rebuild")
def api_reports_rebuild():
    return jsonify({"added": reports.rebuild_index()})


@app.delete("/api/reports/<int:rid>")
def api_report_delete(rid):
    return jsonify({"deleted": reports.delete_reports([rid])})


@app.post("/api/reports/batch_delete")
def api_reports_batch_delete():
    data = request.get_json(force=True) or {}
    if data.get("all"):
        rows = reports.list_reports(
            data.get("q") or None, int(data["group_id"]) if data.get("group_id") else None,
            limit=100000, period_type=data.get("period") or None,
            since_ts=_ts(data.get("since") or ""),
            until_ts=_ts(data.get("until") or "", end=True))
        ids = [r["id"] for r in rows]
    else:
        ids = data.get("ids") or []
    return jsonify({"deleted": reports.delete_reports(ids)})


@app.get("/api/media/inventory")
def api_media_inventory():
    gid = request.args.get("group_id", type=int)
    start = request.args.get("start_ts", type=int)
    end = request.args.get("end_ts", type=int)
    kinds = request.args.getlist("kind") or ["image", "file", "video"]
    include_thumbs = request.args.get("thumbs", "1") not in ("0", "false", "False")
    include_unverified = request.args.get("include_unverified", "0") in ("1", "true", "True")
    items = media_index.inventory(gid, start, end, kinds, include_thumbnails=include_thumbs,
                                  include_unverified=include_unverified)
    stats = backup.estimate(items)
    return jsonify({"stats": stats, "items": items[:800], "truncated": len(items) > 800})


@app.get("/api/media/image-key/status")
def api_image_key_status():
    return jsonify(imagedec.status())


@app.post("/api/media/image-key")
def api_image_key_get():
    data = request.get_json(silent=True) or {}
    # 放到后台任务扫描，避免长时间阻塞请求；前端轮询进度
    return jsonify({"job_id": pool.submit("image_key", {"timeout": int(data.get("timeout") or 180)})})


@app.get("/api/media/preview")
def api_media_preview():
    rel = request.args.get("rel", "")
    if not rel:
        return jsonify({"error": "缺少 rel 参数"}), 400
    account = os.path.realpath(paths.account_root())
    target = os.path.realpath(os.path.join(account, rel))
    if not (target == account or target.startswith(account + os.sep)):
        abort(403)
    if not os.path.isfile(target):
        return jsonify({"error": "文件不存在", "rel": rel}), 404
    try:
        data, ext = imagedec.decrypt_file(target)
    except RuntimeError as e:
        return jsonify({"error": str(e), "hint": imagedec.HINT}), 409
    mime = imagedec.MIME.get(ext)
    if not mime:
        return jsonify({"error": "该图片为特殊格式（WXAM 动图/表情），浏览器无法直接预览", "ext": ext}), 415
    resp = Response(data, mimetype=mime)
    if request.args.get("download"):
        fn = os.path.splitext(os.path.basename(target))[0] + "." + ext
        resp.headers["Content-Disposition"] = "attachment; filename=%s" % fn
    return resp


# 媒体原文件预览/下载：.dat 加密图片走解密，其余（mp4/jpg/pdf 等明文）直接 send_file
_SERVE_MIME = {
    "mp4": "video/mp4", "webm": "video/webm", "mov": "video/quicktime",
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp",
    "pdf": "application/pdf", "wav": "audio/wav", "mp3": "audio/mpeg", "zip": "application/zip",
}


def _safe_rel(rel):
    account = os.path.realpath(paths.account_root())
    target = os.path.realpath(os.path.join(account, rel or ""))
    if not (target == account or target.startswith(account + os.sep)):
        abort(403)
    return target


@app.get("/api/media/serve")
def api_media_serve():
    rel = request.args.get("rel", "")
    if not rel:
        return jsonify({"error": "缺少 rel 参数"}), 400
    target = _safe_rel(rel)
    if not os.path.isfile(target):
        return jsonify({"error": "文件不存在", "rel": rel}), 404
    ext = os.path.splitext(target)[1].lstrip(".").lower()
    if ext == "dat":
        try:
            data, dext = imagedec.decrypt_file_preview(target)
        except RuntimeError as e:
            return jsonify({"error": str(e), "hint": imagedec.HINT}), 409
        mime = imagedec.MIME.get(dext)
        if not mime:
            return jsonify({"error": "该图片为微信私有格式，无法转码预览（需安装 ffmpeg）", "ext": dext}), 415
        resp = Response(data, mimetype=mime)
        if request.args.get("download"):
            fn = os.path.splitext(os.path.basename(target))[0] + "." + dext
            resp.headers["Content-Disposition"] = "attachment; filename=%s" % fn
        return resp
    mime = _SERVE_MIME.get(ext) or "application/octet-stream"
    if request.args.get("download"):
        return send_file(target, mimetype=mime, as_attachment=True,
                         download_name=os.path.basename(target))
    return send_file(target, mimetype=mime)


@app.post("/api/media/export")
def api_media_export():
    data = request.get_json(force=True)
    gid = int(data["group_id"])
    if not appdb.query_one("SELECT id FROM groups WHERE id=?", (gid,)):
        return jsonify({"error": "会话不存在"}), 400
    return jsonify({"job_id": pool.submit("media_export", data)})


@app.post("/api/media/export-images")
def api_media_export_images():
    data = request.get_json(force=True)
    data.setdefault("kinds", ["image"])
    return jsonify({"job_id": pool.submit("media_export", data)})


@app.post("/api/backup")
def api_backup():
    data = request.get_json(force=True)
    job_id = pool.submit("backup", data)
    return jsonify({"job_id": job_id})


@app.get("/api/backup/runs")
def api_backup_runs():
    return jsonify(backup.list_runs())


@app.get("/api/backup/runs/<run_id>")
def api_backup_run(run_id):
    run, items = backup.run_detail(run_id)
    if not run:
        abort(404)
    return jsonify({"run": run, "items": items})


@app.get("/api/hard-delete/preview")
def api_hard_delete_preview():
    gid = request.args.get("group_id", type=int)
    if not gid:
        abort(400)
    return jsonify(hard_delete.preview(gid))


@app.post("/api/hard-delete")
def api_hard_delete():
    data = request.get_json(force=True)
    return jsonify({"job_id": pool.submit("hard_delete", data)})


@app.post("/api/hard-delete/multi")
def api_hard_delete_multi():
    """批量彻底删除：items=[{group_id, confirm_name}]，每个会话各自校验确认名。"""
    data = request.get_json(force=True) or {}
    items = data.get("items") or []
    if not items:
        return jsonify({"error": "没有选择会话"}), 400
    if len(items) > 200:
        return jsonify({"error": "一次最多删除 200 个会话"}), 400
    clean = []
    for it in items:
        try:
            gid = int(it.get("group_id"))
            name = str(it.get("confirm_name") or "").strip()
        except Exception:
            continue
        if gid and name:
            clean.append({"group_id": gid, "confirm_name": name})
    if not clean:
        return jsonify({"error": "会话参数无效"}), 400
    return jsonify({"job_id": pool.submit("hard_delete_multi", {
        "items": clean, "target_dir": data.get("target_dir")})})


@app.get("/api/cache/preview")
def api_cache_preview():
    gid = request.args.get("group_id", type=int)
    items = media_index.cache_inventory(gid)
    return jsonify({"count": len(items), "bytes": sum(i["size"] for i in items), "items": items[:500],
                    "wechat_running": bridge.wechat_running()})


@app.post("/api/cache/clean")
def api_cache_clean():
    data = request.get_json(force=True)
    return jsonify({"job_id": pool.submit("cache_clean", data)})


@app.get("/api/quarantine")
def api_quarantine():
    return jsonify(quarantine.list_quarantine())


@app.post("/api/quarantine/purge")
def api_quarantine_purge():
    data = request.get_json(silent=True) or {}
    if data.get("force"):
        return jsonify({"purged": quarantine.purge_due(force=True)})
    return jsonify({"purged": quarantine.purge_due(force=False)})


@app.get("/api/jobs/<job_id>")
def api_job(job_id):
    job = appdb.get_job(job_id)
    if not job:
        abort(404)
    return jsonify(job)


@app.post("/api/jobs/<job_id>/cancel")
def api_job_cancel(job_id):
    pool.cancel(job_id)
    return jsonify({"ok": True})


@app.get("/api/jobs")
def api_jobs_list():
    """任务列表 API（带筛选）：供 jobs 页 AJAX 局部刷新用。"""
    kind = request.args.get("kind") or None
    state = request.args.get("state") or None
    per_page = int(request.args.get("per_page", 20))
    page = max(1, int(request.args.get("page", 1)))
    where, args = [], []
    if kind:
        where.append("kind=?"); args.append(kind)
    if state:
        where.append("state=?"); args.append(state)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    total = appdb.query_one(f"SELECT COUNT(*) AS n FROM jobs {clause}", args)["n"]
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    rows = appdb.query(
        f"SELECT * FROM jobs {clause} ORDER BY created_at DESC LIMIT ? OFFSET ?",
        args + [per_page, (page - 1) * per_page])
    for j in rows:
        j["progress_text"] = _job_progress_text(j.get("progress_json"))
    return jsonify({"jobs": rows, "total": total, "page": page, "pages": pages})


@app.post("/api/notify/test")
def api_notify_test():
    """测试推送渠道配置是否正确。"""
    data = request.get_json(force=True)
    channel = data.get("channel")
    from services import notify
    try:
        result = notify.test_channel(channel, data.get("settings") or {})
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)[:200]}), 400


@app.get("/api/settings")
def api_settings():
    return jsonify({"settings": appdb.all_settings(), "config": paths.CFG})


@app.post("/api/settings")
def api_settings_save():
    data = request.get_json(force=True)
    for k, v in (data.get("settings") or {}).items():
        appdb.set_setting(k, v)
    cfg_changed = False
    for k in ("backup_root", "cloud_sync_dir", "report_root", "quarantine_retention_days"):
        if k in (data.get("config") or {}):
            paths.CFG[k] = data["config"][k]
            cfg_changed = True
    if cfg_changed:
        with open(paths.CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(paths.CFG, f, ensure_ascii=False, indent=2)
        os.makedirs(paths.CFG["report_root"], exist_ok=True)
    return jsonify({"ok": True})


@app.errorhandler(403)
def _403(e):
    return jsonify({"error": "forbidden", "detail": str(e)}), 403


@app.errorhandler(ValueError)
def _400(e):
    return jsonify({"error": str(e)}), 400


@app.errorhandler(404)
def _404(e):
    return jsonify({"error": "not found"}), 404


if __name__ == "__main__":
    paths.ensure_dir(paths.CFG["report_root"])
    scheduler.start(app)
    app.run(host=paths.CFG["host"], port=int(paths.CFG["port"]), debug=False, threaded=True)
