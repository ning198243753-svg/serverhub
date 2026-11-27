"""时间校准工具：
1. 优先：UDP NTP 毫秒级直连腾讯云官方授时服务器 (time1.cloud.tencent.com)；
2. 回退：采样腾讯接口响应头 Date（秒精度）。

审计注意（findings-D #D-01~#D-08）：
* NTP 报文必须校验（长度/模式/stratified/rtt），否则一个坏包就能把偏移
  算成天文数字，后续所有场次时间整体错位；
* UDP socket 必须 try/finally 关闭，否则超时后 fd 泄漏；
* 多个授时源并发查询，避免串行 3×1.5s 把调用方（抢购热路径）拖住；
* 缓存一律用 monotonic，只有「本机墙钟 vs 服务器墙钟」这一处用 time.time()。
"""

import asyncio
import email.utils
import logging
import socket
import struct
import time
import weakref
from datetime import timezone
from statistics import median
from typing import Any

import httpx

from app.core.config import settings
from app.services.activity import current as current_activity

logger = logging.getLogger(__name__)

# HTTP Date 头只有秒精度，小于这个阈值的偏移视为量化误差，不做补偿
_DATE_QUANTIZATION_TOLERANCE_MS = 1500
# Date 头是「整秒截断」，期望值比观测值大 0~1000ms，取中点 500ms 抵消系统偏差
_DATE_TRUNCATION_BIAS_MS = 500
# NTP 单次查询允许的最大往返；超过它说明样本本身不可信（排队/丢包重传）
_NTP_MAX_ROUND_TRIP_MS = 2000.0
# 偏移绝对值超出这个范围视为坏样本（本机时钟错到 12h 以上属于部署事故）
_OFFSET_SANITY_LIMIT_MS = 12 * 3600 * 1000
# 1900-01-01 到 1970-01-01 的秒数
_NTP_EPOCH_DELTA = 2208988800

NTP_SERVERS = [
    "time1.cloud.tencent.com",
    "ntp.tencent.com",
    "ntp.aliyun.com",
]


def _ntp_offset_from_packet(
    packet: bytes,
    t0: float,
    t3: float,
) -> int | None:
    """从 48 字节 NTP 响应里算「服务器 − 本机」偏移（毫秒）。

    纯函数，便于离线自测（audit/repro_d_time.py）。
    报文不合法返回 None：长度不足、非 server 模式、stratified、
    leap=3（未同步）、发射时间戳缺失、往返超限。
    """
    if not packet or len(packet) < 48:
        return None
    try:
        unpacked = struct.unpack("!12I", packet[:48])
    except struct.error:  # pragma: no cover - 长度已校验，防御性
        return None

    leap = (unpacked[0] >> 30) & 0x3
    mode = (unpacked[0] >> 24) & 0x7
    # stratum 是报文的第 2 个字节，落在第一个 32 位字里
    # （unpacked[1] 是 root delay，别拿错）
    stratum = (unpacked[0] >> 16) & 0xFF
    if leap == 3 or mode not in (4, 5):  # 4=server 5=broadcast
        return None
    if stratum == 0 or stratum > 15:
        return None

    transmit_sec = unpacked[10]
    if transmit_sec == 0:
        return None

    rtt_ms = (t3 - t0) * 1000
    if rtt_ms < 0 or rtt_ms > _NTP_MAX_ROUND_TRIP_MS:
        return None

    server_sec = transmit_sec - _NTP_EPOCH_DELTA
    server_frac = unpacked[11] / (2**32)
    t2 = server_sec + server_frac
    # 经典 NTP 对称偏差算法：offset = t2 - (t0 + t3)/2
    return int((t2 - (t0 + t3) / 2) * 1000)


def _query_ntp_offset_ms(server: str, timeout: float = 1.5) -> int | None:
    """通过 NTP 协议向腾讯云/国家授时中心查询真实毫秒级时间偏差。"""
    try:
        # with 保证超时/异常路径也关闭 fd（原实现只在成功分支 close）
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(timeout)
            t0 = time.time()
            # NTP v3 client packet (48 bytes)
            client.sendto(b"\x1b" + 47 * b"\0", (server, 123))
            data, _ = client.recvfrom(1024)
            t3 = time.time()
    except Exception:  # noqa: BLE001
        return None

    offset = _ntp_offset_from_packet(data, t0, t3)
    if offset is None:
        logger.debug("NTP 响应不可用，忽略该源: %s", server)
        return None
    if abs(offset) > _OFFSET_SANITY_LIMIT_MS:
        logger.warning(
            "NTP 偏移超出合理范围（%+dms，来源 %s），丢弃该样本",
            offset,
            server,
        )
        return None
    return offset


def _date_offset_ms(
    header_value: str | None,
    now_ms: int | None = None,
) -> int | None:
    """把 HTTP Date 头换算成「服务器 − 本机」偏移（毫秒）。

    纯函数，便于离线自测。Date 头是秒精度且被截断，这里统一扣掉
    500ms 截断偏差，剩下的抖动由多采样取中位数吸收。
    """
    if not header_value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(header_value)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        # RFC 7231 规定 Date 为 GMT；缺时区的实现按 UTC 解释，
        # 否则 .timestamp() 会按本机时区换算，整体差一个时区。
        parsed = parsed.replace(tzinfo=timezone.utc)
    local_ms = int(time.time() * 1000) if now_ms is None else now_ms
    try:
        server_ms = int(parsed.timestamp() * 1000) - _DATE_TRUNCATION_BIAS_MS
    except (OverflowError, OSError, ValueError):
        return None
    return server_ms - local_ms


