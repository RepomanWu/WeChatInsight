import json
import os
import shutil
import uuid

from core import appdb, paths
from core.progress import StepTracker
from services import handoff, quarantine
from wechat import bridge, imagedec, media_index

# 备份时自动跳过的“无预览价值”特殊格式（WXAM 动图 / WXGF 表情等），浏览器无法直接预览
UNPREVIEWABLE_EXTS = ("wxgf", "bin")


def estimate(items):
    return {
        "count": len(items),
        "bytes": sum(int(i.get("size") or 0) for i in items),
        "missing": sum(1 for i in items if not i.get("abs_path") or not os.path.isfile(i.get("abs_path") or "")),
    }


def run_backup(job_id, params, progress=None, cancel_check=None):
    group_id = int(params["group_id"])
    group = appdb.query_one("SELECT * FROM groups WHERE id=?", (group_id,))
    if not group:
        raise ValueError("群组不存在")
    target = os.path.abspath(params["target_dir"])
    cloud = os.path.abspath(params["cloud_dir"]) if params.get("cloud_dir") else ""
    if not params.get("target_dir"):
        raise ValueError("请填写本地备份目录")
    if params.get("delete_after_cloud") and not cloud:
        raise ValueError("启用云交接删除时必须填写云同步目录")
    kinds = params.get("kinds") or ["image", "file", "video"]
    start_ts = params.get("start_ts")
    end_ts = params.get("end_ts")
    dry_run = bool(params.get("dry_run"))
    delete_local = bool(params.get("delete_after_local"))
    delete_cloud = bool(params.get("delete_after_cloud")) and bool(params.get("cloud_confirmed"))

    tr = StepTracker(progress, [
        ("scan", "扫描待备份媒体"),
        ("key", "准备图片解密密钥"),
        ("copy", "备份媒体文件"),
        ("prune", "清理空目录"),
        ("delete", "删除本机媒体文件"),
    ])
    tr.begin("scan", group=group["display_name"])

    if not dry_run:
        os.makedirs(target, exist_ok=True)
        free = shutil.disk_usage(target).free
    else:
        free = None

    include_unverified = bool(params.get("include_unverified", False))
    # 备份只保留可预览的原图：跳过微信的 _t 缩略图（_h 为高清原图，需保留）。
    items = media_index.inventory(group_id, start_ts, end_ts, kinds, include_thumbnails=False,
                                  include_unverified=include_unverified)
    est = estimate(items)
    if not dry_run and free is not None and free < est["bytes"] * 2:
        raise RuntimeError(f"目标磁盘空间不足：需要约 {est['bytes']*2/1024**3:.1f} GB，可用 {free/1024**3:.1f} GB")
    tr.done(f"发现 {len(items)} 个文件", count=len(items), bytes=est["bytes"], group=group["display_name"])

    run_id = "b" + uuid.uuid4().hex[:10]
    appdb.execute(
        "INSERT INTO backup_runs(id, job_id, group_id, target_dir, cloud_dir, dry_run, stats_json, state, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (run_id, job_id, group_id, target, cloud, 1 if dry_run else 0,
         json.dumps({**est, "folder": bridge.backup_folder(group), "type_label": bridge.chat_type_label(group.get("chat_type"))},
                    ensure_ascii=False), "running", appdb.now()),
    )

    stats = {"discovered": len(items), "verified": 0, "skipped": 0, "failed": 0,
             "bytes": 0, "deleted": 0, "handed_off": 0, "dry_run": dry_run,
             "skipped_unpreviewable": 0}
    total = len(items)
    # 备份目录：<备份根>/<类型：群聊|私聊|客服|公众号>/<会话名>/<YYYY-MM>/<images|files|videos>
    folder = bridge.backup_folder(group)
    cloud_folder = folder

    # 图片 .dat 需解密成可预览格式后再备份（不再复制原始 .dat）。
    # 提前准备密钥：命中缓存则直接用；否则仅当微信在运行时才尝试从内存提取，
    # 避免微信未运行时长时间空转。取不到密钥时逐文件跳过并记录，不会写入 .dat。
    aes, xor = imagedec.cached_keys()
    first_dat = None
    if not dry_run:
        tr.begin("key")
        first_dat = next((i["abs_path"] for i in items
                          if i.get("kind") == "image"
                          and str(i.get("abs_path") or "").lower().endswith(".dat")
                          and os.path.isfile(i["abs_path"])), None)
        if first_dat and not imagedec._valid(aes, imagedec._find_probe(first_dat)) and bridge.wechat_running():
            try:
                aes, xor = imagedec.ensure_key(first_dat, refresh=True, timeout=60)
            except Exception:
                pass
        tr.done("密钥已就绪" if aes else "未获取到密钥，加密图片将跳过")
    else:
        tr.skip("key", "预演不读取密钥")

    tr.begin("copy", done=0, total=total)
    for idx, item in enumerate(items, 1):
        if cancel_check and cancel_check():
            break
        src = item.get("abs_path")
        if not src or not os.path.isfile(src):
            stats["skipped"] += 1
            _add_item(run_id, item, "missing_source", None, None, "源文件不存在")
            continue
        if not item.get("verified", True) and not params.get("include_unverified", False):
            stats["skipped"] += 1
            _add_item(run_id, item, "unverified", None, None, item.get("note") or "未验证")
            continue
        # 智能跳过：WXAM/WXGF 动图/表情等特殊格式，浏览器无法预览，备份无价值
        if item.get("kind") == "image" and params.get("skip_unpreviewable", True):
            if imagedec.sniff_decrypted_ext(src) in UNPREVIEWABLE_EXTS:
                stats["skipped"] += 1
                stats["skipped_unpreviewable"] += 1
                _add_item(run_id, item, "skipped_special", None, None,
                          "特殊格式（WXAM 动图/表情），浏览器无法预览，已跳过")
                continue
        if dry_run:
            stats["verified"] += 1
            stats["bytes"] += item["size"]
            _add_item(run_id, item, "planned", None, None, "")
            if idx % 5 == 0 or idx == total:
                tr.update(done=idx, total=total, stats=stats)
            continue
        try:
            dest_dir = os.path.join(target, folder, item["month"], item["kind"])
            os.makedirs(dest_dir, exist_ok=True)
            # 旧版本把所有会话平铺在备份根目录下；按新目录找不到时再看一眼旧位置，
            # 命中就视为「已备份」，避免升级后把已经备份过的文件再复制一遍。
            legacy_dir = os.path.join(target, group["slug"], item["month"], item["kind"])
            sha = quarantine.sha256_file(src)
            # 图片 .dat：解密为可直接预览的 jpg/png/gif/webp 再落盘，绝不保存原始 .dat
            if item.get("kind") == "image" and str(src).lower().endswith(".dat"):
                try:
                    with open(src, "rb") as f:
                        raw_dat = f.read()
                    out, ext = imagedec.decrypt_bytes(raw_dat, aes, xor)
                except Exception:
                    stats["skipped"] += 1
                    stats["skipped_unpreviewable"] += 1
                    _add_item(run_id, item, "skipped_special", None, None,
                              "缺少解密密钥或解密失败，已跳过原始 .dat（可在微信中打开图片后重试）")
                    continue
                if not out or ext not in ("jpg", "png", "gif", "webp"):
                    stats["skipped"] += 1
                    stats["skipped_unpreviewable"] += 1
                    _add_item(run_id, item, "skipped_special", None, None,
                              "特殊格式或无有效内容（无法预览），已跳过")
                    continue
                base_name = os.path.splitext(item["name"])[0]
                dest = os.path.join(dest_dir, base_name + "." + ext)
                if _same_image(dest, len(out)) or _same_image(os.path.join(legacy_dir, base_name + "." + ext), len(out)):
                    stats["skipped"] += 1
                    _add_item(run_id, item, "verified", dest, sha, "已存在")
                    continue
                if os.path.exists(dest):
                    dest = os.path.join(dest_dir, base_name + "." + sha[:8] + "." + ext)
                part = dest + ".part"
                with open(part, "wb") as fo:
                    fo.write(out)
                os.replace(part, dest)
                if os.path.getsize(dest) != len(out):
                    raise RuntimeError("落盘校验失败")
                stats["verified"] += 1
                stats["bytes"] += len(out)
                cloud_path = ""
                if cloud:
                    cloud_path = handoff.handoff_file(dest, cloud, cloud_folder, item["month"], item["kind"], os.path.basename(dest), sha)
                    stats["handed_off"] += 1
                _add_item(run_id, item, "verified", dest, sha, "", cloud_path)
                if idx % 5 == 0 or idx == total:
                    tr.update(done=idx, total=total, stats=stats)
                continue
            dest = os.path.join(dest_dir, item["name"])
            if os.path.exists(dest):
                if os.path.getsize(dest) == item["size"] and quarantine.sha256_file(dest) == sha:
                    stats["skipped"] += 1
                    _add_item(run_id, item, "verified", dest, sha, "已存在")
                    continue
                base, ext = os.path.splitext(item["name"])
                dest = os.path.join(dest_dir, f"{base}.{sha[:8]}{ext}")
            elif _same_file(os.path.join(legacy_dir, item["name"]), item["size"], sha):
                # 旧平铺目录里已有同一份文件：直接复用，不再复制
                stats["skipped"] += 1
                _add_item(run_id, item, "verified", os.path.join(legacy_dir, item["name"]), sha, "已存在（旧目录）")
                continue
            _copy_verify(src, dest, sha)
            stats["verified"] += 1
            stats["bytes"] += item["size"]
            cloud_path = ""
            if cloud:
                cloud_path = handoff.handoff_file(dest, cloud, cloud_folder, item["month"], item["kind"], os.path.basename(dest), sha)
                stats["handed_off"] += 1
            _add_item(run_id, item, "verified", dest, sha, "", cloud_path)
        except Exception as e:
            stats["failed"] += 1
            _add_item(run_id, item, "failed", None, None, str(e))
        if idx % 5 == 0 or idx == total:
            tr.update(done=idx, total=total, stats=stats)

    tr.done(f"成功 {stats['verified']} · 跳过 {stats['skipped']} · 失败 {stats['failed']}",
            done=total, total=total, stats=stats)

    if not dry_run:
        # 清理因图片跳过/失败而留下的空目录（如 .../<类型>/<会话>/<月>/image）
        tr.begin("prune")
        _prune_empty_dirs(os.path.join(target, folder))
        tr.done()
    else:
        tr.skip("prune", "预演不清理")

    if dry_run:
        with open(os.path.join(paths.DATA_DIR, f"plan-{run_id}.json"), "w", encoding="utf-8") as f:
            json.dump({"run_id": run_id, "group": group["display_name"], "stats": stats,
                       "items": [{k: v for k, v in i.items() if k != "abs_path"} for i in items]}, f, ensure_ascii=False, indent=2)

    if not dry_run and (delete_local or delete_cloud):
        tr.begin("delete")
        if bridge.wechat_running():
            stats["delete_blocked"] = "微信正在运行"
            tr.done("微信正在运行，跳过删除")
        else:
            rows = appdb.query("SELECT * FROM backup_items WHERE run_id=? AND status='verified'", (run_id,))
            del_total = len(rows)
            for i, row in enumerate(rows, 1):
                if cancel_check and cancel_check():
                    tr.done("已取消")
                    break
                if delete_cloud and not row["cloud_path"]:
                    continue
                try:
                    src_abs = os.path.join(paths.account_root(), row["rel_source"])
                    if not os.path.isfile(src_abs):
                        continue
                    if quarantine.sha256_file(src_abs) != row["sha256"]:
                        continue
                    quarantine.quarantine_file(src_abs, run_id, row["sha256"], row["size"] or 0)
                    appdb.execute("UPDATE backup_items SET status='quarantined' WHERE id=?", (row["id"],))
                    stats["deleted"] += 1
                except Exception:
                    stats["failed"] += 1
                if i % 5 == 0 or i == del_total:
                    tr.update(done=i, total=del_total, stats=stats)
            else:
                tr.done(f"删除 {stats['deleted']} 个", done=del_total, total=del_total, stats=stats)
    else:
        tr.skip("delete", "未启用删除本机媒体")

    state = "completed" if stats["failed"] == 0 else "partial"
    stats["folder"] = folder
    stats["type_label"] = bridge.chat_type_label(group.get("chat_type"))
    appdb.execute("UPDATE backup_runs SET stats_json=?, state=? WHERE id=?", (json.dumps(stats, ensure_ascii=False), state, run_id))
    tr.finish(stats=stats)
    return {"run_id": run_id, **stats}


