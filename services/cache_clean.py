import os

from core import appdb, paths
from core.progress import StepTracker
from services import quarantine
from wechat import bridge, media_index


def run_cache_clean(job_id, params, progress=None, cancel_check=None):
    raw_gid = params.get("group_id")
    group_id = int(raw_gid) if raw_gid else None
    dry_run = bool(params.get("dry_run"))
    include_global = bool(params.get("include_global", True))

    tr = StepTracker(progress, [
        ("scan", "扫描可清理缓存"),
        ("delete", "清理缓存文件"),
    ])
    tr.begin("scan")
    items = media_index.cache_inventory(group_id)
    if not include_global:
        items = [i for i in items if i["note"] != "全局缓存"]
    stats = {"count": len(items), "bytes": sum(i["size"] for i in items), "deleted": 0, "blocked": 0, "dry_run": dry_run}
    tr.done(f"发现 {len(items)} 个文件 · {stats['bytes']/1024**2:.1f} MB",
            count=len(items), bytes=stats["bytes"], stats=stats)

    if dry_run:
        tr.skip("delete", "预演不删除")
        tr.finish(stats=stats)
        return stats
    if appdb.get_setting("allow_delete", "0") != "1":
        raise RuntimeError("清理缓存会删除文件，需先到「设置」页打开「允许删除」开关后再试。")
    bridge.ensure_wechat_closed_for_delete()

    tr.begin("delete", done=0, total=len(items))
    run_id = "c" + job_id
    for idx, item in enumerate(items, 1):
        if cancel_check and cancel_check():
            break
        p = item["path"]
        if not os.path.isfile(p):
            continue
        try:
            sha = quarantine.sha256_file(p)
            quarantine.quarantine_file(p, run_id, sha, item["size"])
            stats["deleted"] += 1
        except Exception:
            stats["blocked"] += 1
        if idx % 20 == 0:
            tr.update(done=idx, total=len(items), stats=stats)
    tr.done(f"已删除 {stats['deleted']} 个 · 失败 {stats['blocked']} 个",
            done=len(items), total=len(items), stats=stats)
    tr.finish(stats=stats)
    return stats
