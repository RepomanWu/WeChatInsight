#!/usr/bin/env python
"""把报告库里的报告批量导入飞书云文档（Markdown -> docx）。

前置（飞书开放平台）：
  1. 创建企业自建应用，记下 App ID / App Secret；
  2. 开通权限：drive:drive（上传文件 + 导入文档）；
  3. 把该应用加为目标文件夹的协作者（可编辑），或直接用应用自己建的文件夹；
  4. 复制文件夹链接里的 token：https://xxx.feishu.cn/drive/folder/fldcnXXXX

用法（PowerShell）：
  $env:FEISHU_APP_ID="cli_xxx"; $env:FEISHU_APP_SECRET="xxx"
  .\\.venv\\Scripts\\python.exe export_feishu.py --folder fldcnXXXX --dry-run
  .\\.venv\\Scripts\\python.exe export_feishu.py --folder fldcnXXXX
  .\\.venv\\Scripts\\python.exe export_feishu.py --folder fldcnXXXX --group 石家庄 --period day --since 2026-11-01

可选参数：--limit 5  --force  --check
已成功的报告记在 data\\feishu_export.json，默认跳过，可断点续跑。
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import requests  # noqa: E402

from core import appdb  # noqa: E402
from services import reports  # noqa: E402

BASE = "https://open.feishu.cn/open-apis"
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
STATE_PATH = os.path.join(DATA_DIR, "feishu_export.json")
BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class FeishuError(RuntimeError):
    pass


def log(msg):
    print(msg, flush=True)


def api(session, token, method, path, **kw):
    headers = {"Authorization": f"Bearer {token}"}
    kw.setdefault("timeout", 60)
    resp = session.request(method, BASE + path, headers=headers, **kw)
    try:
        body = resp.json()
    except ValueError:
        raise FeishuError(f"{path} 返回非 JSON（HTTP {resp.status_code}）：{resp.text[:160]}")
    if body.get("code") != 0:
        raise FeishuError(f"{path} 失败：code={body.get('code')} msg={body.get('msg')}")
    return body.get("data") or {}


def get_token(session, app_id, app_secret):
    resp = session.post(f"{BASE}/auth/v3/tenant_access_token/internal",
                        json={"app_id": app_id, "app_secret": app_secret}, timeout=20)
    body = resp.json()
    if body.get("code") != 0:
        raise FeishuError(f"鉴权失败：{body.get('msg')}（检查 App ID / Secret）")
    return body["tenant_access_token"]


def check_folder(session, token, folder):
    data = api(session, token, "GET", "/drive/v1/files",
               params={"folder_token": folder, "page_size": 1})
    return data.get("files") or []


def upload_md(session, token, folder, name, content):
    data = api(session, token, "POST", "/drive/v1/files/upload_all",
               data={"file_name": name, "parent_type": "explorer",
                     "parent_node": folder, "size": str(len(content))},
               files={"file": (name, content, "text/markdown")})
    return data["file_token"]


def delete_file(session, token, file_token):
    try:
        api(session, token, "DELETE", f"/drive/v1/files/{file_token}", params={"type": "file"})
    except FeishuError:
        pass  # 清理失败不影响结果


def import_docx(session, token, folder, file_token, file_name, poll=90):
    data = api(session, token, "POST", "/drive/v1/import_tasks", json={
        "file_extension": "md",
        "file_token": file_token,
        "type": "docx",
        "file_name": file_name,
        "point": {"mount_type": 1, "mount_key": folder},
    })
    ticket = data.get("ticket")
    if not ticket:
        raise FeishuError("创建导入任务失败：未返回 ticket")
    deadline = time.time() + poll
    while time.time() < deadline:
        time.sleep(2)
        result = api(session, token, "GET", f"/drive/v1/import_tasks/{ticket}").get("result") or {}
        status = result.get("job_status")
        if status == 0:
            return result.get("token"), result.get("url")
        if status in (1, 2):
            continue
        raise FeishuError(f"导入失败：status={status} {result.get('job_error_msg') or ''}")
    raise FeishuError("导入超时，可稍后在飞书里确认")


def safe_name(text, limit=60):
    name = BAD_CHARS.sub(" ", text or "").strip()
    name = re.sub(r"\s+", " ", name)
    return (name[:limit] or "未命名报告")


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("items"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"items": {}}


def save_state(state):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


def folder_token(value):
    text = (value or "").strip()
    if "http" in text:
        m = re.search(r"folder/([A-Za-z0-9]+)", text)
        if m:
            return m.group(1)
        raise SystemExit("无法从链接里解析文件夹 token，请直接填 fldcnXXXX")
    return text


def pick_reports(args):
    group_id = None
    if args.group:
        rows = appdb.query("SELECT id, display_name FROM groups WHERE display_name LIKE ?",
                           (f"%{args.group}%",))
        if not rows:
            raise SystemExit(f"找不到群「{args.group}」")
        if len(rows) > 1 and not str(args.group).isdigit():
            names = "、".join(f'{r["id"]}:{r["display_name"]}' for r in rows[:6])
            raise SystemExit(f"「{args.group}」匹配到多个群：{names}，请用 id 指定")
        group_id = rows[0]["id"]
    since_ts = None
    if args.since:
        try:
            since_ts = int(datetime.strptime(args.since, "%Y-%m-%d").timestamp())
        except ValueError:
            raise SystemExit("--since 格式应为 YYYY-MM-DD")
    rows = reports.list_reports(None, group_id, limit=10000,
                                period_type=args.period, since_ts=since_ts)
    picked = []
    for r in rows:
        md = os.path.join(r["dir_path"], "report.md")
        if not os.path.isfile(md):
            continue
        picked.append((r, md))
    if args.limit:
        picked = picked[:args.limit]
    return picked


def main():
    parser = argparse.ArgumentParser(description="把报告库导入飞书云文档")
    parser.add_argument("--folder", required=True, help="飞书文件夹 token 或链接")
    parser.add_argument("--app-id", default=os.environ.get("FEISHU_APP_ID"))
    parser.add_argument("--app-secret", default=os.environ.get("FEISHU_APP_SECRET"))
    parser.add_argument("--group", help="只导某个群（id 或群名片段）")
    parser.add_argument("--period", choices=["day", "week"], help="只导日报或周报")
    parser.add_argument("--since", help="只导该日期之后生成的报告 YYYY-MM-DD")
    parser.add_argument("--limit", type=int, default=0, help="最多导多少份")
    parser.add_argument("--force", action="store_true", help="已导过的也重新导")
    parser.add_argument("--dry-run", action="store_true", help="只列出待导报告，不调飞书")
    parser.add_argument("--check", action="store_true", help="只校验鉴权和文件夹权限")
    args = parser.parse_args()

    folder = folder_token(args.folder)
    if not folder:
        raise SystemExit("--folder 不能为空")

    items = pick_reports(args)
    log(f"待处理报告：{len(items)} 份（文件夹 {folder}）")
    if args.dry_run:
        for r, md in items:
            size = os.path.getsize(md)
            log(f"[dry] {r['id']:>4}  {r.get('group_name') or ''}  "
                f"{r.get('period_start')}~{r.get('period_end')}  "
                f"{r['title']}  ({size} 字节)")
        return 0
    if not items:
        return 0

    if not args.app_id or not args.app_secret:
        raise SystemExit("缺少 App 凭证：设置环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET，"
                         "或传 --app-id / --app-secret")

    session = requests.Session()
    try:
        token = get_token(session, args.app_id, args.app_secret)
        check_folder(session, token, folder)
    except FeishuError as e:
        raise SystemExit(f"{e}\n提示：确认应用已开通 drive:drive，且已加为目标文件夹协作者")
    log("鉴权与文件夹校验通过")
    if args.check:
        return 0

    state = load_state()
    state["folder"] = folder
    ok = skipped = failed = 0
    for idx, (report, md_path) in enumerate(items, 1):
        key = report.get("slug") or str(report["id"])
        recorded = state["items"].get(key)
        if recorded and not args.force:
            skipped += 1
            continue
        title = safe_name(report.get("title"))
        with open(md_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        log(f"[{idx}/{len(items)}] {title}")
        file_token = None
        try:
            file_token = upload_md(session, token, folder, f"{title}.md",
                                   content.encode("utf-8"))
            doc_token, url = import_docx(session, token, folder, file_token, title)
            state["items"][key] = {
                "report_id": report["id"],
                "title": title,
                "doc_token": doc_token,
                "url": url,
                "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            save_state(state)
            ok += 1
            log(f"    -> {url or doc_token}")
        except (FeishuError, requests.RequestException) as e:
            failed += 1
            log(f"    -> 失败：{e}")
        finally:
            if file_token:
                delete_file(session, token, file_token)
        time.sleep(0.3)

    log(f"完成：成功 {ok}，跳过 {skipped}，失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    sys.exit(main())
