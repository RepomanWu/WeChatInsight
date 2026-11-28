import json

import requests

from core import appdb


def available():
    return bool(appdb.get_setting("llm_base_url") and appdb.get_setting("llm_api_key") and appdb.get_setting("llm_model"))


def ask(system, user, temperature=0.2, timeout=90):
    """通用问答调用（OpenAI 兼容）；未配置或失败返回空字符串，由调用方兜底。"""
    if not available():
        return ""
    base = appdb.get_setting("llm_base_url").rstrip("/")
    url = base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")
    try:
        resp = requests.post(
            url,
            headers={"Authorization": "Bearer " + appdb.get_setting("llm_api_key"),
                     "Content-Type": "application/json"},
            json={
                "model": appdb.get_setting("llm_model"),
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "temperature": temperature,
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        return (resp.json()["choices"][0]["message"]["content"] or "").strip()
    except Exception:
        return ""


def summarize(prompt_payload):
    """调用 OpenAI 兼容接口；失败返回空字符串，由规则版兜底。"""
    if not available():
        return ""
    base = appdb.get_setting("llm_base_url").rstrip("/")
    url = base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")
    key = appdb.get_setting("llm_api_key")
    model = appdb.get_setting("llm_model")
    prompt = (
        "你是聊天记录分析助手。根据给定的群聊统计和消息样本，用中文输出："
        "1) 该周期（天/周/月）聊了什么（150字内）；2) 主要技术或业务主题；3) 待办与未回复问题；4) 值得关注的人或信息。"
        "只依据输入，不要编造。\n\n" + json.dumps(prompt_payload, ensure_ascii=False)[:12000]
    )
    try:
        resp = requests.post(
            url,
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            json={"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": 0.3},
            timeout=90,
        )
        resp.raise_for_status()
        data = resp.json()
        return (data["choices"][0]["message"]["content"] or "").strip()
    except Exception:
        return ""
