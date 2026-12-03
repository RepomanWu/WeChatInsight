import json
import os
import re
import shutil
import zipfile
from datetime import datetime

from core import appdb, paths

SAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe(s):
    return (SAFE.sub("_", s or "").strip()[:50] or "report")


def _folder_slug(group, period):
    """报告目录名 <会话slug>_<period>；同名会话（如两个人都叫张伟）加 _g<id> 后缀防冲突。"""
    base = f"{_safe(group['slug'])}_{period}"
    dupes = appdb.query_one("SELECT COUNT(*) AS n FROM groups WHERE slug=?", (group["slug"],))["n"]
    return base if dupes <= 1 else f"{base}_g{group['id']}"


def _delete_same(group_id, period):
    """删掉同会话同类型的旧报告（记录 + 目录）：每个会话每种类型只保留最新一份。

    会话可能被删除后重加（group_id 变化但显示名相同），旧 group_id 的 reports 行会变
    成孤儿：同名 slug 的报告不清理，下次 INSERT 会撞 UNIQUE 约束导致该群日报生成失败
    并被静默跳过。因此除了按 group_id 清理，还要把将要写入的 slug 对应残留行一并清掉。
    """
    rows = appdb.query("SELECT id, dir_path FROM reports WHERE group_id=? AND period_type=?",
                       (group_id, period))
    group = appdb.query_one("SELECT slug FROM groups WHERE id=?", (group_id,))
    target_ids = {r["id"] for r in rows}
    if group:
        slug = f"{_safe(group['slug'])}_{period}"
        for r in appdb.query("SELECT id, dir_path FROM reports WHERE slug=?", (slug,)):
            if r["id"] not in target_ids:
                rows.append(r)
                target_ids.add(r["id"])
    root = os.path.abspath(paths.CFG["report_root"])
    for r in rows:
        p = os.path.abspath(r["dir_path"] or "")
        if p and p.startswith(root) and os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
    if rows:
        ids = ",".join("?" * len(rows))
        appdb.execute(f"DELETE FROM reports WHERE id IN ({ids})", tuple(r["id"] for r in rows))
    return len(rows)


