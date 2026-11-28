"""彻底删除本机会话数据。

流程（严格顺序，任何一步失败即中止，绝不半途删除）：
1. 校验「允许彻底删除」开关、会话名二次确认、微信必须完全退出、必须填写备份目录；
2. 收集该会话全部本机媒体（attach 目录整棵 + 消息匹配到的 file/video）；
3. 强制备份到指定目录并逐个 SHA-256 校验，全部成功才继续；
4. 永久删除本机媒体文件（os.remove，不进隔离区）；
5. 删除本工具 app.db 中该会话的入库数据（messages/sync_state/topics/groups）；
6. 尽力删除解密副本中的该会话明文表（Msg_<md5>，仅工具自己的解密副本）；
7. 写审计日志。

重要边界：微信的聊天文字保存在加密 db_storage，本工具无法安全修改；
文字记录仍需用户在微信客户端「清空聊天记录」。本功能只清除本机媒体、工具入库数据与解密副本明文表。
"""

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import uuid

from core import appdb, paths
from core.progress import StepTracker
from services import quarantine
from wechat import bridge, media_index


def _group(group_id):
    g = appdb.query_one("SELECT * FROM groups WHERE id=?", (int(group_id),))
    if not g:
        raise ValueError("会话不存在")
    return g


def _collect_targets(group):
    """返回该会话所有本机媒体文件（去重）。"""
    account = os.path.realpath(paths.account_root())
    targets = {}

    # 1) attach 目录整棵树（图片/缩略图等，按 md5_username 归属该会话，可整棵清除）
    attach_root = os.path.join(account, "msg", "attach", group["md5_username"])
    if os.path.isdir(attach_root):
        for dirpath, _, files in os.walk(attach_root):
            for fn in files:
                p = os.path.realpath(os.path.join(dirpath, fn))
                if not p.startswith(account + os.sep):
                    continue
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                targets[p] = {"abs_path": p, "size": st.st_size, "kind": "attach",
                              "rel_source": os.path.relpath(p, account)}

    # 2) 通过消息匹配到的 file / video（msg/file、msg/video 为多会话共享目录，只能按文件精确删除）
    for kind in ("file", "video"):
        try:
            items = media_index.inventory(group["id"], None, None, (kind,), include_unverified=False)
        except Exception:
            items = []
        for it in items:
            # 只处理能确认归属本会话的媒体。共享目录（msg/video、msg/file）中未匹配到
            # 本会话消息的“未验证”视频会被 inventory 归到每个会话名下，若不过滤会导致
            # 各会话统计完全相同，且彻底删除时会误删其它会话的共享视频。
            if not it.get("verified", True):
                continue
            p = it.get("abs_path")
            if not p or not os.path.isfile(p):
                continue
            rp = os.path.realpath(p)
            if not rp.startswith(account + os.sep):
                continue
            targets[rp] = {"abs_path": rp, "size": int(it.get("size") or 0), "kind": kind,
                           "rel_source": it.get("rel_source") or os.path.relpath(rp, account)}
    return list(targets.values())


def _decrypted_message_dbs():
    root = os.path.join(paths.decrypted_db_root(), "message")
    if not os.path.isdir(root):
        return []
    return [os.path.join(root, n) for n in os.listdir(root)
            if n.startswith("message_") and n.endswith(".db")]


def _decrypted_shards_with(table):
    out = []
    for dbp in _decrypted_message_dbs():
        try:
            con = sqlite3.connect(dbp)
            hit = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            con.close()
            if hit:
                out.append(os.path.basename(dbp))
        except Exception:
            pass
    return out


def _drop_decrypted_tables(table):
    n = 0
    for dbp in _decrypted_message_dbs():
        try:
            con = sqlite3.connect(dbp)
            hit = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if hit:
                con.execute('DROP TABLE IF EXISTS "%s"' % table)
                con.commit()
                n += 1
            con.close()
        except Exception:
            pass
    return n


