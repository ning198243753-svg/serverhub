"""全局操作日志写入。"""

import json
import logging
from typing import Any

from app.db.session import SessionLocal
from app.models.operation_log import OperationLog

logger = logging.getLogger(__name__)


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
    log_method = {
        "debug": logger.debug,
        "info": logger.info,
        "warning": logger.warning,
        "error": logger.error,
    }.get(level, logger.info)
    log_method("[%s/%s] %s", category, action, message)

    if isinstance(detail, dict):
        detail_text: str | None = json.dumps(detail, ensure_ascii=False)
    else:
        detail_text = detail

    try:
        async with SessionLocal() as db:
            db.add(
                OperationLog(
                    level=level,
                    category=category,
                    action=action,
                    card_key=key,
                    message=message,
                    detail=detail_text,
                )
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("写入操作日志失败")
