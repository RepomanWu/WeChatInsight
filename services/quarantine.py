import hashlib
import json
import os
import shutil
import uuid

from core import appdb, paths


def sha256_file(path, chunk=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def quarantine_file(path, run_id, sha, size):
    base = os.path.join(paths.QUARANTINE_DIR, run_id)
    try:
        rel = os.path.relpath(path, paths.account_root())
    except Exception:
        rel = os.path.basename(path)
    if rel.startswith("..") or os.path.isabs(rel):
        rel = os.path.join("_external", uuid.uuid4().hex[:8], os.path.basename(path))
    dest = os.path.join(base, rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.exists(dest):
        dest = dest + "." + uuid.uuid4().hex[:6]
    shutil.move(path, dest)
    retention = int(paths.CFG.get("quarantine_retention_days") or 7)
    purge_after = appdb.now() + retention * 86400
    appdb.execute(
        "INSERT INTO quarantine(run_id, original_path, quarantine_path, sha256, size, state, purge_after) VALUES(?,?,?,?,?,?,?)",
        (run_id, path, dest, sha, size, "quarantined", purge_after),
    )
    return dest


def list_quarantine(limit=None):
    sql = "SELECT * FROM quarantine WHERE state != 'purged' ORDER BY purge_after ASC"
    if limit:
        return appdb.query(sql + " LIMIT ?", (int(limit),))
    return appdb.query(sql)


def summary():
    """隔离区概览：总项数、总大小、已到期可清理项数。用于页面概览，避免渲染超大列表。"""
    row = appdb.query_one(
        "SELECT COUNT(*) AS n, COALESCE(SUM(size),0) AS b FROM quarantine WHERE state != 'purged'")
    now = appdb.now()
    due = appdb.query_one(
        "SELECT COUNT(*) AS n FROM quarantine WHERE state='quarantined' AND purge_after <= ?", (now,))
    return {"count": int(row["n"] or 0), "bytes": int(row["b"] or 0), "due": int(due["n"] or 0)}


def purge_item(qid):
    row = appdb.query_one("SELECT * FROM quarantine WHERE id=?", (qid,))
    if not row or row["state"] == "purged":
        return False
    if not os.path.isfile(row["quarantine_path"]):
        appdb.execute("UPDATE quarantine SET state='blocked', purged_at=? WHERE id=?", (appdb.now(), qid))
        return False
    if sha256_file(row["quarantine_path"]) != row["sha256"]:
        appdb.execute("UPDATE quarantine SET state='blocked', purged_at=? WHERE id=?", (appdb.now(), qid))
        return False
    os.remove(row["quarantine_path"])
    appdb.execute("UPDATE quarantine SET state='purged', purged_at=? WHERE id=?", (appdb.now(), qid))
    return True


def purge_due(force=False):
    now = appdb.now()
    rows = appdb.query("SELECT * FROM quarantine WHERE state='quarantined'")
    n = 0
    for r in rows:
        if force or (r["purge_after"] and r["purge_after"] <= now):
            if purge_item(r["id"]):
                n += 1
    return n
