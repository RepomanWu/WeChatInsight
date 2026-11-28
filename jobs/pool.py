import traceback
from concurrent.futures import ThreadPoolExecutor

from core import appdb
from core.progress import StepTracker, fail_snapshot, strip_steps
from services import backup, cache_clean, hard_delete, scheduler
from wechat import imagedec, ingest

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
        "image_key": _image_key,
        "schedule_run": _schedule_run,
        "report_all": _report_all,
    }[kind]


def _sync(job_id, params, progress, cancel):
    result = ingest.sync_group(int(params["group_id"]), progress, cancel)
    return result


def _sync_all(job_id, params, progress, cancel):
    return ingest.sync_all(progress, cancel, params.get("group_ids"))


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
    # 服务重启后，上次残留的 running 任务不会再推进，标记为失败，避免阻塞新的同步任务
    for row in appdb.query("SELECT id FROM jobs WHERE state='running'"):
        appdb.update_job(row["id"], state="failed", ended_at=appdb.now(), message="服务重启，任务中断")


_recover_orphans()