def preview(group_id):
    g = _group(group_id)
    targets = _collect_targets(g)
    by_kind = {}
    total = 0
    for t in targets:
        by_kind[t["kind"]] = by_kind.get(t["kind"], 0) + 1
        total += int(t["size"] or 0)
    msg_count = appdb.query_one("SELECT COUNT(*) AS n FROM messages WHERE group_id=?", (g["id"],))["n"]
    return {
        "group": {"id": g["id"], "display_name": g["display_name"], "username": g["username"],
                  "chat_type": g["chat_type"], "md5": g["md5_username"]},
        "media": {"count": len(targets), "bytes": total, "by_kind": by_kind},
        "messages": msg_count,
        "decrypted_table": g["table_name"],
        "decrypted_shards": _decrypted_shards_with(g["table_name"]),
        "wechat_running": bridge.wechat_running(),
        "allow_hard_delete": appdb.get_setting("allow_hard_delete", "0") == "1",
    }


def _copy_verify(src, dest, sha):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    part = dest + ".part"
    h = hashlib.sha256()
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


def _force_remove(path):
    """清除只读属性后永久删除单个文件。

    微信的本机媒体文件大多带 FILE_ATTRIBUTE_READONLY，直接 os.remove 会抛
    PermissionError [WinError 5]，导致“删除失败、文件仍在”。这里先 chmod 去掉
    只读位再删除；对目录不可删的情况由 _prune_empty_dirs 单独处理。
    """
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    os.remove(path)


