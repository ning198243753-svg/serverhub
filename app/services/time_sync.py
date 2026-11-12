"""时间校准工具：
1. 优先：UDP NTP 毫秒级直连腾讯云官方授时服务器 (time1.cloud.tencent.com)；
2. 回退：采样腾讯接口响应头 Date（秒精度）。
"""

import asyncio
import email.utils
import logging
import socket
import struct
import time
from statistics import median

import httpx

from app.core.config import settings
from app.services.activity import current as current_activity

logger = logging.getLogger(__name__)

# HTTP Date 头只有秒精度，小于这个阈值的偏移视为量化误差，不做补偿
_DATE_QUANTIZATION_TOLERANCE_MS = 1500

NTP_SERVERS = [
    "time1.cloud.tencent.com",
    "ntp.tencent.com",
    "ntp.aliyun.com",
]


def _query_ntp_offset_ms(server: str, timeout: float = 1.5) -> int | None:
    """通过 NTP 协议向腾讯云/国家授时中心查询真实毫秒级时间偏差。"""
    try:
        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        client.settimeout(timeout)
        t0 = time.time()
        # NTP v3 client packet (48 bytes)
        client.sendto(b"\x1b" + 47 * b"\0", (server, 123))
        data, _ = client.recvfrom(1024)
        t3 = time.time()
        client.close()

        unpacked = struct.unpack("!12I", data)
        # 1900 到 1970 的秒数偏移为 2208988800
        server_sec = unpacked[10] - 2208988800
        server_frac = unpacked[11] / (2**32)
        t2 = server_sec + server_frac

        # 经典 NTP 对称偏差算法：offset = t2 - (t0 + t3)/2
        offset_ms = int((t2 - (t0 + t3) / 2) * 1000)
        return offset_ms
    except Exception:  # noqa: BLE001
        return None


def _date_offset_ms(header_value: str | None) -> int | None:
    if not header_value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(header_value)
        return int(parsed.timestamp() * 1000) - int(time.time() * 1000)
    except (TypeError, ValueError):
        return None


async def sync_time_offset(samples: int = 7, timeout: float = 3.0) -> int:
    """返回服务器时间 - 本机时间（毫秒）。

    优先走腾讯云官方权威 NTP (time1.cloud.tencent.com)，毫秒级绝对精准；
    若 UDP 端口被阻断则平滑回退 HTTP Date 头对时。
    """
    # 1. 尝试腾讯云官方 NTP (异步包装)
    for srv in NTP_SERVERS:
        ntp_offset = await asyncio.to_thread(_query_ntp_offset_ms, srv)
        if ntp_offset is not None:
            logger.info("NTP 对齐腾讯官方时间源 (%s): 偏差 %+dms", srv, ntp_offset)
            return ntp_offset

    # 2. 回退走 HTTP Date 头采样
    offsets: list[int] = []
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0"},
    ) as client:
        for _ in range(samples):
            try:
                response = await client.head(current_activity().activity_url)
                offset = _date_offset_ms(
                    response.headers.get("date") or response.headers.get("Date")
                )
                if offset is not None:
                    offsets.append(offset)
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.15)

    if not offsets:
        logger.warning("时间校准失败，使用本机时间")
        return 0

    offset = int(median(offsets))
    if abs(offset) < _DATE_QUANTIZATION_TOLERANCE_MS:
        logger.info(
            "HTTP Date 偏差 %+dms 落在量化误差（±%dms）内，按 0 处理",
            offset,
            _DATE_QUANTIZATION_TOLERANCE_MS,
        )
        return 0

    logger.info("时间偏移 %+dms（采样 %d 次）", offset, len(offsets))
    return offset


_cached_offset_ms: int | None = None
_cached_at: float = 0.0
_cache_lock = asyncio.Lock()


async def current_offset_ms() -> int:
    """获取缓存的时间偏移，刷新周期由 TIME_SYNC_INTERVAL_SECONDS 控制。"""
    global _cached_offset_ms, _cached_at
    interval = max(1.0, float(settings.time_sync_interval_seconds))
    now = time.monotonic()
    if _cached_offset_ms is not None and now - _cached_at < interval:
        return _cached_offset_ms

    async with _cache_lock:
        now = time.monotonic()
        if _cached_offset_ms is not None and now - _cached_at < interval:
            return _cached_offset_ms
        offset = await sync_time_offset()
        _cached_offset_ms = offset
        _cached_at = time.monotonic()
        return offset
