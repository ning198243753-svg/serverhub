"""事件通知：企业微信 / 钉钉 / Server酱 / 通用 webhook。

审计要点（findings-D #D-09~#D-15）：
* 客户端复用 + 超时分层，避免每次通知都重新握手 TLS；
* 只对「传输层异常 / 5xx / 429」做有限重试，带抖动、有上限；
* 外发前统一脱敏（cookie / csrf / skey / token 等），并把 detail 截断，
  防止把登录态顺手发到第三方 webhook；
* 日志里只出现事件名，绝不打印 webhook URL（Server酱 的 SendKey 在路径里）；
* 显式 follow_redirects=False：webhook 配置指向内网时不被 30x 牵去做 SSRF。
"""

import asyncio
import logging
import re
import weakref
from typing import Any

import httpx

from app.core.config import settings
from app.core.timeutil import now_local

logger = logging.getLogger(__name__)
_tasks: set[asyncio.Task] = set()

# 超时分层：连接慢要尽早放弃，读/写给足 webhook 处理时间
_TIMEOUT = httpx.Timeout(5.0, connect=3.0, write=3.0, pool=2.0)
_LIMITS = httpx.Limits(max_connections=4, max_keepalive_connections=2)
# 重试间隔（含 0 抖动基准）；只对可重试错误生效，总耗时上限约 15s
_RETRY_DELAYS = (0.0, 0.5, 1.5)
# detail 外发体积上限，避免把整份响应体塞进 webhook
_MAX_DETAIL_CHARS = 4000
# 并发挂起的通知任务上限，防止 webhook 卡死时任务无限堆积
_MAX_PENDING_TASKS = 64

_CLIENT_KEY_HINTS = (
    "cookie",
    "csrf",
    "token",
    "skey",
    "secret",
    "password",
    "passwd",
    "authorization",
    "卡密",
    "ticket",
)
_SECRET_INLINE = re.compile(
    r"(?i)\b(skey|uin|csrf[_-]?token|x-csrf-token|authorization)"
    r"(\s*[=:]\s*)([^\s;,'\"}]{6,})"
)


def _mask(value: str) -> str:
    text = str(value)
    if len(text) <= 6:
        return "***"
    return f"{text[:3]}***{text[-2:]}"


def _scrub_text(text: str) -> str:
    """把任意字符串里内联的 cookie / token 片段打码。"""
    return _SECRET_INLINE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_mask(m.group(3))}", text)


def _redact(value: Any, key: str = "", depth: int = 0) -> Any:
    """递归脱敏：敏感字段名整体打码，其余字符串做内联打码。"""
    if depth > 3:
        return "***"
    if isinstance(value, dict):
        return {
            str(k): _redact(v, str(k), depth + 1) for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item, key, depth + 1) for item in value]
    if isinstance(value, str):
        lowered = key.lower()
        if any(hint in lowered for hint in _CLIENT_KEY_HINTS):
            return _mask(value)
        return _scrub_text(value)
    if isinstance(value, (bytes, bytearray)):
        return "***"
    return value


def _safe_detail(detail: dict | None) -> dict:
    if not isinstance(detail, dict):
        return {}
    redacted = _redact(detail)
    text = str(redacted)
    if len(text) > _MAX_DETAIL_CHARS:
        return {"truncated": True, "preview": text[:_MAX_DETAIL_CHARS]}
    return redacted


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


# 按事件循环缓存客户端：连接复用，且不会跨 loop 使用已失效的连接池。
# 键用 loop 对象（弱引用）而不是 id(loop)，避免 id 回收后脏命中。
_clients: "weakref.WeakKeyDictionary[Any, httpx.AsyncClient]" = (
    weakref.WeakKeyDictionary()
)
# 测试注入点：None 时走真实网络；离线自测时塞 httpx.MockTransport
_TEST_TRANSPORT: httpx.AsyncBaseTransport | None = None


def _client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=_TIMEOUT,
            limits=_LIMITS,
            trust_env=False,
            follow_redirects=False,
            transport=_TEST_TRANSPORT,
        )
        _clients[loop] = client
    return client


def _retryable(exc: Exception) -> bool:
    return isinstance(exc, httpx.TransportError)


async def _post(
    url: str,
    *,
    event: str,
    kind: str,
    payload: dict,
    title: str,
    message: str,
    detail: dict | None,
) -> int | None:
    """POST 一次（含有限重试），返回最终状态码；彻底失败返回 None。"""
    client = _client()
    for attempt, delay in enumerate(_RETRY_DELAYS):
        if delay:
            await asyncio.sleep(delay)
        try:
            if kind == "serverchan":
                body = message + ("\n\n" + str(detail) if detail else "")
                response = await client.post(
                    url, data={"title": title, "desp": body}
                )
            else:
                response = await client.post(url, json=payload)
        except Exception as exc:  # noqa: BLE001 - 通知失败不影响主流程
            if _retryable(exc) and attempt + 1 < len(_RETRY_DELAYS):
                continue
            logger.warning(
                "通知发送异常（第 %d 次）: %s / %s",
                attempt + 1,
                event,
                type(exc).__name__,
            )
            return None
        if response.status_code >= 500 or response.status_code == 429:
            if attempt + 1 < len(_RETRY_DELAYS):
                logger.debug(
                    "通知返回 HTTP %s，重试", response.status_code
                )
                continue
        return response.status_code
    return None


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
    safe_detail = _safe_detail(detail)
    payload = _payload(event, title, message, safe_detail)
    try:
        status = await _post(
            url,
            event=event,
            kind=kind,
            payload=payload,
            title=title,
            message=message,
            detail=safe_detail,
        )
    except Exception:  # noqa: BLE001 - 通知失败不影响主流程
        logger.warning("通知发送异常: %s", event, exc_info=True)
        return
    if status is None:
        return
    if status >= 400:
        logger.warning("通知发送失败 HTTP %s: %s", status, event)


def notify_later(
    event: str,
    title: str,
    message: str,
    detail: dict[str, Any] | None = None,
) -> None:
    """fire-and-forget，避免 webhook 拖慢抢购主流程。"""
    if not settings.notify_webhook_url:
        return
    events = _enabled_events()
    if events and event not in events:
        # 提前过滤，避免为被禁事件创建任务
        return
    if len(_tasks) >= _MAX_PENDING_TASKS:
        logger.warning("待发送通知过多（%d），丢弃事件: %s", len(_tasks), event)
        return
    task = asyncio.create_task(notify(event, title, message, detail))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
