import os
import traceback
from concurrent.futures import ThreadPoolExecutor

from core import appdb
from core.progress import StepTracker, fail_snapshot, strip_steps
from services import backup, cache_clean, hard_delete, scheduler
from wechat import imagedec, ingest, media_resolve

_executor = ThreadPoolExecutor(max_workers=2)
_change_lock = __import__("threading").Lock()


def _group_progress(progress, name, index, total):
    """多会话逐群执行时，把「第几个会话」附加到进度里，便于看出整体进度。"""
    if not progress:
        return None

    def wrapped(payload):
        d = dict(payload) if isinstance(payload, dict) else {}
        d["group"] = name
        d["group_index"] = index
        d["group_total"] = total
        progress(d)

    return wrapped


def _handler(kind):
    return {
        "sync": _sync,
        "sync_all": _sync_all,
        "backup": _backup,
        "cache_clean": _cache_clean,
        "hard_delete": _hard_delete,
        "image_export": _image_export,
        "media_export": _media_export,
        "media_fetch": _media_fetch,
        "image_key": _image_key,
        "schedule_run": _schedule_run,
        "report_all": _report_all,
        "hard_delete_multi": _hard_delete_multi,
    }[kind]


def _sync(job_id, params, progress, cancel):
    result = ingest.sync_group(int(params["group_id"]), progress, cancel)
    # 单群同步后同样补下该会话未下载的图片/视频/文件原文件（增量）
    if params.get("fetch_media", True):
        result = dict(result or {})
        try:
            from wechat import media_sync
            result["media"] = media_sync.fetch_all(
                group_ids=[int(params["group_id"])],
                progress=(lambda p: progress({"phase": "media", **p})) if progress else None,
                cancel=cancel)
        except Exception as e:
            result["media"] = {"error": str(e)[:200]}
    return result


def _sync_all(job_id, params, progress, cancel):
    return ingest.sync_all(progress, cancel, params.get("group_ids"),
                           fetch_media=bool(params.get("fetch_media", True)))


def _schedule_run(job_id, params, progress, cancel):
    return scheduler.run_scheduled(job_id, params, progress, cancel)


def _backup(job_id, params, progress, cancel):
    if not _change_lock.acquire(blocking=False):
        raise RuntimeError("已有备份或删除任务在运行，请稍后重试")
    try:
        if params.get("group_id"):
            return backup.run_backup(job_id, params, progress, cancel)
        groups = appdb.query("SELECT id, display_name FROM groups ORDER BY id")
        if not groups:
            raise ValueError("还没有纳管会话")
        result = {}
        for i, row in enumerate(groups, 1):
            if cancel and cancel():
                break
            one = dict(params)
            one["group_id"] = row["id"]
            result = backup.run_backup(job_id, one,
                                       _group_progress(progress, row["display_name"], i, len(groups)),
                                       cancel)
        return result
    finally:
        _change_lock.release()


def _cache_clean(job_id, params, progress, cancel):
    if not _change_lock.acquire(blocking=False):
        raise RuntimeError("已有备份或删除任务在运行，请稍后重试")
    try:
        return cache_clean.run_cache_clean(job_id, params, progress, cancel)
    finally:
        _change_lock.release()


def _hard_delete(job_id, params, progress, cancel):
    if not _change_lock.acquire(blocking=False):
        raise RuntimeError("已有备份或删除任务在运行，请稍后重试")
    try:
        return hard_delete.run_hard_delete(job_id, params, progress, cancel)
    finally:
        _change_lock.release()


def _image_export(job_id, params, progress, cancel):
    if params.get("group_id"):
        return imagedec.export_group_images(
            int(params["group_id"]), params.get("start_ts"), params.get("end_ts"),
            params["target_dir"], progress, cancel)
    groups = appdb.query("SELECT id, display_name FROM groups ORDER BY id")
    if not groups:
        raise ValueError("还没有纳管会话")
    merged = {"total": 0, "ok": 0, "failed": 0, "skipped": 0, "unsupported": 0}
    for i, row in enumerate(groups, 1):
        if cancel and cancel():
            raise RuntimeError("已取消")
        stats = imagedec.export_group_images(
            row["id"], params.get("start_ts"), params.get("end_ts"),
            params["target_dir"],
            _group_progress(progress, row["display_name"], i, len(groups)), cancel)
        for key in merged:
            merged[key] += int(stats.get(key) or 0)
    merged["target"] = params["target_dir"]
    return merged


