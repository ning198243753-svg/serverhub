"""全局操作日志写入。"""

import json
import logging
from typing import Any

from app.db.session import SessionLocal
from app.models.operation_log import OperationLog

logger = logging.getLogger(__name__)

_VALID_LEVELS = {"debug", "info", "warning", "error"}

# detail 里出现这些字样的字段一律打码：日志会进数据库并被管理后台原样回显，
# 不能把 Cookie / CSRF / 口令 / 登录态写进去。
_SENSITIVE_HINTS = (
    "password",
    "passwd",
    "token",
    "cookie",
    "secret",
    "login_state",
    "csrf",
    "authorization",
    "credential",
    "session_id",
)
_MAX_DETAIL_LEN = 4000


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "***"
            if any(hint in str(key).lower() for hint in _SENSITIVE_HINTS)
            else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _detail_to_text(detail: dict[str, Any] | str | None) -> str | None:
    if detail is None:
        return None
    if not isinstance(detail, dict):
        return str(detail)[:_MAX_DETAIL_LEN]
    try:
        # default=str：调用方常把 datetime 等对象塞进 detail，
        # 序列化失败不能让审计日志把业务请求一起带崩。
        return json.dumps(_redact(detail), ensure_ascii=False, default=str)[
            :_MAX_DETAIL_LEN
        ]
    except (TypeError, ValueError):
        logger.warning("操作日志 detail 无法序列化，降级为字符串", exc_info=True)
        return str(detail)[:_MAX_DETAIL_LEN]


async def log_event(
    category: str,
    action: str,
    message: str,
    *,
    key: str | None = None,
    level: str = "info",
    detail: dict[str, Any] | str | None = None,
) -> None:
    """写入一条操作日志；日志失败不影响主流程。"""
    normalized_level = level if level in _VALID_LEVELS else "info"
    log_method = {
        "debug": logger.debug,
        "info": logger.info,
        "warning": logger.warning,
        "error": logger.error,
    }[normalized_level]

    try:
        log_method("[%s/%s] %s", category, action, message)
        detail_text = _detail_to_text(detail)
        async with SessionLocal() as db:
            db.add(
                OperationLog(
                    level=normalized_level,
                    category=category,
                    action=action,
                    card_key=key,
                    message=message,
                    detail=detail_text,
                )
            )
            await db.commit()
    except Exception:
        logger.exception("写入操作日志失败")
