import json
import sqlite3
import threading
import time
import uuid

from core import paths

_local = threading.local()
_init_lock = threading.Lock()
_initialized = False


def connect():
    con = getattr(_local, "con", None)
    if con is None:
        con = sqlite3.connect(paths.DB_PATH, timeout=30, check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA foreign_keys=ON")
        # 性能调优：WAL 下 NORMAL 足够安全（断电只丢最后事务，不会损坏库）；
        # 64MB 页缓存 + 256MB mmap 对 30 万行级的库读写明显更快；临时表放内存。
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA cache_size=-65536")
        con.execute("PRAGMA mmap_size=268435456")
        con.execute("PRAGMA temp_store=MEMORY")
        _local.con = con
    return con


def query(sql, args=()):
    return [dict(r) for r in connect().execute(sql, args).fetchall()]


def iter_rows(sql, args=()):
    """大结果集用：直接返回 sqlite3.Row 游标，省掉逐行 dict 构造（10 万+ 行时差几百 ms）。
    Row 支持下标与键访问，调用方不要往里写键（Row 不可变）。"""
    return connect().execute(sql, args)


def query_one(sql, args=()):
    row = connect().execute(sql, args).fetchone()
    return dict(row) if row else None


def execute(sql, args=()):
    con = connect()
    cur = con.execute(sql, args)
    con.commit()
    return cur


def executescript(script):
    con = connect()
    con.executescript(script)
    con.commit()


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS groups (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  display_name TEXT NOT NULL,
  slug TEXT NOT NULL,
  table_name TEXT NOT NULL,
  md5_username TEXT NOT NULL,
  chat_type TEXT NOT NULL DEFAULT 'group',
  added_at INTEGER NOT NULL,
  last_sync_at INTEGER
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id INTEGER NOT NULL,
  shard TEXT NOT NULL,
  local_id INTEGER NOT NULL,
  server_id INTEGER,
  create_time INTEGER NOT NULL,
  sender_wxid TEXT,
  sender_name TEXT,
  is_me INTEGER DEFAULT 0,
  type TEXT,
  body TEXT,
  meta_json TEXT,
  has_media INTEGER DEFAULT 0,
  UNIQUE(group_id, shard, local_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_group_time ON messages(group_id, create_time);
CREATE INDEX IF NOT EXISTS idx_messages_group_type ON messages(group_id, type);
CREATE TABLE IF NOT EXISTS sync_state (
  group_id INTEGER NOT NULL,
  shard TEXT NOT NULL,
  max_local_id INTEGER,
  max_create_time INTEGER,
  updated_at INTEGER,
  PRIMARY KEY(group_id, shard)
);
CREATE TABLE IF NOT EXISTS media_fetch_state (
  group_id INTEGER PRIMARY KEY,
  pending_before INTEGER DEFAULT 0,
  pending_after INTEGER DEFAULT 0,
  clicked INTEGER DEFAULT 0,
  new_files INTEGER DEFAULT 0,
  updated_at INTEGER
);
CREATE TABLE IF NOT EXISTS topics (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id INTEGER NOT NULL,
  name TEXT NOT NULL,
  keywords_json TEXT NOT NULL,
  color TEXT DEFAULT '#1f4fd8',
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS focus_senders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id INTEGER NOT NULL,
  sender_name TEXT NOT NULL,
  note TEXT,
  created_at INTEGER NOT NULL,
  UNIQUE(group_id, sender_name)
);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  params_json TEXT,
  state TEXT NOT NULL,
  progress_json TEXT,
  message TEXT,
  cancel_requested INTEGER DEFAULT 0,
  created_at INTEGER NOT NULL,
  started_at INTEGER,
  ended_at INTEGER
);
CREATE TABLE IF NOT EXISTS backup_runs (
  id TEXT PRIMARY KEY,
  job_id TEXT,
  group_id INTEGER,
  target_dir TEXT,
  cloud_dir TEXT,
  dry_run INTEGER DEFAULT 0,
  stats_json TEXT,
  state TEXT,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS backup_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  rel_source TEXT NOT NULL,
  chat_username TEXT,
  msg_md5 TEXT,
  size INTEGER,
  sha256 TEXT,
  dest_path TEXT,
  cloud_path TEXT,
  status TEXT,
  error TEXT,
  verified_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_backup_items_run ON backup_items(run_id);
CREATE INDEX IF NOT EXISTS idx_backup_items_md5 ON backup_items(chat_username, msg_md5, sha256);
CREATE TABLE IF NOT EXISTS quarantine (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT,
  item_id INTEGER,
  original_path TEXT NOT NULL,
  quarantine_path TEXT NOT NULL,
  sha256 TEXT,
  size INTEGER,
  state TEXT,
  purge_after INTEGER,
  purged_at INTEGER
);
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  slug TEXT UNIQUE NOT NULL,
  group_id INTEGER,
  group_name TEXT,
  period_type TEXT,
  period_start TEXT,
  period_end TEXT,
  title TEXT,
  dir_path TEXT,
  summary TEXT,
  tags_json TEXT,
  llm_used INTEGER DEFAULT 0,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reports_group ON reports(group_id, created_at);
CREATE INDEX IF NOT EXISTS idx_reports_created ON reports(created_at);
CREATE INDEX IF NOT EXISTS idx_reports_group_period ON reports(group_id, period_type);
"""

DEFAULT_SETTINGS = {
    "allow_delete": "0",
    "allow_hard_delete": "0",
    "delete_after_local": "0",
    "delete_after_cloud": "0",
    "cloud_grace_hours": "24",
    "include_unverified_videos": "0",
    "llm_base_url": "",
    "llm_api_key": "",
    "llm_model": "",
    # 定时同步与报告推送
    "sched_enabled": "0",
    "sched_mode": "daily",
    "sched_interval_days": "1",
    "sched_time": "06:00",
    "sched_daily_report": "1",
    "sched_week_enabled": "1",
    "sched_week_day": "1",
    "sched_week_time": "06:00",
    "sched_use_llm": "0",
    "sched_fetch_media": "1",
    "media_background_mode": "1",
    "sched_last_sync_date": "",
    "sched_last_week_date": "",
    "mail_enabled": "0",
    "smtp_host": "",
    "smtp_port": "465",
    "smtp_ssl": "1",
    "smtp_user": "",
    "smtp_pass": "",
    "mail_from": "",
    "mail_to": "",
    "wecom_webhook": "",
    "feishu_webhook": "",
    "feishu_secret": "",
    "dingtalk_webhook": "",
    "dingtalk_secret": "",
    "update_url": "",
}


def init_db():
    global _initialized
    with _init_lock:
        if _initialized:
            return
        executescript(SCHEMA)
        # 兼容旧库：补齐 chat_type 列（区分群聊/私聊）
        try:
            cols = {r["name"] for r in query("PRAGMA table_info(groups)")}
            if "chat_type" not in cols:
                execute("ALTER TABLE groups ADD COLUMN chat_type TEXT NOT NULL DEFAULT 'group'")
            if "last_sync_at" not in cols:
                execute("ALTER TABLE groups ADD COLUMN last_sync_at INTEGER")
        except Exception:
            pass
        # 可选 FTS5 trigram：不可用时检索自动回落 LIKE
        try:
            execute("CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(body, content='messages', content_rowid='id', tokenize='trigram')")
        except Exception:
            pass
        for k, v in DEFAULT_SETTINGS.items():
            execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (k, v))
        _initialized = True


def now():
    return int(time.time())


def get_setting(key, default=None):
    row = query_one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


def set_setting(key, value):
    execute("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def all_settings():
    return {r["key"]: r["value"] for r in query("SELECT key, value FROM settings")}


def create_job(kind, params):
    jid = uuid.uuid4().hex[:12]
    execute(
        "INSERT INTO jobs(id, kind, params_json, state, progress_json, message, created_at) VALUES(?,?,?,?,?,?,?)",
        (jid, kind, json.dumps(params, ensure_ascii=False), "queued", "{}", "", now()),
    )
    return jid


def update_job(jid, **kw):
    fields, args = [], []
    for k, v in kw.items():
        if k in ("state", "message", "cancel_requested", "started_at", "ended_at"):
            fields.append(f"{k}=?")
            args.append(v)
        elif k == "progress":
            fields.append("progress_json=?")
            args.append(json.dumps(v, ensure_ascii=False))
    if fields:
        args.append(jid)
        execute("UPDATE jobs SET " + ", ".join(fields) + " WHERE id=?", args)


def get_job(jid):
    row = query_one("SELECT * FROM jobs WHERE id=?", (jid,))
    if row:
        row["progress"] = json.loads(row.pop("progress_json") or "{}")
        row["params"] = json.loads(row.pop("params_json") or "{}")
    return row