def _media_export(job_id, params, progress, cancel):
    """导出某群某时间范围的原始媒体（图片解密/视频/文件），支持 kinds 过滤。"""
    gid = int(params.get("group_id") or 0)
    if not gid or not params.get("target_dir"):
        raise ValueError("缺少 group_id 或 target_dir")
    row = appdb.query_one("SELECT * FROM groups WHERE id=?", (gid,))
    if not row:
        raise ValueError("会话不存在")
    from wechat import bridge
    sub = bridge.backup_folder(row)
    target = os.path.join(params["target_dir"], sub)
    return media_resolve.export_group_media(
        gid, params.get("start_ts"), params.get("end_ts"), target,
        kinds=params.get("kinds"), progress=progress, cancel=cancel)


def _media_fetch(job_id, params, progress, cancel):
    """模拟微信客户端点开图片/播放视频/打开文件，触发下载原文件（增量）。"""
    from wechat import media_sync
    tr = StepTracker(progress, [("fetch", "模拟点开媒体触发下载")])
    tr.begin("fetch", done=0, total=0)
    try:
        result = media_sync.fetch_all(
            group_ids=params.get("group_ids"),
            days=int(params.get("days") or 30),
            max_per_group=int(params.get("max_per_group") or 120),
            include_files=bool(params.get("include_files", True)),
            background=params.get("background"),
            progress=lambda p: tr.update(**strip_steps(p)), cancel=cancel)
    except Exception as e:
        tr.done(f"失败：{str(e)[:200]}")
        raise
    if result.get("skipped"):
        tr.done(result.get("reason") or "已跳过")
    else:
        tr.done(f"处理 {result.get('groups', 0)} 个会话 · 点开 {result.get('clicked', 0)} 项 · "
                f"新落盘 {result.get('new_files', 0)} 个原文件")
    tr.finish(result=result)
    return result


def _report_all(job_id, params, progress, cancel):
    """一键生成全部周报：每个已纳管会话从最早一条消息到现在生成 1 份周报，旧的替换。

    - 逐会话串行（SQLite 单写，并发无收益）；每会话先删同类型旧报告再生成
    - use_llm 默认关闭：几百个会话逐个调 LLM 不现实
    - 进度：group / group_index / group_total + created / skipped / failed
    """
    from services import digest, scheduler
    use_llm = bool(params.get("use_llm", False))
    period = params.get("period", "week")
    groups = appdb.query("SELECT id, display_name FROM groups ORDER BY id")
    total = len(groups)
    stats = {"total": total, "created": 0, "skipped": 0, "failed": 0, "errors": []}
    if not total:
        raise ValueError("还没有纳管会话")
    if not _change_lock.acquire(blocking=False):
        raise RuntimeError("已有备份或删除任务在运行，请稍后重试")
    try:
        for i, g in enumerate(groups, 1):
            if cancel():
                stats["cancelled"] = True
                break
            name = g["display_name"]
            progress({"group": name, "group_index": i, "group_total": total,
                      "index": i, "total": total, "done": i - 1, **stats})
            span = appdb.query_one(
                "SELECT MIN(create_time) AS a FROM messages WHERE group_id=?", (g["id"],))
            if not span or not span["a"]:
                stats["skipped"] += 1
                continue
            try:
                with scheduler.app_context():
                    digest.generate_report(g["id"], int(span["a"]), appdb.now(), period, None,
                                           use_llm, None)
                stats["created"] += 1
            except Exception as e:
                stats["failed"] += 1
                if len(stats["errors"]) < 30:
                    stats["errors"].append({"group": name, "error": str(e)[:160]})
        progress({"group_total": total, "index": total, "total": total, "done": total, **stats})
        return stats
    finally:
        _change_lock.release()