# 离线自测注入点（None = 真实网络）
_TEST_TRANSPORT: httpx.AsyncBaseTransport | None = None


async def _http_date_offsets(samples: int, timeout: float) -> list[int]:
    """采样若干个 Date 头偏移；连接复用、超时分层。"""
    offsets: list[int] = []
    limits = httpx.Limits(max_connections=2, max_keepalive_connections=1)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=min(3.0, timeout)),
        limits=limits,
        follow_redirects=True,
        trust_env=False,
        headers={"User-Agent": "Mozilla/5.0"},
        transport=_TEST_TRANSPORT,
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
            except Exception:  # noqa: BLE001 - 取时失败不应影响主流程
                logger.debug("Date 头取时异常", exc_info=True)
            await asyncio.sleep(0.15)
    return offsets


async def _sync_offset_ms(samples: int = 7, timeout: float = 3.0) -> int | None:
    """真正做一次校准；无法确认时返回 None（与「偏移正好为 0」区分开）。"""
    # 1. 三个授时源并发查询，取第一个可用样本（按配置顺序优先）
    try:
        results = await asyncio.wait_for(
            asyncio.gather(
                *(
                    asyncio.to_thread(_query_ntp_offset_ms, srv)
                    for srv in NTP_SERVERS
                ),
                return_exceptions=True,
            ),
            # 硬上限：socket 超时不覆盖 DNS 解析，getaddrinfo 卡住时
            # to_thread 会一直挂着，绝不能让它拖住调用方（抢购热路径）。
            timeout=max(1.0, min(2.5, timeout)),
        )
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning("NTP 查询超时，回退 HTTP Date 头对时")
        results = []
    for srv, result in zip(NTP_SERVERS, results):
        if isinstance(result, int):
            logger.info("NTP 对齐腾讯官方时间源 (%s): 偏差 %+dms", srv, result)
            return result

    # 2. 回退走 HTTP Date 头采样
    offsets = await _http_date_offsets(max(1, samples), timeout)
    if not offsets:
        logger.warning("时间校准失败（NTP 与 Date 头均不可用），沿用上次偏移")
        return None

    offset = int(median(offsets))
    if abs(offset) > _OFFSET_SANITY_LIMIT_MS:
        logger.warning(
            "Date 头偏移超出合理范围（%+dms），丢弃本次校准", offset
        )
        return None
    if abs(offset) < _DATE_QUANTIZATION_TOLERANCE_MS:
        logger.info(
            "HTTP Date 偏差 %+dms 落在量化误差（±%dms）内，按 0 处理",
            offset,
            _DATE_QUANTIZATION_TOLERANCE_MS,
        )
        return 0

    logger.info("时间偏移 %+dms（采样 %d 次）", offset, len(offsets))
    return offset


async def sync_time_offset(samples: int = 7, timeout: float = 3.0) -> int:
    """返回服务器时间 - 本机时间（毫秒）。

    优先走腾讯云官方权威 NTP (time1.cloud.tencent.com)，毫秒级绝对精准；
    若 UDP 端口被阻断则平滑回退 HTTP Date 头对时。

    对外契约（调度器/管理接口依赖）：返回 int，无法校准时返回 0。
    """
    offset = await _sync_offset_ms(samples=samples, timeout=timeout)
    return 0 if offset is None else offset


_cached_offset_ms: int | None = None
_cached_at: float = 0.0
# 按事件循环分发锁：模块级单锁在多 loop（测试/重载）下会串到别的 loop 上。
# 键用 loop 对象（弱引用），避免 id(loop) 回收复用后脏命中。
_cache_locks: "weakref.WeakKeyDictionary[Any, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def _cache_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _cache_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _cache_locks[loop] = lock
    return lock


async def current_offset_ms() -> int:
    """获取缓存的时间偏移，刷新周期由 TIME_SYNC_INTERVAL_SECONDS 控制。"""
    global _cached_offset_ms, _cached_at
    interval = max(1.0, float(settings.time_sync_interval_seconds))
    # 采样时间戳一律用单调时钟：墙钟被 NTP/人为调整时不能影响缓存寿命
    now = time.monotonic()
    if _cached_offset_ms is not None and now - _cached_at < interval:
        return _cached_offset_ms

    async with _cache_lock():
        now = time.monotonic()
        if _cached_offset_ms is not None and now - _cached_at < interval:
            return _cached_offset_ms
        offset = await _sync_offset_ms()
        _cached_at = time.monotonic()
        if offset is not None:
            _cached_offset_ms = offset
        elif _cached_offset_ms is None:
            # 从未成功过：保持历史行为，对外仍是 0
            _cached_offset_ms = 0
        else:
            # 校准失败时沿用上次成功值，避免把已知偏差清成 0 造成整体错
            logger.warning(
                "本次校准失败，沿用上次偏移 %+dms", _cached_offset_ms
            )
        return _cached_offset_ms