def _prune_empty_dirs(root):
    if not os.path.isdir(root):
        return
    for dirpath, _, _ in os.walk(root, topdown=False):
        try:
            if not os.listdir(dirpath):
                try:
                    os.chmod(dirpath, stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
                os.rmdir(dirpath)
        except OSError:
            pass


def _audit(entry):
    try:
        p = os.path.join(paths.LOG_DIR, "hard_delete.log")
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def run_hard_delete(job_id, params, progress=None, cancel_check=None):
    group_id = int(params["group_id"])
    g = _group(group_id)
    tr = StepTracker(progress, [
        ("check", "校验并收集本机媒体"),
        ("backup", "强制备份并逐个校验"),
        ("delete", "永久删除本机媒体"),
        ("decrypted", "删除解密副本明文表"),
        ("db", "清除入库数据"),
        ("cleanup", "清理临时备份"),
        ("audit", "写入审计日志"),
    ])
    tr.begin("check", group=g["display_name"])

    if appdb.get_setting("allow_hard_delete", "0") != "1":
        raise RuntimeError("彻底删除功能未启用：请先到「设置」页打开「允许彻底删除」开关。")
    confirm = (params.get("confirm_name") or "").strip()
    if confirm != (g["display_name"] or "").strip():
        raise RuntimeError("会话名确认不匹配，已中止。请准确输入完整会话名称后再试。")
    target_dir = (params.get("target_dir") or "").strip()
    if not target_dir:
        raise RuntimeError("必须填写本地备份目录：彻底删除前会先强制备份并校验。")
    bridge.ensure_wechat_closed_for_delete()

    targets = _collect_targets(g)
    stats = {
        "media_total": len(targets),
        "media_bytes": sum(int(t["size"] or 0) for t in targets),
        "backed_up": 0, "backup_failed": 0,
        "deleted": 0, "delete_failed": 0,
        "messages_deleted": 0, "decrypted_dropped": 0,
        "target_dir": os.path.abspath(target_dir),
    }
    tr.done(f"媒体 {len(targets)} 个 · {stats['media_bytes']/1024**2:.1f} MB",
            media_total=len(targets), media_bytes=stats["media_bytes"], group=g["display_name"])
    run_id = "h" + uuid.uuid4().hex[:10]
    backup_dir = os.path.join(os.path.abspath(target_dir), bridge.backup_folder(g), "hard-delete-" + run_id)

    # ---- Step 1: 强制备份 + 逐个校验（全成功才继续，否则一个都不删） ----
    verified = []
    total = len(targets)
    tr.begin("backup", done=0, total=total, stats=stats)
    for idx, t in enumerate(targets, 1):
        if cancel_check and cancel_check():
            raise RuntimeError("已取消")
        src = t["abs_path"]
        if not os.path.isfile(src):
            continue
        dest = os.path.join(backup_dir, t["rel_source"])
        try:
            sha = quarantine.sha256_file(src)
            _copy_verify(src, dest, sha)
            stats["backed_up"] += 1
            verified.append(t)
        except Exception:
            stats["backup_failed"] += 1
        if idx % 5 == 0 or idx == total:
            tr.update(phase="backup", done=idx, total=total, stats=stats)

    if stats["backup_failed"] > 0:
        # 备份失败即中止（未删除任何数据），清掉这份不完整的临时备份
        try:
            shutil.rmtree(backup_dir, ignore_errors=True)
        except Exception:
            pass
        _audit({"ts": appdb.now(), "job_id": job_id, "group": g["display_name"], "aborted": "backup_failed",
                "stats": stats})
        raise RuntimeError("备份校验失败 %d 个文件，已中止删除（未删除任何数据）。" % stats["backup_failed"])
    tr.done(f"备份 {stats['backed_up']} 个文件", done=total, total=total, stats=stats)

    # ---- Step 2: 永久删除本机媒体 ----
    delete_error_samples = []
    tr.begin("delete", done=0, total=len(verified), stats=stats)
    for idx, t in enumerate(verified, 1):
        src = t["abs_path"]
        if not os.path.isfile(src):
            continue
        try:
            _force_remove(src)
            stats["deleted"] += 1
        except Exception as e:
            stats["delete_failed"] += 1
            if len(delete_error_samples) < 20:
                delete_error_samples.append({"path": t.get("rel_source") or src, "error": str(e)})
        if idx % 5 == 0 or idx == len(verified):
            tr.update(phase="delete", done=idx, total=len(verified), stats=stats)
    if delete_error_samples:
        stats["delete_error_samples"] = delete_error_samples
    tr.done(f"删除 {stats['deleted']} 个 · 失败 {stats['delete_failed']} 个",
            done=len(verified), total=len(verified), stats=stats)
    _prune_empty_dirs(os.path.join(paths.account_root(), "msg", "attach", g["md5_username"]))

    # ---- Step 3: 尽力删除解密副本中的明文表 ----
    tr.begin("decrypted")
    try:
        stats["decrypted_dropped"] = _drop_decrypted_tables(g["table_name"])
    except Exception:
        stats["decrypted_dropped"] = 0
    tr.done(f"清理 {stats['decrypted_dropped']} 个分片表")

    # ---- Step 4: 删除 app.db 中该会话入库数据 ----
    tr.begin("db")
    stats["messages_deleted"] = appdb.query_one(
        "SELECT COUNT(*) AS n FROM messages WHERE group_id=?", (g["id"],))["n"]
    appdb.execute("DELETE FROM messages WHERE group_id=?", (g["id"],))
    appdb.execute("DELETE FROM sync_state WHERE group_id=?", (g["id"],))
    appdb.execute("DELETE FROM topics WHERE group_id=?", (g["id"],))
    appdb.execute("DELETE FROM groups WHERE id=?", (g["id"],))
    try:
        appdb.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    except Exception:
        pass
    tr.done(f"删除消息 {stats['messages_deleted']} 条")

    # ---- 清理临时备份：强制备份仅用于删除前校验。全部删除成功后，按用户要求
    # 不再保留这份原始副本（含其中的 .dat）；若有删除失败则保留备份以保护未删数据。 ----
    tr.begin("cleanup")
    if stats["delete_failed"] == 0:
        try:
            shutil.rmtree(backup_dir, ignore_errors=True)
            _prune_empty_dirs(os.path.join(os.path.abspath(target_dir), bridge.backup_folder(g)))
            stats["backup_kept"] = False
        except Exception:
            stats["backup_kept"] = True
    else:
        stats["backup_kept"] = True
    tr.done("已清理" if not stats["backup_kept"] else "存在删除失败，保留临时备份")

    result = {"run_id": run_id, "group": g["display_name"], **stats}
    tr.begin("audit")
    _audit({"ts": appdb.now(), "job_id": job_id, "group": g["display_name"], "ok": True, "stats": result})
    tr.done()
    tr.finish(result=result)
    return result
