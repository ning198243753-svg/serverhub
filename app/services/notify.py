"""事件通知：企业微信 / 钉钉 / Server酱 / 通用 webhook。"""

import asyncio
import logging
from typing import Any

import httpx

from app.core.config import settings
from app.core.timeutil import now_local

logger = logging.getLogger(__name__)
_tasks: set[asyncio.Task] = set()


def _enabled_events() -> set[str]:
    return {
        item.strip()
        for item in (settings.notify_events or "").split(",")
        if item.strip()
    }


def _payload(event: str, title: str, message: str, detail: dict | None) -> dict:
    kind = (settings.notify_webhook_type or "generic").lower()
    content = f"{title}\n{message}"
    if kind in {"wecom", "wechat", "dingtalk"}:
        return {"msgtype": "text", "text": {"content": content}}
    return {
        "event": event,
        "title": title,
        "message": message,
        "detail": detail or {},
        "time": now_local().strftime("%Y-%m-%d %H:%M:%S"),
    }


async def notify(
    event: str,
    title: str,
    message: str,
    detail: dict[str, Any] | None = None,
) -> None:
    url = (settings.notify_webhook_url or "").strip()
    if not url:
        return
    events = _enabled_events()
    if events and event not in events:
        return

    kind = (settings.notify_webhook_type or "generic").lower()
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            if kind == "serverchan":
                response = await client.post(
                    url,
                    data={
                        "title": title,
                        "desp": message
                        + (
                            "\n\n" + str(detail)
                            if detail
                            else ""
                        ),
                    },
                )
            else:
                response = await client.post(
                    url,
                    json=_payload(event, title, message, detail),
                )
        if response.status_code >= 400:
            logger.warning("通知发送失败 HTTP %s: %s", response.status_code, event)
    except Exception:  # noqa: BLE001 - 通知失败不影响主流程
        logger.warning("通知发送异常: %s", event, exc_info=True)


def notify_later(
    event: str,
    title: str,
    message: str,
    detail: dict[str, Any] | None = None,
) -> None:
    """fire-and-forget，避免 webhook 拖慢抢购主流程。"""
    if not settings.notify_webhook_url:
        return
    task = asyncio.create_task(notify(event, title, message, detail))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
