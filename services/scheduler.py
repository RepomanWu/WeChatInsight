"""定时同步与报告推送：按设置每天同步全部会话 + 生成日报，每周生成周报。

调度未使用第三方库：守护线程每 30 秒检查一次设置，命中时间点则提交后台任务。
"""
import json
import threading
import time
import traceback
from datetime import datetime

from core import appdb, paths
from core.progress import StepTracker, strip_steps
from services import digest, notify, reports
from wechat import ingest

_tick_lock = threading.Lock()
_thread = None
_stop = threading.Event()
_app = None

PERIOD_LABELS = {"day": "日报", "week": "周报", "all": "日报 + 周报"}


def app_context():
    """给后台线程提供 Flask 应用上下文（render_template 等需要）；未启动调度器时退化为空上下文。"""
    import contextlib
    return _app.app_context() if _app is not None else contextlib.nullcontext()


def _generate(gid, start, end, period):
    """报告模板渲染需要 Flask 应用上下文（后台线程里没有请求上下文）。

    use_llm 读设置 sched_use_llm（默认关）：几百个会话逐个调 LLM 不现实，默认走规则版。
    """
    use_llm = appdb.get_setting("sched_use_llm", "0") == "1"
    with app_context():
        return digest.generate_report(gid, start, end, period, None, use_llm)


def _periods(period):
    if period == "all":
        return ["day", "week"]
    return ["week"] if period == "week" else ["day"]


def _window(period, now_ts):
    span = 7 * 86400 if period == "week" else 86400
    return now_ts - span, now_ts


def _push_scope():
    """推送范围：all=全部，include=仅选中，exclude=排除选中。"""
    scope = (appdb.get_setting("push_scope") or "all").strip()
    if scope not in ("all", "include", "exclude"):
        scope = "all"
    try:
        ids = {int(x) for x in json.loads(appdb.get_setting("push_group_ids") or "[]")}
    except Exception:
        ids = set()
    return scope, ids


def _markdown(title, created):
    lines = [f"# {title}", ""]
    for r in created:
        lines += [
            f"## {r['title']}", "",
            f"- 消息 {r['total']} 条 · {r['senders']} 人发言",
            f"- 技术焦点：{r['tech_text'] or '无明显技术热点'}",
            f"- 摘要：{(r['summary'] or '').strip()[:400]}",
            "",
        ]
    root = paths.CFG.get("report_root") or ""
    if root:
        lines += [f"> 完整报告与资源见报告库：{root}"]
    return "\n".join(lines)


