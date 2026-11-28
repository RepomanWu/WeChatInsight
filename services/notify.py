"""报告推送：管理员邮箱、企业微信 / 飞书 / 钉钉机器人。

所有配置读取 settings 表；单渠道失败只记录结果，不影响其它渠道。
"""
import base64
import hashlib
import hmac
import os
import smtplib
import ssl
import time
import urllib.parse
from email.message import EmailMessage

import requests

from core import appdb

TIMEOUT = 15


def _s(key, default=""):
    return (appdb.get_setting(key, default) or "").strip()


def _clip(text, limit=3800):
    raw = (text or "").encode("utf-8")
    if len(raw) <= limit:
        return text or ""
    return raw[:limit].decode("utf-8", "ignore") + "\n\n…（内容过长已截断，完整内容见附件或报告库）"


def _post_json(url, payload):
    resp = requests.post(url, json=payload, timeout=TIMEOUT)
    resp.raise_for_status()
    try:
        data = resp.json()
    except Exception:
        return {"ok": True, "detail": (resp.text or "")[:200]}
    code = data.get("errcode", data.get("code", data.get("StatusCode", 0)))
    ok = code in (0, "0", None)
    detail = "ok" if ok else (data.get("errmsg") or data.get("msg") or str(code))[:200]
    return {"ok": ok, "detail": detail}


def send_wecom(text):
    """企业微信群机器人 markdown。"""
    url = _s("wecom_webhook")
    if not url:
        return None
    return _post_json(url, {"msgtype": "markdown", "markdown": {"content": _clip(text)}})


def send_feishu(text):
    """飞书群机器人文本消息，可选加签。"""
    url = _s("feishu_webhook")
    if not url:
        return None
    payload = {"msg_type": "text", "content": {"text": _clip(text, 6000)}}
    secret = _s("feishu_secret")
    if secret:
        ts = str(int(time.time()))
        digest = hmac.new(f"{ts}\n{secret}".encode("utf-8"), b"", hashlib.sha256).digest()
        payload.update({"timestamp": ts, "sign": base64.b64encode(digest).decode("utf-8")})
    return _post_json(url, payload)


def send_dingtalk(title, text):
    """钉钉群机器人 markdown，可选加签。"""
    url = _s("dingtalk_webhook")
    if not url:
        return None
    secret = _s("dingtalk_secret")
    if secret:
        ts = str(round(time.time() * 1000))
        digest = hmac.new(secret.encode("utf-8"), f"{ts}\n{secret}".encode("utf-8"), hashlib.sha256).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(digest))
        url = f"{url}{'&' if '?' in url else '?'}timestamp={ts}&sign={sign}"
    return _post_json(url, {"msgtype": "markdown", "markdown": {"title": title, "text": _clip(text, 15000)}})


def send_email(subject, text, attachments=None):
    """SMTP 邮件，可附带报告 ZIP。"""
    if _s("mail_enabled") != "1":
        return None
    host = _s("smtp_host")
    to = [x.strip() for x in _s("mail_to").replace(";", ",").split(",") if x.strip()]
    if not host or not to:
        return {"ok": False, "detail": "未配置 SMTP 主机或收件人"}
    user = _s("smtp_user")
    pwd = _s("smtp_pass")
    sender = _s("mail_from") or user
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg.set_content(text or "")
    for p in attachments or []:
        try:
            if p and os.path.isfile(p) and os.path.getsize(p) <= 20 * 1024 * 1024:
                with open(p, "rb") as f:
                    msg.add_attachment(f.read(), maintype="application", subtype="zip",
                                       filename=os.path.basename(p))
        except Exception:
            continue
    try:
        port = int(_s("smtp_port") or 465)
        ctx = ssl.create_default_context()
        if _s("smtp_ssl", "1") == "1":
            server = smtplib.SMTP_SSL(host, port, timeout=25, context=ctx)
        else:
            server = smtplib.SMTP(host, port, timeout=25)
            server.starttls(context=ctx)
        with server:
            if user:
                server.login(user, pwd)
            server.send_message(msg)
        return {"ok": True, "detail": f"已发送至 {len(to)} 个收件人"}
    except Exception as e:
        return {"ok": False, "detail": str(e)[:300]}


