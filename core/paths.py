import json
import os
import sys

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(APP_ROOT, "config.json")
DATA_DIR = os.path.join(APP_ROOT, "data")
DB_PATH = os.path.join(DATA_DIR, "app.db")
LOG_DIR = os.path.join(DATA_DIR, "logs")
QUARANTINE_DIR = os.path.join(DATA_DIR, "quarantine")


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("wechat_tool_dir", r"D:\Tools\wechat-decrypt")
    cfg.setdefault("wechat_data_root", r"D:\Program Files\Tencent\xwechat_files")
    cfg.setdefault("account", "wuxianbing2011_1fe3")
    cfg.setdefault("backup_root", r"D:\WeChatBackup")
    cfg.setdefault("cloud_sync_dir", "")
    cfg.setdefault("report_root", r"D:\WeChatInsight\reports")
    cfg.setdefault("quarantine_retention_days", 7)
    cfg.setdefault("host", "127.0.0.1")
    cfg.setdefault("port", 8760)
    return cfg


CFG = load_config()

for d in (DATA_DIR, LOG_DIR, QUARANTINE_DIR, CFG["report_root"]):
    os.makedirs(d, exist_ok=True)


def account_root():
    return os.path.join(CFG["wechat_data_root"], CFG["account"])


def decrypted_db_root():
    return os.path.join(CFG["wechat_tool_dir"], "decrypted", CFG["account"], "db_storage")


def ensure_dir(path):
    os.makedirs(path, exist_ok=True)
    return path