def run_scheduled(job_id, params, progress, cancel):
    """后台任务：同步（可选）→ 逐群生成报告 → 打包 → 推送。"""
    period = params.get("period") or "day"
    periods = _periods(period)
    push = bool(params.get("push", True))
    sync_first = bool(params.get("sync", True))
    gids = params.get("group_ids") or None

    # 任务真正开始执行后再登记"今天已跑"。之前是在 _tick 提交时就置位，
    # 若 queued 任务因重启从未真正执行，当天就不会再触发，联动造成漏报。
    if params.get("mark_day"):
        appdb.set_setting("sched_last_sync_date", datetime.now().strftime("%Y-%m-%d"))
    if params.get("mark_week"):
        appdb.set_setting("sched_last_week_date", datetime.now().strftime("%Y-%m-%d"))

    tr = StepTracker(progress, [
        ("sync", "同步所有会话"),
        ("media", "下载原图/原视频/原文件"),
        ("report", "逐群生成报告"),
        ("zip", "打包报告附件"),
        ("push", "推送通知"),
    ])

    fetch_media = params.get("fetch_media")
    if fetch_media is None:
        fetch_media = appdb.get_setting("sched_fetch_media", "1") == "1"

    if sync_first:
        tr.begin("sync", message="正在同步所有会话")
        sync_result = None
        sync_detail = ""
        try:
            sync_result = ingest.sync_all(
                lambda p: tr.update(phase="sync", **strip_steps(p)), cancel,
                fetch_media=fetch_media)
        except Exception as e:
            sync_detail = f"同步失败，继续生成报告：{e}"
        if isinstance(sync_result, dict):
            # 解密失败不再静默：0 条新消息往往就是因为镜像没刷出来
            if sync_result.get("refresh_error"):
                tr.update(phase="sync", refresh_error=sync_result["refresh_error"])
            if sync_result.get("decrypt_failed"):
                tr.update(phase="sync", decrypt_failed=sync_result["decrypt_failed"])
            sync_detail = (f"同步 {sync_result.get('groups', 0)} 个会话 · "
                           f"扫描 {sync_result.get('scanned', 0)} · 入库 {sync_result.get('inserted', 0)}")
            mr = sync_result.get("media")
            if isinstance(mr, dict):
                sync_detail += f" · 媒体新落盘 {mr.get('new_files', 0)} 个"
        tr.done(sync_detail)
        tr.skip("media", "已在同步步骤内完成" if fetch_media else "未启用")
    else:
        tr.skip("sync", "未启用同步")
        # 不同步消息时仍要补下媒体原文件（关机漏跑的增量项）
        if fetch_media:
            tr.begin("media", message="正在模拟微信客户端下载原文件")
            try:
                from wechat import media_sync
                mr = media_sync.fetch_all(
                    group_ids=gids, progress=lambda p: tr.update(phase="media", **strip_steps(p)),
                    cancel=cancel)
                if mr.get("skipped"):
                    tr.done(mr.get("reason") or "已跳过")
                else:
                    tr.done(f"处理 {mr.get('groups', 0)} 个会话 · 点开 {mr.get('clicked', 0)} 项 · "
                            f"新落盘 {mr.get('new_files', 0)} 个原文件")
            except Exception as e:
                tr.done(f"媒体下载失败：{str(e)[:200]}")
        else:
            tr.skip("media", "未启用")

    groups = appdb.query("SELECT id, display_name FROM groups ORDER BY added_at DESC")
    if gids:
        wanted = {int(g) for g in gids}
        groups = [g for g in groups if g["id"] in wanted]
    total = max(1, len(groups) * len(periods))
    done = 0
    created, skipped = [], []
    now_ts = int(time.time())

    tr.begin("report", done=0, total=total, created=0, skipped=0)
    for g in groups:
        for p in periods:
            if cancel and cancel():
                raise RuntimeError("已取消")
            done += 1
            tr.update(phase="report", group=g["display_name"], period=p,
                      index=done, total=total, done=done - 1,
                      created=len(created), skipped=len(skipped))
            start, end = _window(p, now_ts)
            row = appdb.query_one(
                "SELECT COUNT(*) AS n FROM messages WHERE group_id=? AND create_time>=? AND create_time<?",
                (g["id"], start, end))
            if not row or not row["n"]:
                skipped.append({"group": g["display_name"], "period": p, "reason": "区间内没有消息"})
                continue
            try:
                res = _generate(g["id"], start, end, p)
            except Exception as e:
                skipped.append({"group": g["display_name"], "period": p, "error": str(e)[:200]})
                continue
            brief = res.get("brief") or {}
            created.append({
                "id": res["id"], "slug": res["slug"], "dir": res["dir"],
                "gid": g["id"],
                "group": g["display_name"], "period": p,
                "title": brief.get("title") or f"{g['display_name']} · {PERIOD_LABELS.get(p, p)}",
                "total": brief.get("total", 0), "senders": brief.get("sender_count", 0),
                "tech_text": brief.get("tech_text", ""),
                "summary": brief.get("summary") or "",
            })
    tr.done(f"生成 {len(created)} 份 · 跳过 {len(skipped)} 份",
            done=total, total=total, created=len(created), skipped=len(skipped))

    result = {"period": period, "created": created, "skipped": skipped, "push": None}

    scope, scope_ids = _push_scope()
    targets = _pick_targets(created, scope, scope_ids)
    result["push_scope"] = {"scope": scope, "selected": len(scope_ids),
                            "targets": len(targets), "held": len(created) - len(targets)}

    if not targets or not push:
        tr.skip("zip", "没有可推送的报告")
        tr.skip("push", "推送范围内没有报告，已生成到报告库" if created else "无需推送")
        tr.finish(result=result)
        return result

    tr.begin("zip", done=0, total=len(targets))
    title = f"WeChatInsight {PERIOD_LABELS.get(period, period)} · {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    attachments = []
    for i, r in enumerate(targets[:8], 1):
        try:
            z = reports.export_zip(r["id"])
            if z:
                attachments.append(z)
        except Exception:
            pass
        tr.update(done=i, total=min(8, len(targets)))
    tr.done(f"打包 {len(attachments)} 个附件")

    tr.begin("push", message="正在推送报告")
    result["push"] = notify.send_all(title, _markdown(title, targets), attachments)
    ok = result["push"] if isinstance(result["push"], (int, float)) else None
    tr.done(f"推送 {len(targets)} 份 · 共生成 {len(created)} 份" if not ok
            else f"推送结果：{result['push']}")
    tr.finish(result=result)
    return result


def _pick_targets(created, scope, scope_ids):
    """按推送范围筛出真正要推送的报告；其余只入库不推送。"""
    if scope == "include":
        return [r for r in created if r.get("gid") in scope_ids]
    if scope == "exclude":
        return [r for r in created if r.get("gid") not in scope_ids]
    return list(created)


def _hm(value, default="06:00"):
    try:
        h, m = str(value or "").split(":")[:2]
        return int(h), int(m)
    except Exception:
        h, m = default.split(":")
        return int(h), int(m)