def send_all(subject, text, attachments=None):
    """推送到所有已启用的渠道，返回各渠道结果。"""
    results = {}
    tasks = (
        ("email", lambda: send_email(subject, text, attachments)),
        ("wecom", lambda: send_wecom(text)),
        ("feishu", lambda: send_feishu(text)),
        ("dingtalk", lambda: send_dingtalk(subject, text)),
    )
    for name, fn in tasks:
        try:
            r = fn()
        except Exception as e:
            r = {"ok": False, "detail": str(e)[:300]}
        if r is not None:
            results[name] = r
    return results


def channels_status():
    """各渠道是否已配置（不暴露密钥）。"""
    return {
        "email": (_s("mail_enabled") == "1" and bool(_s("smtp_host")) and bool(_s("mail_to"))),
        "wecom": bool(_s("wecom_webhook")),
        "feishu": bool(_s("feishu_webhook")),
        "dingtalk": bool(_s("dingtalk_webhook")),
    }


def test_channel(channel, settings_override=None):
    """测试单个推送渠道，发送一条「测试消息」。

    settings_override 可传入前端尚未保存的配置（如用户刚填完还没点保存），
    优先级高于 app.db 里的值。仅用于 settings 页「测试发送」按钮。
    """
    ov = settings_override or {}
    msg = "WeChatInsight 测试推送：配置正确，此为一条测试消息。"

    def _ov_s(key, default=""):
        if key in ov and ov[key]:
            return str(ov[key]).strip()
        return _s(key, default)

    if channel == "email":
        host = _ov_s("smtp_host")
        to = [x.strip() for x in _ov_s("mail_to").replace(";", ",").split(",") if x.strip()]
        if not host or not to:
            return {"ok": False, "detail": "未配置 SMTP 主机或收件人"}
        user = _ov_s("smtp_user")
        pwd = _ov_s("smtp_pass")
        sender = _ov_s("mail_from") or user
        em = EmailMessage()
        em["Subject"] = "WeChatInsight 测试邮件"
        em["From"] = sender
        em["To"] = ", ".join(to)
        em.set_content(msg)
        try:
            port = int(_ov_s("smtp_port") or 465)
            ctx = ssl.create_default_context()
            if _ov_s("smtp_ssl", "1") == "1":
                server = smtplib.SMTP_SSL(host, port, timeout=25, context=ctx)
            else:
                server = smtplib.SMTP(host, port, timeout=25)
                server.starttls(context=ctx)
            with server:
                if user:
                    server.login(user, pwd)
                server.send_message(em)
            return {"ok": True, "detail": f"已发送至 {len(to)} 个收件人"}
        except Exception as e:
            return {"ok": False, "detail": str(e)[:300]}

    if channel == "wecom":
        url = _ov_s("wecom_webhook")
        if not url:
            return {"ok": False, "detail": "未配置企业微信机器人 webhook"}
        return _post_json(url, {"msgtype": "markdown", "markdown": {"content": msg}})

    if channel == "feishu":
        url = _ov_s("feishu_webhook")
        if not url:
            return {"ok": False, "detail": "未配置飞书机器人 webhook"}
        payload = {"msg_type": "text", "content": {"text": msg}}
        secret = _ov_s("feishu_secret")
        if secret:
            ts = str(int(time.time()))
            digest = hmac.new(f"{ts}\n{secret}".encode("utf-8"), b"", hashlib.sha256).digest()
            payload.update({"timestamp": ts, "sign": base64.b64encode(digest).decode("utf-8")})
        return _post_json(url, payload)

    if channel == "dingtalk":
        url = _ov_s("dingtalk_webhook")
        if not url:
            return {"ok": False, "detail": "未配置钉钉机器人 webhook"}
        secret = _ov_s("dingtalk_secret")
        if secret:
            ts = str(round(time.time() * 1000))
            digest = hmac.new(secret.encode("utf-8"), f"{ts}\n{secret}".encode("utf-8"), hashlib.sha256).digest()
            sign = urllib.parse.quote_plus(base64.b64encode(digest))
            url = f"{url}{'&' if '?' in url else '?'}timestamp={ts}&sign={sign}"
        return _post_json(url, {"msgtype": "markdown", "markdown": {"title": "测试", "text": msg}})

    return {"ok": False, "detail": f"未知渠道：{channel}"}
