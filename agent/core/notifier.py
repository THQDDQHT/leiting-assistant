from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)


def build_webhook_payload(webhook_url: str, title: str, content: str) -> dict[str, Any]:
    """根据常见国内 IM Webhook URL 自动适配消息格式。"""
    url_lower = webhook_url.lower()
    if "qyapi.weixin.qq.com" in url_lower:
        return {
            "msgtype": "markdown",
            "markdown": {"content": f"## {title}\n{content}"},
        }
    if "open.feishu.cn" in url_lower or "open.larksuite.com" in url_lower:
        return {
            "msg_type": "text",
            "content": {"text": f"{title}\n\n{content}"},
        }
    if "oapi.dingtalk.com" in url_lower:
        return {
            "msgtype": "markdown",
            "markdown": {"title": title, "text": f"## {title}\n{content}"},
        }
    return {
        "title": title,
        "content": content,
    }


def send_webhook_notification(
    webhook_url: str,
    title: str,
    content: str,
    *,
    timeout: float = 8.0,
) -> bool:
    """发送 Webhook 通知；未配置 URL 时静默跳过并返回 False。"""
    url = (webhook_url or "").strip()
    if not url:
        return False
    payload = build_webhook_payload(url, title, content)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ok = 200 <= resp.status < 300
            if not ok:
                logger.warning("Webhook 推送返回非 2xx 状态码: %s", resp.status)
            return ok
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("Webhook 推送失败：%s", exc)
        return False