def _daily_due(s, now):
    last = (s.get("sched_last_sync_date") or "").strip()
    today = now.strftime("%Y-%m-%d")
    if last == today:
        return False
    h, m = _hm(s.get("sched_time"), "06:00")
    if (now.hour, now.minute) < (h, m):
        return False
    if (s.get("sched_mode") or "daily") == "interval":
        try:
            days = max(1, int(s.get("sched_interval_days") or 1))
        except Exception:
            days = 1
        if last:
            try:
                last_d = datetime.strptime(last, "%Y-%m-%d").date()
            except Exception:
                last_d = None
            if last_d and (now.date() - last_d).days < days:
                return False
    return True


def _week_due(s, now):
    last = (s.get("sched_last_week_date") or "").strip()
    today = now.strftime("%Y-%m-%d")
    if last == today:
        return False
    try:
        wd = min(7, max(1, int(s.get("sched_week_day") or 1)))
    except Exception:
        wd = 1
    if now.isoweekday() != wd:
        return False
    h, m = _hm(s.get("sched_week_time"), "06:00")
    return (now.hour, now.minute) >= (h, m)


def _tick():
    if not _tick_lock.acquire(blocking=False):
        return
    try:
        s = appdb.all_settings()
        if s.get("sched_enabled") != "1":
            return
        if appdb.query_one("SELECT id FROM jobs WHERE kind='schedule_run' AND state IN ('queued','running')"):
            return
        now = datetime.now()
        parts = []
        # 注意：这里不再提前置位 sched_last_*_date，改由 run_scheduled 真正开始执行时登记，
        # 避免任务被提交却未执行（如刚好撞上关机重启）时当天被错误标记为"已跑"而漏掉补跑。
        if s.get("sched_daily_report", "1") == "1" and _daily_due(s, now):
            parts.append("day")
        if s.get("sched_week_enabled", "0") == "1" and _week_due(s, now):
            parts.append("week")
        if not parts:
            return
        from jobs import pool
        pool.submit("schedule_run", {
            "period": "all" if len(parts) == 2 else parts[0],
            "sync": True,
            "push": True,
            "trigger": "timer",
            "mark_day": "day" in parts,
            "mark_week": "week" in parts,
        })
    finally:
        _tick_lock.release()


def _loop():
    while not _stop.is_set():
        try:
            _tick()
        except Exception:
            traceback.print_exc()
        _stop.wait(30)


def start(app=None):
    global _thread, _app
    if app is not None:
        _app = app
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="wechatinsight-scheduler", daemon=True)
    _thread.start()
    _catch_up_media()


def _catch_up_media():
    """服务启动（开机）后补跑未完成的媒体下载。

    微信不会主动下载历史媒体的原文件，关机期间漏掉的下载不会自己补上；
    这里在启动后延迟一段时间（等微信登录、界面就绪）检查是否仍有未下载项，
    有则提交一次增量媒体下载任务。
    """
    if appdb.get_setting("sched_fetch_media", "1") != "1":
        return

    def worker():
        # 开机后微信需要时间自动登录并渲染窗口，先等 3 分钟再判断
        if _stop.wait(180):
            return
        try:
            from wechat import media_sync
            if not media_sync.desktop_interactive():
                return
            pending = media_sync.pending_groups(days=30)
            if not pending:
                return
            from jobs import pool
            if appdb.query_one("SELECT id FROM jobs WHERE kind IN ('media_fetch','schedule_run') "
                               "AND state IN ('queued','running')"):
                return
            pool.submit("media_fetch", {"days": 30, "max_per_group": 120,
                                        "include_files": True, "trigger": "startup"})
        except Exception:
            traceback.print_exc()

    threading.Thread(target=worker, name="wechatinsight-media-catchup", daemon=True).start()


def stop():
    _stop.set()


def status():
    s = appdb.all_settings()
    keys = ("sched_enabled", "sched_mode", "sched_interval_days", "sched_time",
            "sched_daily_report", "sched_week_enabled", "sched_week_day", "sched_week_time",
            "sched_last_sync_date", "sched_last_week_date")
    row = appdb.query_one(
        "SELECT id, state, message, progress_json, created_at, ended_at FROM jobs "
        "WHERE kind='schedule_run' ORDER BY created_at DESC LIMIT 1")
    job = None
    if row:
        job = {k: v for k, v in row.items() if k != "progress_json"}
        try:
            job["progress"] = json.loads(row.get("progress_json") or "{}")
        except Exception:
            job["progress"] = {}
    return {
        "settings": {k: s.get(k) for k in keys},
        "running": bool(row and row["state"] in ("queued", "running")),
        "last_job": job,
        "channels": notify.channels_status(),
    }