def save(data, html, md, source, replace=True):
    """落盘一份报告并入库。

    replace=True（默认）：先删同会话同类型的旧报告，保证「每会话每类型只留最新」。
    目录：<report_root>/<YYYY-MM>/<会话slug>_<period>/，按年-月分文件夹。
    """
    group = data["group"]
    period = data["period_type"]
    if replace:
        _delete_same(group["id"], period)
    slug = _folder_slug(group, period)
    root = paths.CFG["report_root"]
    folder = os.path.join(root, datetime.now().strftime("%Y-%m"), slug)
    os.makedirs(folder, exist_ok=True)
    meta = {
        "slug": slug, "group_id": group["id"], "group_name": group["display_name"],
        "period_type": period, "period_start": data["start_label"], "period_end": data["end_label"],
        "title": data["title"], "summary": data["llm_text"] or data["rule_summary"],
        "stats": {"total": data["total"], "senders": data["sender_count"], "topics": len(data["topics"])},
        "llm_used": data["llm_used"], "created_at": data["generated_at"],
    }
    with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as f:
        json.dump({**meta, "data": data}, f, ensure_ascii=False, indent=2)
    with open(os.path.join(folder, "report.html"), "w", encoding="utf-8") as f:
        f.write(html)
    with open(os.path.join(folder, "report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(folder, "source.jsonl"), "w", encoding="utf-8") as f:
        for row in source:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    appdb.execute(
        "INSERT INTO reports(slug, group_id, group_name, period_type, period_start, period_end, title, dir_path, summary, tags_json, llm_used, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (slug, group["id"], group["display_name"], period, data["start_label"], data["end_label"],
         data["title"], folder, meta["summary"], json.dumps([period, group["display_name"]], ensure_ascii=False),
         data["llm_used"], appdb.now()),
    )
    return {"id": appdb.query_one("SELECT id FROM reports WHERE slug=?", (slug,))["id"], "slug": slug, "dir": folder}


def _filters(q=None, group_id=None, period_type=None, since_ts=None, until_ts=None):
    where, args = ["1=1"], []
    if group_id:
        where.append("group_id=?")
        args.append(group_id)
    if period_type:
        where.append("period_type=?")
        args.append(period_type)
    if since_ts:
        where.append("created_at >= ?")
        args.append(int(since_ts))
    if until_ts:
        where.append("created_at < ?")
        args.append(int(until_ts))
    if q:
        where.append("(title LIKE ? OR summary LIKE ? OR tags_json LIKE ?)")
        args += [f"%{q}%"] * 3
    return " AND ".join(where), args


def list_reports(q=None, group_id=None, limit=200, period_type=None, since_ts=None,
                 until_ts=None, offset=0):
    clause, args = _filters(q, group_id, period_type, since_ts, until_ts)
    rows = appdb.query(
        f"SELECT * FROM reports WHERE {clause} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        args + [int(limit), int(offset)])
    for r in rows:
        r["html_path"] = os.path.join(r["dir_path"], "report.html")
        r["exists"] = os.path.isfile(r["html_path"])
    return rows


def count_reports(q=None, group_id=None, period_type=None, since_ts=None, until_ts=None):
    clause, args = _filters(q, group_id, period_type, since_ts, until_ts)
    return appdb.query_one(f"SELECT COUNT(*) AS n FROM reports WHERE {clause}", args)["n"]


def delete_reports(ids):
    """删除报告记录及报告目录（仅限 report_root 下的目录，避免误删）。"""
    ids = [int(i) for i in ids if str(i).isdigit()]
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    rows = appdb.query(f"SELECT id, dir_path FROM reports WHERE id IN ({marks})", ids)
    root = os.path.abspath(paths.CFG["report_root"])
    for r in rows:
        p = os.path.abspath(r["dir_path"] or "")
        if p and p.startswith(root) and os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
    appdb.execute(f"DELETE FROM reports WHERE id IN ({marks})", ids)
    return len(rows)


def get_report(rid):
    r = appdb.query_one("SELECT * FROM reports WHERE id=?", (rid,))
    if not r:
        return None
    r["html_path"] = os.path.join(r["dir_path"], "report.html")
    r["md_path"] = os.path.join(r["dir_path"], "report.md")
    r["exists"] = os.path.isfile(r["html_path"])
    if os.path.isfile(os.path.join(r["dir_path"], "meta.json")):
        try:
            with open(os.path.join(r["dir_path"], "meta.json"), encoding="utf-8") as f:
                r["meta"] = json.load(f)
        except Exception:
            r["meta"] = {}
    return r


def rebuild_index():
    root = paths.CFG["report_root"]
    added = 0
    for dirpath, _, files in os.walk(root):
        if "meta.json" not in files:
            continue
        try:
            with open(os.path.join(dirpath, "meta.json"), encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            continue
        slug = meta.get("slug") or os.path.basename(dirpath)
        if appdb.query_one("SELECT id FROM reports WHERE slug=?", (slug,)):
            continue
        appdb.execute(
            "INSERT INTO reports(slug, group_id, group_name, period_type, period_start, period_end, title, dir_path, summary, tags_json, llm_used, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (slug, meta.get("group_id"), meta.get("group_name"), meta.get("period_type"),
             meta.get("period_start"), meta.get("period_end"), meta.get("title"), dirpath,
             meta.get("summary"), json.dumps([meta.get("period_type")], ensure_ascii=False),
             meta.get("llm_used", 0), appdb.now()),
        )
        added += 1
    return added


def export_zip(rid):
    r = get_report(rid)
    if not r or not os.path.isdir(r["dir_path"]):
        return None
    out = os.path.join(paths.DATA_DIR, "exports")
    os.makedirs(out, exist_ok=True)
    zp = os.path.join(out, r["slug"] + ".zip")
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
        for dirpath, _, files in os.walk(r["dir_path"]):
            for fn in files:
                p = os.path.join(dirpath, fn)
                z.write(p, os.path.relpath(p, r["dir_path"]))
    return zp