def _prune_empty_dirs(root):
    if not root or not os.path.isdir(root):
        return
    for dirpath, _, _ in os.walk(root, topdown=False):
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
        except OSError:
            pass


def _same_file(path, size, sha):
    """路径存在且大小、哈希都与源一致。"""
    try:
        return os.path.getsize(path) == size and quarantine.sha256_file(path) == sha
    except OSError:
        return False


def _same_image(path, length):
    """解密后的图片已存在且大小一致（图片无法用源 .dat 的哈希比对）。"""
    try:
        return os.path.getsize(path) == length
    except OSError:
        return False


def _copy_verify(src, dest, sha):
    part = dest + ".part"
    h = __import__("hashlib").sha256()
    with open(src, "rb") as fi, open(part, "wb") as fo:
        while True:
            b = fi.read(1024 * 1024)
            if not b:
                break
            h.update(b)
            fo.write(b)
    if h.hexdigest() != sha:
        os.remove(part)
        raise RuntimeError("复制过程校验失败")
    os.replace(part, dest)
    if quarantine.sha256_file(dest) != sha:
        raise RuntimeError("落盘校验失败")


def _add_item(run_id, item, status, dest, sha, error, cloud_path=""):
    appdb.execute(
        "INSERT INTO backup_items(run_id, kind, rel_source, chat_username, msg_md5, size, sha256, dest_path, cloud_path, status, error, verified_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, item["kind"], item["rel_source"], item.get("chat_username", ""), item.get("msg_md5", ""),
         item.get("size", 0), sha, dest or "", cloud_path, status, error, appdb.now() if status == "verified" else None),
    )


def list_runs(limit=50):
    return appdb.query(
        "SELECT r.*, g.display_name, g.chat_type, g.slug FROM backup_runs r "
        "LEFT JOIN groups g ON g.id=r.group_id ORDER BY r.created_at DESC LIMIT ?",
        (limit,),
    )


def run_detail(run_id):
    run = appdb.query_one("SELECT r.*, g.display_name FROM backup_runs r LEFT JOIN groups g ON g.id=r.group_id WHERE r.id=?", (run_id,))
    items = appdb.query("SELECT * FROM backup_items WHERE run_id=? ORDER BY id", (run_id,))
    return run, items