def _hard_delete_multi(job_id, params, progress, cancel):
    """批量彻底删除：逐会话复用 run_hard_delete（每个会话各自校验确认名、备份、删除）。

    任何一个会话失败不中断其它会话；结果按会话汇总。
    """
    if not _change_lock.acquire(blocking=False):
        raise RuntimeError("已有备份或删除任务在运行，请稍后重试")
    try:
        items = params.get("items") or []
        total = len(items)
        if not total:
            raise ValueError("没有选择会话")
        target = params.get("target_dir")
        agg = {"deleted": 0, "messages_deleted": 0, "backed_up": 0, "failed": 0, "errors": []}
        for i, it in enumerate(items, 1):
            if cancel():
                agg["cancelled"] = True
                break
            name = it.get("confirm_name") or f"#{it.get('group_id')}"
            progress(_group_progress_dict(name, i, total, agg))
            try:
                r = hard_delete.run_hard_delete(
                    job_id, {"group_id": int(it["group_id"]), "confirm_name": it["confirm_name"],
                             "target_dir": target},
                    _group_progress(progress, name, i, total), cancel)
                agg["deleted"] += int(r.get("deleted") or 0)
                agg["messages_deleted"] += int(r.get("messages_deleted") or 0)
                agg["backed_up"] += int(r.get("backed_up") or 0)
            except Exception as e:
                agg["failed"] += 1
                if len(agg["errors"]) < 30:
                    agg["errors"].append({"group": name, "error": str(e)[:160]})
        # 全部失败：任务标记失败并把首个原因暴露出来（如确认名不匹配、微信未退出）
        if agg["failed"] and agg["failed"] >= total:
            first = agg["errors"][0]["error"] if agg["errors"] else "未知原因"
            raise RuntimeError(f"{total} 个会话全部失败：{first}")
        if agg["failed"]:
            agg["message"] = f"{agg['failed']} 个会话失败，详见任务中心"
        return agg
    finally:
        _change_lock.release()


def _group_progress_dict(name, index, total, stats):
    """给进度条一个「正在处理第 i/N 个会话」的快照（有 total 才不会走不定态）。"""
    return {"group": name, "group_index": index, "group_total": total,
            "index": index, "total": total, "done": index - 1, **stats}


def _image_key(job_id, params, progress, cancel):
    budget = int(params.get("timeout") or 180)
    tr = StepTracker(progress, [("scan", "扫描微信内存获取图片密钥")])
    tr.begin("scan", phase="exact")
    aes, xor = imagedec.ensure_key(None, refresh=True, timeout=budget,
                                   progress=lambda p: tr.update(**strip_steps(p)), cancel=cancel)
    if cancel and cancel():
        raise RuntimeError("已取消")
    if not aes:
        raise RuntimeError(imagedec.HINT)
    result = {"masked": aes[:4] + "***" + aes[-2:], "xor": xor}
    tr.done("已获取并缓存")
    tr.finish(result=result)
    return result


def _cancel_check(job_id):
    row = appdb.query_one("SELECT cancel_requested FROM jobs WHERE id=?", (job_id,))
    return bool(row and row["cancel_requested"])


def _run(job_id, kind, params):
    appdb.update_job(job_id, state="running", started_at=appdb.now())
    last = {}

    def progress(payload):
        nonlocal last
        if isinstance(payload, dict):
            last = dict(payload)
        appdb.update_job(job_id, progress=payload)

    try:
        result = _handler(kind)(job_id, params, progress, lambda: _cancel_check(job_id))
        final = {"result": result}
        for key in ("steps", "step", "step_label", "step_index", "step_total",
                    "elapsed", "group", "group_index", "group_total", "finished"):
            if key in last:
                final[key] = last[key]
        appdb.update_job(job_id, state="completed", ended_at=appdb.now(), message="完成", progress=final)
    except Exception as e:
        detail = str(e)
        snapshot = fail_snapshot(last, detail)
        where = ""
        if snapshot.get("failed_step") and snapshot.get("step_index"):
            where = f"第 {snapshot['step_index']}/{snapshot.get('step_total')} 步「{snapshot['failed_step']}」"
        msg = (where + "失败：" if where else "") + detail + f"\n{traceback.format_exc()[-1500:]}"
        appdb.update_job(job_id, state="failed", ended_at=appdb.now(), message=msg,
                         progress=snapshot or last or {})


def submit(kind, params):
    job_id = appdb.create_job(kind, params)
    _executor.submit(_run, job_id, kind, params)
    return job_id


def cancel(job_id):
    appdb.update_job(job_id, cancel_requested=1)


def _recover_orphans():
    # 服务重启后，上次残留的 running / queued 任务都不会再推进（executor 已重建），
    # 统一标记为失败。否则若 6 点提交后、真正开跑前进程退出，任务会永远停在 queued，
    # 而 _tick 与 /api/schedule/run 的"已有定时任务在运行"检查会被它永久挡住，导致后续
    # 每天 6 点的同步、总结、推送全部静默失效。
    for row in appdb.query("SELECT id FROM jobs WHERE state IN ('running','queued')"):
        appdb.update_job(row["id"], state="failed", ended_at=appdb.now(),
                         message="服务重启，任务中断")


_recover_orphans()
