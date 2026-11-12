"""业务时区工具。

场次时间（10:00 / 15:00）是北京时间语义：即使服务器跑在 UTC，
也必须按配置时区解析，否则会整体错 8 小时。
"""

import logging
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017

from app.core.config import settings

logger = logging.getLogger(__name__)


def local_tz() -> tzinfo:
    try:
        return ZoneInfo(settings.app_timezone)
    except Exception:  # noqa: BLE001 - Windows 未装 tzdata 或时区名非标准时兜底
        if settings.app_timezone in {
            "Asia/Shanghai",
            "Asia/Chongqing",
            "PRC",
            "CST",
        }:
            return timezone(timedelta(hours=8))
        logger.warning("未知时区 %r，退回系统本地时区", settings.app_timezone)
        return datetime.now().astimezone().tzinfo or timezone(timedelta(hours=8))


def now_local() -> datetime:
    """当前业务时区的 naive datetime（用于和 session_time 字符串比较）。"""
    return datetime.now(local_tz()).replace(tzinfo=None)


def local_str(value: datetime | None = None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return (value or now_local()).strftime(fmt)


def to_local_iso(value: datetime | None) -> str | None:
    """把库里存的 naive UTC 时间转成带时区偏移的本地 ISO 字符串。

    数据库统一写 UTC（utcnow），但管理后台展示的是北京时间；
    如果原样输出，前端会出现「检测时间比实际慢 8 小时」。
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(local_tz()).isoformat(timespec="seconds")


def session_deadline(session_time: str, seconds: int) -> datetime | None:
    try:
        target = datetime.strptime(session_time, "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return None
    return target + timedelta(seconds=seconds)


def check_timezone() -> tuple[bool, int]:
    """返回 (是否与配置时区一致, 当前 UTC 偏移小时数)。"""
    offset = datetime.now().astimezone().utcoffset() or timedelta(0)
    expected = datetime.now(local_tz()).utcoffset() or timedelta(0)
    return offset == expected, int(offset.total_seconds() // 3600)
