"""腾讯云秒杀业务封装（异步 Playwright）。

设计要点：
- 登录态以 Playwright storage_state JSON 形式持久化，由调用方存入数据库字段；
- 二维码截图由登录页实时抓取，也由调用方落库；
- 抢购采用「提前量 + 并发 + 短间隔」策略，参考 tencent-server-seckill 的实现思路。
"""

import asyncio
import json
import logging
import random
import time
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median
from typing import Any

import httpx

from app.core.config import settings
from app.core.timeutil import now_local
from app.services.activity import current as current_activity
from app.services.browser import USER_AGENT
from app.services.browser_pool import pool as browser_pool
from app.services.qr import png_bytes_to_data_url

logger = logging.getLogger(__name__)

SECKILL_TIMES = ("10:00", "15:00")

REGIONS = {"上海": 4, "北京": 8, "广州": 1}

NOT_LOGGED_CODES = {
    "NOT-LOGINED",
    "NOT_LOGINED",
    "NOTLOGINED",
    "ERROR",
    "FAIL",
    "UNAUTHORIZED",
}

# 连续多少次传输失败后认定出口已死，回退浏览器（单发模式下 ~N 秒）
_TRANSPORT_FALLBACK_STREAK = 4

# CSRF 失败不代表登录失效，必须回退浏览器复核，绝不能据此判失效
TRANSIENT_CODES = {"CSRF-ERROR", "CSRF_ERROR", "CSRFERROR"}

# 服务端明确拒绝、重试无意义的业务码（再打多少次都不会成功）
BLOCKING_CODES = {
    1100106,  # 相同实名主体已产生付费，不满足新用户条件
    1100107,  # 账号不满足活动条件
    1100110,  # 已达购买上限
    1100111,  # 不满足实名要求
}

# 限频类返回码：命中后必须真正停下来退避，否则会把账号打进持续数分钟的
# 惩罚态（实测 2026-11-03：10 并发齐射后整个开售正秒全部 408）。
THROTTLED_CODES = {
    408,       # 网关层「系统访问频率过快」
    432,       # 网关层限频/风控码（2026-11-10 两场实测均在开售后立刻出现）
    1100205,   # 业务层「当前系统繁忙」
}

QR_SELECTORS = (
    ".accsys-tp-qr__img",
    ".accsys-control-column__scan-qrcode",
    "iframe[src*='open.weixin.qq.com']",
    "img.login-qr",
    "canvas",
    "img[src*='qr']",
    "[class*='qrcode'] img",
    "[class*='qr-code'] img",
    "[class*='qr'] img",
    "[class*='qr'] canvas",
)


# ── HTTP 客户端复用 ────────────────────────────────────────────────
# 每次调用都新建 AsyncClient = 每次都重做 TCP+TLS 握手（跨境代理下
# 200~600ms），登录复核/可用性探测/单发下单都是低频接口，完全可以复用。
# Cookie / CSRF 都是逐请求 header，复用同一条连接不会在账号之间串号。
# keepalive_expiry 取小值：这些接口调用稀疏，避免拿回服务端已关闭的连接
# （httpx 不自动重试已死长连接）。
_SHARED_CLIENTS: "weakref.WeakKeyDictionary[Any, dict[tuple[str | None, float, int], httpx.AsyncClient]]" = (
    weakref.WeakKeyDictionary()
)
# 离线自测注入点（None = 真实网络），见 audit/repro_d_*.py
_TEST_TRANSPORT: httpx.AsyncBaseTransport | None = None


def _client_for(
    proxy: str | None,
    timeout: float,
    max_conn: int = 8,
) -> httpx.AsyncClient:
    """按 (事件循环, 代理, 超时档位) 复用连接池。

    用 WeakKeyDictionary 以 loop 对象本身为键（而不是 id(loop)）：
    id 会被回收复用，重载/多 loop 时可能拿到绑在已关闭 loop 上的旧客户端。
    """
    loop = asyncio.get_running_loop()
    cache = _SHARED_CLIENTS.setdefault(loop, {})
    key = (proxy, float(timeout), max_conn)
    client = cache.get(key)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                timeout,
                connect=min(3.0, timeout),
                pool=min(2.0, timeout),
            ),
            limits=httpx.Limits(
                max_connections=max_conn,
                max_keepalive_connections=max(2, max_conn // 2),
                keepalive_expiry=15.0,
            ),
            follow_redirects=True,
            trust_env=False,
            proxy=proxy,
            http2=False,
            transport=_TEST_TRANSPORT,
        )
        cache[key] = client
    return client


async def aclose_shared_clients() -> None:
    """进程退出时收敛共享连接池（可选，供生命周期钩子调用）。"""
    for loop in list(_SHARED_CLIENTS.keys()):
        cache = _SHARED_CLIENTS.pop(loop)
        for client in cache.values():
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001 - 关连接失败不影响退出
                pass


def _json_body(payload: dict) -> bytes:
    """预序列化请求体：齐射循环里每发都 json.dumps 一次纯属浪费 CPU。"""
    return json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def _code_int(value: object) -> int | None:
    """把上游 code 归一化成 int。

    上游偶尔用字符串回码（"1100205" / "0"），原实现直接和 int 常量比较，
    字符串永远不相等 → 「系统繁忙」退避、1101001 迟到修正、1100136 售罄
    判定全部静默失效。归一化后两种写法都能命中。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        if text and text.lstrip("-").isdigit():
            try:
                return int(text)
            except ValueError:  # pragma: no cover - 位数过长
                return None
    return None


def _backoff_seconds(streak: int, base: float, cap: float) -> float:
    """指数退避 + 抖动。

    指数必须截断：`0.3 * 2 ** (streak-1)` 在 streak≈1100 时
    float 转换直接抛 OverflowError，把整个抢购任务打崩。
    """
    if base <= 0 or cap <= 0:
        return 0.0
    exponent = min(12, max(0, streak - 1))
    value = min(cap, base * (2**exponent))
    if value <= 0:
        return 0.0
    return value * (1.0 + random.uniform(0.0, 0.15))


def login_state_of(result: object) -> str:
    """把 get-vip-info 的返回归类为 ok / not-logged / unknown。"""
    if not isinstance(result, dict) or "code" not in result:
        return "unknown"
    code = result["code"]
    if isinstance(code, bool):
        return "unknown"
    if isinstance(code, (int, float)):
        return "not-logged" if code < 0 else "ok"
    text = str(code).strip().upper()
    if text in TRANSIENT_CODES:
        return "unknown"
    if text in NOT_LOGGED_CODES:
        return "not-logged"
    return "ok" if text else "unknown"


def csrf_token_usable(token: str | None) -> bool:
    return bool(token) and str(token).strip() not in {"0", "null", "undefined"}


def _matching_cookies(
    storage_state: dict | None,
    host: str,
) -> list[tuple[str, str]]:
    """只取真正会发给该域名的 Cookie，并跳过已过期项。

    Playwright storage_state 里同时存在 .cloud.tencent.com / .qcloud.com /
    .cloud.tencent.cn 三套同名 Cookie，全部塞给 httpx 会互相覆盖。
    """
    if not storage_state:
        return []
    now = time.time()
    best: dict[str, tuple[int, str]] = {}
    for cookie in storage_state.get("cookies") or []:
        name = str(cookie.get("name") or "")
        domain = str(cookie.get("domain") or "").lstrip(".")
        if not name or not domain:
            continue
        if host != domain and not host.endswith("." + domain):
            continue
        expires = cookie.get("expires")
        if isinstance(expires, (int, float)) and 0 < expires < now:
            continue
        path = str(cookie.get("path") or "/")
        rank = len(domain) * 100 + len(path)
        if name not in best or rank >= best[name][0]:
            best[name] = (rank, str(cookie.get("value") or ""))
    return [(name, value) for name, (_, value) in best.items()]


async def check_login_http(
    storage_state: dict | None,
    csrf_token: str | None = None,
    proxy: str | None = None,
    attempts: int = 2,
) -> bool | None:
    """用 Cookies + 页面 CSRF token 调 get-vip-info 校验登录态。

    - True：服务端确认已登录
    - False：服务端明确返回未登录（可以据此判失效）
    - None：缺 token / CSRF 失败 / 网络异常，无法确认，调用方回退浏览器

    代理线路会偶发抖动（dial timeout / EOF），单次失败不代表状态未知，
    默认重试一次，避免把普通网络抖动报成「检测未能确认」。
    """
    if not settings.login_state_http_check or not storage_state:
        return None
    if not csrf_token_usable(csrf_token):
        return None

    act = current_activity()
    pairs = _matching_cookies(storage_state, "act-api.cloud.tencent.com")
    if not any(name == "skey" for name, _ in pairs):
        return None

    cookie_header = "; ".join(f"{name}={value}" for name, value in pairs)
    data: object = None
    for attempt in range(max(1, attempts)):
        try:
            client = _client_for(proxy, 8.0)
            response = await client.post(
                act.vip_info_url,
                content=b"{}",
                headers={
                    "User-Agent": USER_AGENT,
                    "Content-Type": "application/json",
                    "Origin": "https://cloud.tencent.com",
                    "Referer": act.activity_url,
                    "Cookie": cookie_header,
                    "x-csrf-token": str(csrf_token).strip(),
                    "sec-fetch-site": "same-site",
                    "sec-fetch-mode": "cors",
                    "sec-fetch-dest": "empty",
                },
            )
            if response.status_code >= 400:
                # 4xx/5xx 属于「拿到了答复但无法判定」，重试也无意义
                return None
            data = response.json()
            break
        except Exception:  # noqa: BLE001 - 网络/解析异常，重试一次再放弃
            data = None
            if attempt + 1 < max(1, attempts):
                await asyncio.sleep(0.4)
                continue
            return None

    state = login_state_of(data)
    if state == "ok":
        return True
    if state == "not-logged":
        return False
    return None


async def check_goods_available(
    storage_state: dict | None,
    csrf_token: str | None = None,
    proxy: str | None = None,
) -> dict | None:
    """开抢前探测商品是否可售（preview=1，不会下单）。

    返回服务端 JSON；无法确认时返回 None，调用方只记录日志，不阻断抢购。
    """
    if not storage_state or not csrf_token_usable(csrf_token):
        return None
    act = current_activity()
    pairs = _matching_cookies(storage_state, "act-api.cloud.tencent.com")
    if not any(name == "skey" for name, _ in pairs):
        return None
    cookie_header = "; ".join(f"{name}={value}" for name, value in pairs)
    try:
        client = _client_for(proxy, 6.0)
        response = await client.post(
            act.check_available_url,
            json={
                "activity_id": act.activity_id,
                "goods": [{"act_id": act.act_id}],
                "preview": 1,
            },
            # 与真实下单复用同一套头：探测和开火必须长得一样，
            # 否则「探测通过、开火被拒」会变成难以解释的现场
            headers=_http_purchase_headers(
                cookie_header, str(csrf_token).strip(), act
            ),
        )
        if response.status_code >= 400:
            return {"code": response.status_code, "msg": response.text[:200]}
        return response.json()
    except Exception as exc:  # noqa: BLE001
        logger.debug("商品可用性探测失败: %s", exc)
        return None


def qualification_of(available: dict | None) -> tuple[bool | None, str]:
    """从 check-available 的返回里读出「这个账号本场有没有购买资格」。

    check-available 的 data[0] 里有三个互斥字段：
    ``available``（商品总库存）、``user_available``（账号自身额度）、
    ``idcard_available``（实名额度）。真正决定能不能下单的是后两个；
    只看 available 会出现「库存有货、账号没额度」却照样打满一整场的浪费。

    返回 (有资格?, 说明)。无法判定时返回 (None, 原因)，调用方不得据此拦截。
    """
    if not isinstance(available, dict):
        return None, "无探测结果"
    code = available.get("code")
    if code != 0:
        return None, f"探测返回 code={code} {str(available.get('msg') or '')[:60]}"
    data = available.get("data")
    if not isinstance(data, list) or not data:
        return None, "探测结果缺少 data"
    row = data[0]
    if not isinstance(row, dict):
        return None, "探测结果格式异常"
    user_ok = row.get("user_available")
    idcard_ok = row.get("idcard_available")
    total = row.get("available")
    if user_ok == 0 and idcard_ok == 0:
        # 两个额度都是 0：账号层面明确不可买
        return False, (
            f"账号无本场额度（user_available=0, idcard_available=0, "
            f"total_available={total}）"
        )
    if user_ok == 1 or idcard_ok == 1:
        return True, (
            f"账号有额度（user_available={user_ok}, idcard_available={idcard_ok}）"
        )
    return None, f"额度字段不可判定（{user_ok}/{idcard_ok}）"


class CsrfRejected(Exception):
    """do-goods 返回 CSRF-ERROR，token 已失效，需要浏览器刷新。"""


# HTTP 通道尽量对齐「Chrome 页面里的一段 fetch」。缺 sec-ch-ua / accept-language /
# priority 这几个头，是最容易被边缘风控拿来做低成本识别的信号（TLS 指纹仍然无法
# 完全对齐，但头部一致性能把「明显不是浏览器」这一档风险消掉）。
_CHROME_UA_HINTS = {
    "accept": "*/*",
    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
    "priority": "u=1, i",
    "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}


def _http_purchase_headers(cookie_header: str, csrf_token: str, act) -> dict:  # noqa: ANN001
    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Origin": "https://cloud.tencent.com",
        "Referer": act.activity_url,
        "Cookie": cookie_header,
        "x-csrf-token": csrf_token,
        "sec-fetch-site": "same-site",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
    }
    if settings.seckill_http_browser_headers:
        headers.update(_CHROME_UA_HINTS)
    return headers


async def do_goods_http_once(
    storage_state: dict | None,
    csrf_token: str | None,
    goods_param: dict,
    proxy: str | None = None,
) -> dict | None:
    """单次 HTTP do-goods（preview=0，真实下单）。

    返回服务端 JSON；token 失效抛 CsrfRejected；网络异常返回 None。
    """
    if not storage_state or not csrf_token_usable(csrf_token):
        return None
    act = current_activity()
    pairs = _matching_cookies(storage_state, "act-api.cloud.tencent.com")
    if not any(name == "skey" for name, _ in pairs):
        return None
    cookie_header = "; ".join(f"{name}={value}" for name, value in pairs)
    payload = {
        "activity_id": act.activity_id,
        "goods": [
            {
                "act_id": act.act_id,
                "type": act.type,
                "goods_param": goods_param,
            }
        ],
        "agent_channel": {
            "fromChannel": "",
            "fromSales": "",
            "fromUrl": "",
            "isAgentClient": False,
        },
        "preview": 0,
    }
    headers = _http_purchase_headers(cookie_header, str(csrf_token).strip(), act)
    try:
        client = _client_for(proxy, 6.0)
        response = await client.post(
            act.do_goods_url,
            json=payload,
            headers=headers,
        )
    except Exception:  # noqa: BLE001 - 网络异常交给调用方继续重试
        return None
    if response.status_code >= 400:
        text = response.text[:200]
        if "CSRF" in text.upper():
            raise CsrfRejected(text)
        return {"code": response.status_code, "msg": text}
    try:
        return response.json()
    except Exception:  # noqa: BLE001
        return {"code": -3, "msg": "bad response"}


async def is_login_state_valid(
    storage_state: dict | None,
    csrf_token: str | None = None,
    proxy: str | None = None,
) -> bool | None:
    """校验登录态：HTTP 明确时直接返回，否则回退浏览器。

    None 表示无法确认（不要据此把登录态标记为失效）。
    """
    probe = await probe_login_auth(storage_state, csrf_token, proxy)
    return probe.valid


@dataclass(frozen=True)
class LoginProbe:
    valid: bool | None
    csrf_token: str | None = None


async def probe_login_auth(
    storage_state: dict | None,
    csrf_token: str | None = None,
    proxy: str | None = None,
) -> LoginProbe:
    """校验登录态并尽量带回新的 CSRF token。"""
    if not storage_state:
        return LoginProbe(False)

    http_result = await check_login_http(storage_state, csrf_token, proxy)
    if http_result is not None:
        return LoginProbe(http_result, csrf_token if http_result else None)

    client = TencentClient(storage_state, proxy=proxy)
    try:
        await client.start(light=True)
        state = await client.probe_login_state()
        if state == "ok":
            token = await client.capture_csrf_token(timeout=3) or csrf_token
            return LoginProbe(True, token)
        if state == "not-logged":
            return LoginProbe(False)
        return LoginProbe(None)
    finally:
        await client.close()


class _SlotInflight:
    """按出口限制同时在途的请求数。

    多个账号可能共用一个出口 IP；窗口内限频是按 IP/账号算的，
    如果每个账号都放开并发，叠加起来会互相把对方限频（实测 6 并发就 408）。
    这里按 IP 卡上限，账号内并发再高也不会超过它。

    **没有代理出口时同样要限**：那种情况下所有任务共用本机公网 IP，
    比代理场景更需要一个共享上限，否则 5 张卡在同一秒各发 8 发，
    只会一起被判 408（惩罚按 IP 算，且持续数分钟）。
    """

    DIRECT_KEY = "direct"

    def __init__(self) -> None:
        self._limits: dict[tuple[int, str], asyncio.Semaphore] = {}

    def acquire(self, proxy: str | None) -> asyncio.Semaphore | None:
        loop_id = id(asyncio.get_running_loop())
        if proxy:
            limit = settings.seckill_http_max_inflight_per_slot
            key = (loop_id, proxy)
        else:
            limit = settings.seckill_http_max_inflight_direct
            key = (loop_id, self.DIRECT_KEY)
        if limit <= 0:
            return None
        sem = self._limits.get(key)
        if sem is None:
            sem = asyncio.Semaphore(limit)
            self._limits[key] = sem
        return sem


_slot_inflight = _SlotInflight()


async def rapid_purchase_http(
    storage_state: dict | None,
    csrf_token: str | None,
    goods_param: dict,
    proxy: str | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[bool, dict | None]:
    """纯 HTTP 抢购突发：并发 × 时长 × 首单中止，与浏览器版同参数。

    返回 (success, deal)。中途遇到 CsrfRejected（token 失效）时返回
    (False, {"__csrf_rejected": True})，调用方回退浏览器路径。
    """
    act = current_activity()
    # HTTP 通道用独立节流参数：腾讯接口对单 IP 限频（408），
    # 高并发只会在开售前把额度烧光，反而抢不到。
    concurrency = max(1, settings.seckill_http_concurrency)
    duration = max(1, settings.seckill_duration)
    interval = max(0, settings.seckill_http_interval_ms) / 1000
    max_backoff = max(0, settings.seckill_http_max_backoff_ms) / 1000

    if not csrf_token_usable(csrf_token):
        return False, {"__csrf_rejected": True}
    pairs = _matching_cookies(storage_state, "act-api.cloud.tencent.com")
    if not any(name == "skey" for name, _ in pairs):
        return False, {"__csrf_rejected": True}
    cookie_header = "; ".join(f"{name}={value}" for name, value in pairs)
    headers = _http_purchase_headers(cookie_header, str(csrf_token).strip(), act)

    payload_base = {
        "activity_id": act.activity_id,
        "goods": [
            {
                "act_id": act.act_id,
                "type": act.type,
                "goods_param": goods_param,
            }
        ],
        "agent_channel": {
            "fromChannel": "",
            "fromSales": "",
            "fromUrl": "",
            "isAgentClient": False,
        },
        "preview": 0,
    }
    # 预序列化：齐射期间每发都 json.dumps 一次是纯 CPU 浪费
    body = _json_body(payload_base)

    async def notify(message: str) -> None:
        logger.info(message)
        if on_progress is not None:
            await on_progress(message)

    csrf_rejected = False
    success_deal: dict | None = None
    success_count_total = 0
    # 记录最后一轮的返回码与文案，未抢到时要能在日志里看出原因
    last_results: dict[str, str] = {}
    attempts = 0
    # 单连接池复用 TLS 连接；连接数随并发放开
    limits = httpx.Limits(
        max_connections=max(concurrency * 2, 20),
        max_keepalive_connections=concurrency,
    )
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(6.0, connect=3.0, pool=2.0),
            limits=limits,
            trust_env=False,
            proxy=proxy,
            http2=False,
            transport=_TEST_TRANSPORT,
        ) as client:
            # 开抢瞬间不要一口气打满：实测窗口内 3 并发就会立刻 408，
            # 一旦被限，后面 10 秒几乎全都作废。所以从 1 个并发起步，
            # 每收到一个「没被限频」的响应加 1，直到配置上限（AIMD）。
            max_concurrency = max(
                concurrency, settings.seckill_http_burst_concurrency
            )
            ramp_step = max(1, settings.seckill_http_ramp_step)
            start_concurrency = max(
                1, min(max_concurrency, settings.seckill_http_start_concurrency)
            )
            await notify(
                f"HTTP 抢购开始：从 {start_concurrency} 并发起步，"
                f"逐步升到 {max_concurrency}，连续补发不等整批，持续 {duration}s"
            )

            limiter = _slot_inflight.acquire(proxy)

            async def fire() -> object:
                nonlocal attempts
                attempts += 1
                if limiter is None:
                    return await client.post(
                        act.do_goods_url,
                        content=body,
                        headers=headers,
                    )
                async with limiter:
                    return await client.post(
                        act.do_goods_url,
                        content=body,
                        headers=headers,
                    )

            # 流水线：保持 effective 个在途，任何一个返回就立刻补一个，
            # 不再像以前那样等整批都回来（一批里最慢的那个会拖死整轮）。
            rate_limited = 0
            transport_fail_streak = 0
            transport_total = 0
            got_response_ever = False
            started = time.monotonic()
            # 从最小并发起步，避免开场就被限频
            effective = start_concurrency
            inflight: set[asyncio.Task] = set()
            next_launch = started

            def top_up() -> None:
                """补满在途，受最小发起间隔约束。

                原实现对这段逻辑抄了两份（等待前 / 处理结果前），行为完全
                相同；收敛到单点，避免以后只改一处导致两处节奏不一致。
                """
                nonlocal next_launch
                now = time.monotonic()
                while (
                    len(inflight) < effective
                    and now - started < duration
                    and now >= next_launch
                ):
                    inflight.add(asyncio.create_task(fire()))
                    now = time.monotonic()
                    next_launch = now + interval

            while not success_deal:
                elapsed = time.monotonic() - started
                if elapsed >= duration:
                    break
                if csrf_rejected:
                    break

                # 补满在途（受最小发起间隔约束）
                top_up()

                if not inflight:
                    await asyncio.sleep(0.01)
                    continue

                done, inflight = await asyncio.wait(
                    inflight,
                    timeout=max(0.0, min(0.05, duration - elapsed)),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    continue

                # 先补发再处理结果：槽位空着的每一毫秒都是白丢的机会
                top_up()

                not_started = False
                limited_now = False
                transport_errors = 0
                blocked_reason: str | None = None
                for task in done:
                    try:
                        response = task.result()
                    except Exception:  # noqa: BLE001 - 单次失败不影响整体
                        transport_errors += 1
                        transport_total += 1
                        transport_fail_streak += 1
                        continue
                    transport_fail_streak = 0
                    got_response_ever = True
                    if response.status_code in (408, 432):
                        # 408 是网关「系统访问频率过快」，432 是网关的限频/风控码，
                        # 两者都按出口 IP 判定，必须当作限频处理而不是普通 4xx
                        limited_now = True
                        continue
                    if response.status_code >= 400:
                        text = response.text[:200]
                        if "CSRF" in text.upper():
                            csrf_rejected = True
                        elif "频率" in text or "频繁" in text:
                            limited_now = True
                        continue
                    try:
                        data = response.json()
                    except Exception:  # noqa: BLE001
                        transport_errors += 1
                        continue
                    if isinstance(data, dict) and _code_int(data.get("code")) == 0:
                        success_count_total += 1
                        if success_deal is None:
                            success_deal = data
                    elif isinstance(data, dict):
                        code = str(data.get("code"))
                        code_num = _code_int(code)
                        last_results[code] = str(data.get("msg") or "")[:60]
                        # 服务端走 body 里的 code 表达 CSRF 失效（HTTP 仍是 200）
                        if code.upper() in TRANSIENT_CODES:
                            csrf_rejected = True
                        if _is_blocking_code(code):
                            # 只记账，本批处理完再判定：
                            # 同一批里可能已有成功响应，直接 return 会把抢到的单丢掉。
                            blocked_reason = blocked_reason or str(
                                data.get("msg") or f"code {code}"
                            )
                        if code_num == 1101001 or "尚未开始" in str(data.get("msg")):
                            not_started = True
                        if "频率" in str(data.get("msg") or ""):
                            limited_now = True

                if success_count_total > 1:
                    await notify(
                        f"共出现 {success_count_total} 个成功响应，仅记录第一单，"
                        "请到腾讯云控制台确认是否多单"
                    )
                # 成功优先于任何「拒绝」结论：抢到了就是抢到了
                if success_deal:
                    break
                if blocked_reason is not None:
                    for pending in inflight:
                        pending.cancel()
                    if inflight:
                        await asyncio.gather(*inflight, return_exceptions=True)
                    return False, {"__blocked": blocked_reason}
                if csrf_rejected:
                    # token 已死，继续打满时长只会浪费抢购窗口，立刻回退浏览器
                    await notify("HTTP 通道 CSRF 已失效，立即回退浏览器")
                    break
                # 传输层失败判定不能用 last_results（它在整场内累积，
                # 只要收到过一个业务码，之后代理全挂也会被算成「未抢到」）。
                # 用两个独立条件：
                #   a) 整场从未收到任何服务端响应（开打即连不上）；
                #   b) 连续多次传输失败（打到一半出口断了）。
                if (
                    transport_fail_streak >= _TRANSPORT_FALLBACK_STREAK
                    or (transport_errors and not got_response_ever)
                ):
                    await notify(
                        f"HTTP 请求连续失败（网络/代理异常，本场累计 "
                        f"{transport_total} 次），回退浏览器通道"
                    )
                    for pending in inflight:
                        pending.cancel()
                    if inflight:
                        await asyncio.gather(*inflight, return_exceptions=True)
                    return False, {"__transport_failed": transport_total}

                # 限频处理：退避时长设为 0 时完全不退避，保持固定节奏单发试探
                if limited_now:
                    rate_limited += 1
                    # 指数被截断（_backoff_seconds）：原式 0.3*2**(n-1) 在
                    # n≈1100 时 float 转换抛 OverflowError，直接把任务打崩
                    backoff = _backoff_seconds(rate_limited, 0.3, max_backoff)
                    previous = effective
                    effective = max(1, effective // 2)
                    if backoff > 0:
                        if effective != previous:
                            await notify(
                                f"命中接口限频，并发 {previous} → {effective}，"
                                f"退避 {backoff * 1000:.0f}ms"
                            )
                        next_launch = time.monotonic() + backoff
                        await asyncio.sleep(backoff)
                    elif rate_limited == 1:
                        # 配置为不退避：只提示一次，继续按固定节奏单发
                        await notify(
                            f"命中接口限频（并发 {effective}），按配置不退避，"
                            "保持固定节奏继续试探"
                        )
                elif not_started:
                    rate_limited = 0
                    # 还没开售：不降并发，但也不急着加压
                    next_launch = time.monotonic() + 0.1
                else:
                    rate_limited = 0
                    if effective < max_concurrency:
                        effective = min(max_concurrency, effective + ramp_step)

            # duration 到期时几乎总有一发在途。do-goods 不是幂等接口：
            # 直接 cancel 只断本地连接，服务端可能已经建单——那样我们会把
            # 「已生成订单」记成「未抢到」。先给一个收口窗口等它返回，
            # 拿到的响应按同样规则判定；超时才真正取消。
            if inflight:
                done_drain, pending = await asyncio.wait(
                    inflight, timeout=2.0
                )
                for task in done_drain:
                    try:
                        response = task.result()
                    except Exception:  # noqa: BLE001 - 收口阶段的失败不再处理
                        continue
                    if response.status_code == 200:
                        try:
                            data = response.json()
                        except Exception:  # noqa: BLE001
                            continue
                        if isinstance(data, dict) and _code_int(data.get("code")) == 0:
                            success_count_total += 1
                            if success_deal is None:
                                success_deal = data
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
    except CsrfRejected:  # noqa: BLE001 - 理论上不会从这里抛出，保险起见
        csrf_rejected = True

    if success_deal and _code_int(success_deal.get("code")) == 0:
        deal = success_deal.get("data") or {}
        await notify(
            "下单成功: "
            f"{(deal.get('deal_names') or ['?'])[0]} / "
            f"{deal.get('big_deal_no', '?')}"
        )
        return True, deal

    detail = ""
    if last_results:
        items = list(last_results.items())[:3]
        detail = "，返回 " + "；".join(
            f"{code}×{msg}" if msg else code for code, msg in items
        )
    if rate_limited and not detail:
        # 整场都被限频时 last_results 是空的（408 走 HTTP 状态码），
        # 不写清楚会被当成「售罄」，无法判断该换出口还是放弃。
        detail = f"，全场限频 {rate_limited} 次（408 系统访问频率过快）"
    await notify(
        f"HTTP 抢购结束，共 {attempts} 次请求，未抢到"
        + detail
        + ("（CSRF 已失效）" if csrf_rejected else "")
    )
    if csrf_rejected and not success_deal:
        return False, {"__csrf_rejected": True}
    return False, None


@dataclass(frozen=True)
class FanoutSlot:
    """一个可用出口：标签 + 本地 socks/http 代理地址。"""

    label: str
    proxy: str


# 每个出口常驻一个客户端：开抢前预热好 TLS，开售瞬间零握手成本。
# 关掉 keepalive 之外的东西（trust_env=False），避免继承宿主机代理环境。
# 键里用 loop 对象本身（WeakKeyDictionary）而不是 id(loop)：客户端与连接池
# 绑定在创建它的 loop 上，进程内换 loop（测试、热重载）复用旧客户端只会得到
# 「Event loop is closed」，而 id 会被回收复用，撞上就是脏命中。
_FANOUT_CLIENTS: "weakref.WeakKeyDictionary[Any, dict[str, httpx.AsyncClient]]" = (
    weakref.WeakKeyDictionary()
)


def fanout_client(proxy: str) -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    cache = _FANOUT_CLIENTS.setdefault(loop, {})
    client = cache.get(proxy)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, connect=6.0),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=4),
            trust_env=False,
            proxy=proxy,
            http2=False,
            transport=_TEST_TRANSPORT,
        )
        cache[proxy] = client
    return client


async def aclose_fanout_clients() -> None:
    """收敛所有常驻出口客户端（供进程退出钩子调用）。"""
    for loop in list(_FANOUT_CLIENTS.keys()):
        cache = _FANOUT_CLIENTS.pop(loop)
        for client in cache.values():
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass


async def warmup_fanout_slots(
    slots: list[FanoutSlot],
    csrf_token: str | None = None,
) -> int:
    """开抢前把每个出口的 TCP/TLS 连接建好（只读接口，不消耗下单额度）。"""
    act = current_activity()
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "x-csrf-token": str(csrf_token or "").strip(),
    }

    async def one(slot: FanoutSlot) -> bool:
        try:
            await fanout_client(slot.proxy).post(
                act.vip_info_url, json={}, headers=headers
            )
            return True
        except Exception:  # noqa: BLE001
            return False

    results = await asyncio.gather(*(one(s) for s in slots))
    return sum(1 for r in results if r)


async def measure_slot_rtt_ms(
    proxy: str | None,
    csrf_token: str | None = None,
    timeout: float = 3.0,
    samples: int = 1,
) -> float | None:
    """用只读的 get-vip-info 测一次往返，不消耗 do-goods 的下单额度。

    关键：必须复用 :func:`fanout_client` 的常驻连接来测。此前每次新建
    ``AsyncClient``，测到的是「冷连接 = TCP+TLS 握手 + 往返」，而真正开火用的是
    已预热的 keep-alive 连接。两者能差 100~300ms，用它算提前量会让请求整体
    提前抵达，快出口因此被判「尚未开始」（实测 2026-11-10 10:00 场次 3 次
    1101001 即由此而来）。
    """
    act = current_activity()
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "x-csrf-token": str(csrf_token or "").strip(),
    }
    n = max(1, samples)
    values: list[float] = []
    try:
        # 有代理时复用预热好的出口连接；没有代理时也复用（原实现在异常
        # 路径上漏了 aclose，等于每次测速漏一个连接池）。
        client = (
            fanout_client(proxy)
            if proxy
            else _client_for(None, timeout, max_conn=2)
        )
        for _ in range(n):
            started = time.perf_counter()
            await client.post(act.vip_info_url, json={}, headers=headers)
            values.append((time.perf_counter() - started) * 1000)
    except Exception:  # noqa: BLE001
        return None
    if not values:
        return None
    # 首采样仍可能带着建连成本（预热失败时），多采样时丢掉第一个
    if len(values) >= 3:
        values = values[1:]
    return float(median(values))


def resolve_slot_advance_ms(
    rtt_ms: float | None,
    margin_ms: int | None = None,
) -> int:
    """把一个出口的实测往返延迟换算成「该提前多少毫秒发出」。

    目标：让这一发在开售正秒后 ``margin_ms`` 到达服务端。
    提前量 = 单程延迟 − margin。早到会换「尚未开始」并白烧额度，
    晚到会被前面的人挤到队尾，所以 margin 取小的正数。
    """
    if not rtt_ms or rtt_ms <= 0:
        return max(0, settings.seckill_fanout_advance_min_ms)
    ratio = min(0.9, max(0.2, settings.seckill_fanout_one_way_ratio))
    one_way = rtt_ms * ratio
    if margin_ms is None:
        margin_ms = settings.seckill_landing_margin_ms
    value = int(one_way - max(0, margin_ms))
    return int(
        max(
            settings.seckill_fanout_advance_min_ms,
            min(settings.seckill_fanout_advance_max_ms, value),
        )
    )


async def measure_slots_rtt(
    slots: list["FanoutSlot"],
    csrf_token: str | None = None,
) -> dict[str, float | None]:
    """并发实测所有出口的往返延迟（复用预热连接）。

    先 warmup 再测，保证测到的是「开火时真实会用到的那条连接」的延迟。
    """
    if not slots:
        return {}
    await warmup_fanout_slots(slots, csrf_token)
    samples = max(1, settings.seckill_fanout_rtt_samples)
    rtts = await asyncio.gather(
        *(
            measure_slot_rtt_ms(s.proxy, csrf_token, samples=samples)
            for s in slots
        )
    )
    return {slot.label: rtt for slot, rtt in zip(slots, rtts)}


async def rapid_purchase_fanout(
    storage_state: dict | None,
    csrf_token: str | None,
    goods_param: dict,
    slots: list[FanoutSlot],
    on_progress: Callable[[str], Awaitable[None]] | None = None,
    per_slot: int = 3,
    wave_gap_ms: int = 130,
    duration_s: int = 12,
    max_per_slot: int = 8,
    slow_gap_ms: int = 500,
    slot_advance_ms: dict[str, int] | None = None,
    session_monotonic: float | None = None,
) -> tuple[bool, dict | None]:
    """多出口齐射（fan-out）抢购。

    实测结论（2026-11-03 现场探测）：
    * ``408 系统访问频率过快`` 是**按出口 IP** 判的硬惩罚，一旦触发会持续
      数十分钟，期间任何请求都被拒；
    * 单 IP 的安全并发在 6 以下，10 并发齐射必然把该 IP 打进惩罚态；
    * 因此「一个 IP 打很多发」是自杀，正确做法是「很多 IP 各打几发」。

    2026-11-10 修正：此前所有出口用同一个提前量（取最快出口的 RTT），
    结果是快出口提前抵达被判「尚未开始」（1101001）、慢出口拖在队尾吃
    「系统繁忙」（1100205）。现在每个出口按自己的实测 RTT 算提前量，
    使**到达服务端的时刻**对齐到开售正秒之后 ``margin`` 毫秒，
    而不是让**发出时刻**对齐。这才是「齐发」的正确含义。
    """
    act = current_activity()
    if not csrf_token_usable(csrf_token):
        return False, {"__csrf_rejected": True}
    if not storage_state:
        return False, {"__csrf_rejected": True}
    pairs = _matching_cookies(storage_state, "act-api.cloud.tencent.com")
    if not any(name == "skey" for name, _ in pairs):
        return False, {"__csrf_rejected": True}
    cookie_header = "; ".join(f"{name}={value}" for name, value in pairs)
    headers = _http_purchase_headers(cookie_header, str(csrf_token).strip(), act)
    payload = {
        "activity_id": act.activity_id,
        "goods": [
            {
                "act_id": act.act_id,
                "type": act.type,
                "goods_param": goods_param,
            }
        ],
        "agent_channel": {
            "fromChannel": "",
            "fromSales": "",
            "fromUrl": "",
            "isAgentClient": False,
        },
        "preview": 0,
    }
    # 预序列化：齐射期间每发都 json.dumps 一次纯属浪费 CPU
    body = _json_body(payload)

    async def notify(message: str) -> None:
        logger.info(message)
        if on_progress is not None:
            await on_progress(message)

    if not slots:
        return False, None

    advances = dict(slot_advance_ms or {})
    spread = (
        f"，提前量 {min(advances.values())}~{max(advances.values())}ms（逐出口实测）"
        if advances
        else ""
    )
    await notify(
        f"多出口齐射开始：{len(slots)} 个出口 × 每口 {per_slot} 发"
        f"（间隔 {wave_gap_ms}ms）{spread}，持续 {duration_s}s"
    )

    codes: dict[str, int] = {}
    attempts = 0
    success_deal: dict | None = None
    dead_slots: set[str] = set()
    slot_cooldown: dict[str, float] = {}
    congestion_streak: dict[str, int] = {}
    # 逐出口「迟到修正」：命中 1101001「尚未开始」说明这一发到早了，
    # 下一发就该晚一点发。这是全场唯一无歧义的到达时刻反馈信号
    # （1100205 含义模糊，不能反推早晚），所以只拿它做闭环修正。
    slot_late_ms: dict[str, float] = {}
    slot_late_hits: set[str] = set()   # 已经因早到被修正过的出口
    slot_fail_streak: dict[str, int] = {}
    sold_out = False
    per_slot_sent: dict[str, int] = dict.fromkeys((s.label for s in slots), 0)
    lock = asyncio.Lock()

    clients: dict[str, httpx.AsyncClient] = {
        slot.label: fanout_client(slot.proxy) for slot in slots
    }

    async def fire(slot: FanoutSlot) -> None:
        nonlocal attempts, success_deal, sold_out
        async with lock:
            if success_deal is not None or sold_out:
                return
            if per_slot_sent[slot.label] >= max_per_slot:
                return
            per_slot_sent[slot.label] += 1
            attempts += 1
        client = clients[slot.label]
        try:
            response = await client.post(
                act.do_goods_url,
                content=body,
                headers=headers,
            )
        except Exception:  # noqa: BLE001 - 传输失败按 -2 记，不影响其他出口
            async with lock:
                codes["-2"] = codes.get("-2", 0) + 1
                fails = slot_fail_streak.get(slot.label, 0) + 1
                slot_fail_streak[slot.label] = fails
                # 连续传输失败说明这条出口的隧道已经断了，继续喂它只是
                # 把本就很短的开售窗口烧在必然超时的请求上（实测 15:00
                # 场次 35 发里有 5 发是纯浪费）。连续 3 次即踢掉。
                if fails >= max(1, settings.seckill_fanout_fail_streak_limit):
                    dead_slots.add(slot.label)
            return
        if response.status_code in (408, 432):
            # 408「系统访问频率过快」与 432 都是网关层的限频/风控码，
            # 按出口 IP 判定且会持续一段时间。此前只处理 408，432 被
            # 当成普通 4xx 计数后继续往同一个 IP 上补发，等于持续加压。
            async with lock:
                codes[str(response.status_code)] = (
                    codes.get(str(response.status_code), 0) + 1
                )
                dead_slots.add(slot.label)
            logger.warning(
                "出口 %s 被 %s 限频，本场不再使用",
                slot.label,
                response.status_code,
            )
            return
        if response.status_code >= 400:
            async with lock:
                codes[f"HTTP{response.status_code}"] = (
                    codes.get(f"HTTP{response.status_code}", 0) + 1
                )
            return
        try:
            data = response.json()
        except Exception:  # noqa: BLE001
            async with lock:
                codes["BADJSON"] = codes.get("BADJSON", 0) + 1
            return
        if not isinstance(data, dict):
            return
        code = data.get("code")
        # 上游偶尔用字符串回码，归一化后才能命中下面的常量比较
        code_num = _code_int(code)
        async with lock:
            key = str(code)
            codes[key] = codes.get(key, 0) + 1
            slot_fail_streak.pop(slot.label, None)
            # 收到任何业务响应（非繁忙）就说明这个出口已经缓过来了，
            # 清零连续繁忙计数，下一发回到最短退避
            if code_num != 1100205:
                congestion_streak.pop(slot.label, None)
            if code_num == 0 and success_deal is None:
                success_deal = data
                return
            if code_num == 1100136:
                sold_out = True
            not_started_now = code_num == 1101001 or "尚未开始" in str(
                data.get("msg") or ""
            )
            if not_started_now:
                # 到早了：这一发落在闸门开启之前，白烧了一次额度。
                # 把该出口的发射时刻整体后移，下一发就能落进窗口。
                # 该出口第一次命中时直接把「剩余提前量」砍半（几何收敛），
                # 否则偏差大时要浪费好几发才追得回来；之后再按固定步长微调。
                step = max(1, settings.seckill_fanout_late_step_ms)
                cap = max(0, settings.seckill_fanout_late_max_ms)
                adv = advances.get(slot.label)
                if adv is None:
                    adv = resolve_slot_advance_ms(None)
                cur = slot_late_ms.get(slot.label, 0.0)
                remaining = max(0.0, adv - cur)
                if slot.label not in slot_late_hits:
                    slot_late_hits.add(slot.label)
                    bump = max(step, remaining * 0.5)
                else:
                    bump = step
                slot_late_ms[slot.label] = min(cap, cur + bump)
            else:
                # 拿到其它业务响应说明这一发已越过闸门；默认不回撤迟到修正
                # （波次递增排程，回撤会让下一发重新早到，形成震荡）
                if settings.seckill_fanout_late_recover:
                    cur = slot_late_ms.get(slot.label, 0.0)
                    if cur > 0:
                        slot_late_ms[slot.label] = max(
                            0.0,
                            cur - max(1, settings.seckill_fanout_late_step_ms) / 2,
                        )
            if code_num == 1100205:
                # 「系统繁忙」是软限流：让这个出口歇一会，但不判死，
                # 真正开售时它照样有机会抢到。
                # 连续命中越多歇得越久（柔性加压），一收到正常响应立刻清零，
                # 避免像以前那样对每个出口都固定歇 500ms——那会把本来就
                # 只是一时拥挤的出口拖出整场窗口。
                streak = congestion_streak.get(slot.label, 0) + 1
                congestion_streak[slot.label] = streak
                base = max(0, settings.seckill_fanout_congestion_backoff_ms)
                cap = max(base, settings.seckill_fanout_congestion_max_backoff_ms)
                backoff = min(cap, base * (2 ** min(streak - 1, 5)))
                slot_cooldown[slot.label] = (
                    time.monotonic() + backoff / 1000
                )

    # 在途发射任务的强引用集合（在 try 之前定义，异常路径也能安全收口）
    launch_tasks: set[asyncio.Task] = set()
    try:
        # 所有波次都相对 T0 排程，绝不从「当前时刻」起算 deadline——
        # 否则开售前的等待时间会被算进抢购时长，波次全部落在 T0 之前，
        # 换来一串「秒杀尚未开始」并白烧限频额度。
        base = (
            session_monotonic if session_monotonic is not None else time.monotonic()
        )
        deadline = base + max(1, duration_s)
        burst_gap_s = max(0.0, wave_gap_ms / 1000.0)
        slow_gap_s = max(0.0, slow_gap_ms / 1000.0)

        def wave_at(index: int) -> float:
            """第 index 波（从 1 起）的计划发射时刻；到达时刻 = 该值 + margin。"""
            if index <= 1:
                return base
            if index <= per_slot:
                return base + (index - 1) * burst_gap_s
            return (
                base
                + max(0, per_slot - 1) * burst_gap_s
                + (index - per_slot) * slow_gap_s
            )

        def launch_time(slot: FanoutSlot, index: int) -> float:
            """该出口在第 index 波应发出的时刻（monotonic）。

            提前量本身就是「单程 − margin」，所以
            发出时刻 = 波次目标时刻 − 提前量 → 到达 = 波次目标 + margin。
            再减去 ``slot_late_ms``（该出口累计的迟到修正）：
            命中过「尚未开始」的出口会被推后发射，落回闸门之后。
            """
            advance = advances.get(slot.label)
            if advance is None:
                advance = resolve_slot_advance_ms(None)
            late = slot_late_ms.get(slot.label, 0.0)
            floor = max(0, settings.seckill_fanout_advance_min_ms)
            eff = max(floor, advance - late)
            return wave_at(index) - eff / 1000.0

        async def launch(slot: FanoutSlot, index: int) -> None:
            delay = launch_time(slot, index) - time.monotonic()
            if delay > 0.0005:
                await asyncio.sleep(delay)
            await fire(slot)

        # 必须持有在途发射任务的强引用：asyncio 只保存弱引用，
        # 没人引用的任务可能在 await 点被 GC 掉（这一发请求直接消失），
        # 异常也会退化成「Task exception was never retrieved」。
        def spawn(slot: FanoutSlot, index: int) -> None:
            task = asyncio.create_task(launch(slot, index))
            launch_tasks.add(task)
            task.add_done_callback(launch_tasks.discard)

        # 第一波：各出口按自己的提前量错开发射，使请求同时抵达服务端
        for _slot in slots:
            spawn(_slot, 1)

        wave = 2
        while time.monotonic() < deadline and success_deal is None and not sold_out:
            # 门限必须是「本波最早那个出口的发射时刻」，不能是 wave_at(wave)。
            # 因为 launch() 里还要减去各出口的提前量，而提前量通常大于波次间隔
            # （提前量 100ms、间隔 130ms 时就已经不等了）。若等到 wave_at 再建
            # 任务，launch_time 早已过去，launch() 会立刻开火，提前量对第 2 波
            # 之后完全失效——实测就是这样丢掉修正的。
            now = time.monotonic()
            gate = min(
                (
                    wave_at(wave)
                    - max(
                        0.0,
                        advances.get(s.label, settings.seckill_fanout_advance_min_ms)
                        - slot_late_ms.get(s.label, 0.0),
                    )
                    / 1000.0
                    for s in slots
                    if s.label not in dead_slots
                ),
                default=wave_at(wave),
            )
            if gate > now:
                # 还没到最早出口该出发的时刻，等到点再说（短轮询以响应成功）
                await asyncio.sleep(min(gate - now, 0.2))
                continue
            alive = [
                s
                for s in slots
                if s.label not in dead_slots
                and slot_cooldown.get(s.label, 0.0) <= now
            ]
            if not alive:
                # 全在冷却：等最短的那个冷却完，别空转
                pending = [
                    v for k, v in slot_cooldown.items() if k not in dead_slots
                ]
                if pending:
                    wait = max(0.02, min(pending) - now)
                    await asyncio.sleep(min(wait, 0.1))
                    continue
                # 既没有存活出口、也没有冷却中的出口 = 全部被网关限频。
                # 原实现此时 `not pending and not dead_slots` 恒为假，会一直
                # 空转到 deadline 才打印这句，白占整段窗口。
                await notify("全部出口都被网关限频，本场已无法继续")
                break
            # 每个出口的发射额度（max_per_slot）一旦用尽，fire() 会直接返回，
            # 继续排波次只会每秒造出上千个空任务空转到 deadline。
            if not any(
                per_slot_sent.get(s.label, 0) < max_per_slot
                for s in slots
                if s.label not in dead_slots
            ):
                await notify("各出口发射额度已用尽，本场结束")
                break
            if wave <= per_slot:
                for slot in alive:
                    spawn(slot, wave)
            else:
                # 过了齐射阶段改为轮转发，避免任何一个 IP 被持续加压
                slot = alive[wave % len(alive)]
                spawn(slot, wave)
            wave += 1
            # 下一轮的等待交给循环顶部的 gate 判断，这里只做极短让步
            await asyncio.sleep(0.001)

        # 收口：等在途请求返回（do-goods 非幂等，不能直接丢）
        if success_deal is None:
            await asyncio.sleep(1.2)
    finally:
        # 客户端常驻复用，这里不关闭；但要给在途发射任务一个收口窗口，
        # 并把仍未完成的任务取消掉，避免任务泄漏到下一场。
        try:
            if launch_tasks:
                _settled, _pending = await asyncio.wait(
                    list(launch_tasks), timeout=0.5
                )
                for task in _pending:
                    task.cancel()
                if _pending:
                    await asyncio.gather(*_pending, return_exceptions=True)
        except asyncio.CancelledError:
            # 用户取消：不再等收口，立刻掐掉所有在途发射任务再向上抛
            for task in list(launch_tasks):
                task.cancel()
            raise

    if success_deal is not None:
        deal = success_deal.get("data") or {}
        await notify(
            "下单成功: "
            f"{(deal.get('deal_names') or ['?'])[0]} / "
            f"{deal.get('big_deal_no', '?')}"
        )
        return True, deal

    summary = ", ".join(
        f"{c}×{n}" for c, n in sorted(codes.items(), key=lambda kv: -kv[1])
    )
    detail = f"，返回 {summary}" if summary else ""
    extra = f"，{len(dead_slots)} 个出口被限频" if dead_slots else ""
    await notify(f"多出口齐射结束，共 {attempts} 次请求{detail}{extra}，未抢到")
    return False, None


class TencentClient:
    def __init__(
        self,
        storage_state: dict | None = None,
        region_id: int = 8,
        proxy: str | None = None,
        csrf_token: str | None = None,
    ) -> None:
        self._storage_state = storage_state
        self._region_id = region_id
        self._proxy = proxy
        self._csrf_token = csrf_token
        self._context = None
        self.page = None
        # 预热时记录 do-goods 往返延迟，仅用于日志；绝不改写固定 T0 提前量。
        self.warmup_rtt_ms: float | None = None
        # wait_for_session 已经把调用方带到 T0 - SECKILL_ADVANCE_MS。
        # rapid_purchase 收到该标记后立即进入 JS 发射循环，避免重复等待 800ms。
        self._session_fire_ready = False

    async def start(self, light: bool = False) -> None:
        """打开上下文与页面。

        light=True 时只落到腾讯云首页（用于登录态校验），不加载活动页；
        抢购时保持完整活动页加载，以便 CSRF Hook 抓到 x-csrf-token。
        """
        self._context = await browser_pool.new_context(
            self._storage_state,
            self._proxy,
        )
        try:
            await self._open_page(light)
        except Exception:
            await self.close()
            raise

    async def _open_page(self, light: bool) -> None:
        self.page = await self._context.new_page()
        self.page.set_default_timeout(30000)

        if light:
            logger.info("打开轻量页面用于登录态校验")
            try:
                await self.page.goto(
                    "https://cloud.tencent.com/",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
            except Exception:  # noqa: BLE001 - 首页失败不影响 fetch 校验
                logger.debug("轻量页面加载失败", exc_info=True)
            await self.set_csrf_token(self._csrf_token)
            return

        act = current_activity()
        logger.info("打开活动页: %s", act.activity_url)
        await self.page.goto(
            act.activity_url,
            wait_until="domcontentloaded",
            timeout=45000,
        )
        await asyncio.sleep(1)
        await self.wait_csrf(10)
        await self.set_csrf_token(self._csrf_token)

    async def close(self) -> None:
        """只关闭本任务上下文，浏览器进程由 BrowserPool 复用。"""
        await browser_pool.close_context(self._context)
        self._context = None
        self.page = None

    async def wait_csrf(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if await self.page.evaluate("() => !!window.__latestCsrf"):
                    return True
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(0.2)
        return False

    async def _has_login_cookie(self) -> bool:
        if self._context is None:
            return False
        try:
            cookies = await self._context.cookies()
        except Exception:  # noqa: BLE001
            return False
        # 只认 act-api 真正会用到的主域 Cookie；
        # .qcloud.com / .cloud.tencent.cn 的 skey 不能代表 cloud.tencent.com 已登录
        return any(
            cookie.get("name") == "skey"
            and cookie.get("domain", "").lstrip(".") == "cloud.tencent.com"
            for cookie in cookies
        )

    async def has_login_cookie(self) -> bool:
        return await self._has_login_cookie()

    async def probe_login_state(self) -> str:
        """在当前页面上下文调用 get-vip-info，返回 ok / not-logged / unknown。"""
        act = current_activity()
        try:
            result = await self.page.evaluate(
                """
                (url) => fetch(url, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'x-csrf-token': window.__latestCsrf || ''
                    },
                    credentials: 'include',
                    body: '{}'
                }).then(r => r.json()).catch(e => ({__err: String(e)}))
                """,
                act.vip_info_url,
            )
        except Exception:  # noqa: BLE001
            return "unknown"
        return login_state_of(result)

    async def check_login(self, strict: bool = False) -> bool:
        state = await self.probe_login_state()
        if state == "ok":
            return True
        if state == "not-logged":
            return False
        if strict:
            return False
        # 页面跨域/接口临时不可用时，退化为 Cookie 判断
        return await self._has_login_cookie()

    async def confirm_login(self) -> bool:
        """登录成功的强确认：回到活动页，要求连续两次 get-vip-info 返回 ok。

        原实现只看 skey Cookie 就导出登录态，扫码后若 Cookie 尚未最终化，
        会保存一份「刚登录就失效」的登录态。
        """
        if self.page is None:
            return False
        act = current_activity()
        try:
            if "cloud.tencent.com/act/" not in self.page.url:
                await self.page.goto(
                    act.activity_url,
                    wait_until="domcontentloaded",
                    timeout=45000,
                )
                await asyncio.sleep(1.0)
        except Exception:  # noqa: BLE001
            logger.debug("登录确认页加载失败", exc_info=True)
            return False

        for attempt in range(2):
            if await self.probe_login_state() != "ok":
                return False
            if attempt == 0:
                await asyncio.sleep(0.6)
        return True

    async def capture_csrf_token(self, timeout: float = 8.0) -> str | None:
        """等待并取走页面动态生成的 x-csrf-token（"0" 视为无效）。"""
        if self.page is None:
            return None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                token = await self.page.evaluate("() => window.__latestCsrf")
            except Exception:  # noqa: BLE001
                token = None
            if csrf_token_usable(token):
                return str(token).strip()
            await asyncio.sleep(0.25)
        return None

    async def set_csrf_token(self, token: str | None) -> None:
        """把已保存的 token 注入页面，页面尚未生成时兜底使用。"""
        if self.page is None or not csrf_token_usable(token):
            return
        try:
            await self.page.evaluate(
                """
                (token) => {
                    if (!window.__latestCsrf || window.__latestCsrf === '0') {
                        window.__latestCsrf = token;
                    }
                }
                """,
                str(token).strip(),
            )
        except Exception:  # noqa: BLE001
            logger.debug("注入 CSRF token 失败", exc_info=True)

    async def export_storage_state(self) -> dict:
        if self._context is None:
            return {}
        return await self._context.storage_state()

    async def login_page_selectors(self) -> list[dict]:
        """诊断用：返回常见二维码选择器在登录页的命中情况。"""
        result: list[dict] = []
        if self.page is None:
            return result
        for selector in QR_SELECTORS:
            item: dict = {
                "selector": selector,
                "count": 0,
                "visible": False,
                "width": None,
                "height": None,
            }
            try:
                locator = self.page.locator(selector).first
                item["count"] = await locator.count()
                if item["count"]:
                    item["visible"] = await locator.is_visible()
                    if item["visible"]:
                        box = await locator.bounding_box()
                        if box:
                            item["width"] = round(box["width"])
                            item["height"] = round(box["height"])
            except Exception:  # noqa: BLE001
                pass
            result.append(item)
        return result

    async def open_login_page(self, timeout_ms: int = 20000) -> None:
        """直接打开登录页。

        扫码流程完全不需要活动页（活动页带视频/广告/埋点，是整条链路里最重的一步），
        旧实现在抓二维码前先加载活动页 + wait_csrf，白等十几秒。
        """
        if self.page is None:
            raise RuntimeError("页面未初始化")
        started = time.monotonic()
        await self.page.goto(
            current_activity().login_url,
            wait_until="domcontentloaded",
            timeout=timeout_ms,
        )
        logger.info("登录页已打开 (%.0fms)", (time.monotonic() - started) * 1000)

    async def start_for_qr(self) -> None:
        """扫码专用启动：只开登录页，不加载活动页、不等 CSRF。"""
        self._context = await browser_pool.new_context(
            self._storage_state,
            self._proxy,
        )
        try:
            self.page = await self._context.new_page()
            # 登录页 DOM 简单，默认超时压短，失败立刻重试而不是干等 30s
            self.page.set_default_timeout(15000)
            await self.open_login_page()
        except Exception:
            await self.close()
            raise

    async def _find_qr_box(self, timeout: float) -> str | None:
        """在限定时间内轮询二维码元素，命中即截图返回。"""
        if self.page is None:
            return None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for selector in QR_SELECTORS:
                try:
                    locator = self.page.locator(selector).first
                    if not await locator.count():
                        continue
                    if not await locator.is_visible():
                        continue
                    box = await locator.bounding_box()
                    if not box or box["width"] < 80 or box["height"] < 80:
                        continue
                    # PNG 体积过滤 loading spinner 之类的占位图
                    png = await locator.screenshot(type="png")
                    if png and len(png) > 5000:
                        return png_bytes_to_data_url(png)
                except Exception:  # noqa: BLE001
                    continue
            await asyncio.sleep(0.2)
        return None

    async def _switch_to_qr_tab(self) -> bool:
        """登录页可能默认停在账号密码 tab，点一次扫码 tab 即可。"""
        if self.page is None:
            return False
        for text in ("微信扫码", "扫码登录", "二维码登录"):
            try:
                locator = self.page.get_by_text(text, exact=False).first
                if await locator.count() and await locator.is_visible():
                    await locator.click(timeout=2000)
                    await asyncio.sleep(0.3)
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    async def _qr_expired(self) -> bool:
        """页面上是否出现了「二维码已失效 / 点击刷新」之类提示。"""
        if self.page is None:
            return False
        for text in (
            "二维码已失效",
            "二维码已过期",
            "已过期",
            "点击刷新",
            "刷新二维码",
        ):
            try:
                locator = self.page.get_by_text(text, exact=False).first
                if await locator.count() and await locator.is_visible():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    async def _refresh_qr_in_place(self) -> bool:
        """让腾讯重新下发二维码：优先点页面自带刷新，退化为重载登录页。"""
        if self.page is None:
            return False
        for text in ("点击刷新", "刷新二维码", "刷新"):
            try:
                locator = self.page.get_by_text(text, exact=False).first
                if await locator.count() and await locator.is_visible():
                    await locator.click(timeout=2000)
                    await asyncio.sleep(0.4)
                    return True
            except Exception:  # noqa: BLE001
                continue
        try:
            await self.page.reload(wait_until="domcontentloaded", timeout=15000)
            await asyncio.sleep(0.3)
            return True
        except Exception:  # noqa: BLE001
            logger.debug("重载登录页失败", exc_info=True)
            return False

    async def capture_login_qr(
        self,
        attempts: int = 2,
        force_fresh: bool = False,
    ) -> str | None:
        """抓取登录二维码（快路径 + 失败重试）。

        与旧实现的差异：
        - 不再等 networkidle（登录页埋点常驻，几乎必然等满 15s）；
        - 先探测二维码是否已就绪，已就绪就不点 tab，省掉一次点击 + sleep；
        - 找不到元素时重新打开登录页重试，而不是直接把会话判死；
        - 不再回退整页截图（整页图前端当成二维码显示，用户根本扫不了）。
        """
        started = time.monotonic()
        attempts = max(1, attempts)
        # 刷新场景（页面已经在登录页）：先就地取图，不重新导航，
        # 否则每次刷新都要多花一次页面加载的时间。
        # 但页面上的码可能已经失效（腾讯码 2~3 分钟过期），
        # 此时必须先让页面重新取码，否则会把一张「已过期」的灰码当新码返回。
        if self.page is not None and "login" in (self.page.url or "").lower():
            expired = await self._qr_expired()
            if expired or force_fresh:
                logger.info(
                    "二维码需要重新下发（expired=%s, force=%s）",
                    expired,
                    force_fresh,
                )
                await self._refresh_qr_in_place()
            image = await self._find_qr_box(1.0)
            if image:
                logger.info(
                    "二维码就地刷新 (耗时 %.0fms)",
                    (time.monotonic() - started) * 1000,
                )
                return image
        for attempt in range(1, attempts + 1):
            try:
                await self.open_login_page()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "第 %s/%s 次打开登录页失败", attempt, attempts, exc_info=True
                )
                continue

            image = await self._find_qr_box(2.5)
            tab_clicked = False
            if image is None:
                tab_clicked = await self._switch_to_qr_tab()
                image = await self._find_qr_box(5.0 if tab_clicked else 6.0)
            if image:
                logger.info(
                    "登录二维码就绪 (attempt=%s, tab_clicked=%s, 耗时 %.0fms)",
                    attempt,
                    tab_clicked,
                    (time.monotonic() - started) * 1000,
                )
                return image
            logger.warning("第 %s/%s 次未抓到二维码元素，重试", attempt, attempts)

        logger.warning(
            "未能抓取登录二维码（总耗时 %.0fms）",
            (time.monotonic() - started) * 1000,
        )
        return None

    def _goods_param(self) -> dict:
        return {
            **current_activity().goods_param,
            "regionId": self._region_id,
        }

    async def _warmup(self) -> None:
        """提前 10s 预热真实 do-goods 连接（旧脚本成功经验：真实打通 HTTP/2 连接）。"""
        act = current_activity()
        try:
            rtt = await self.page.evaluate(
                """
                async (params) => {
                    try {
                        const t0 = performance.now();
                        const resp = await fetch(params.url, {
                            method: 'POST',
                            headers: {
                                'Content-Type': 'application/json',
                                'x-csrf-token': window.__latestCsrf || ''
                            },
                            credentials: 'include',
                            body: JSON.stringify({
                                activity_id: params.activity_id,
                                goods: [{
                                    act_id: params.act_id,
                                    type: params.type,
                                    goods_param: params.goods_param
                                }],
                                agent_channel: {
                                    fromChannel: '', fromSales: '', fromUrl: '',
                                    isAgentClient: false
                                },
                                preview: 0
                            })
                        });
                        await resp.text();
                        return performance.now() - t0;
                    } catch (e) {
                        return null;
                    }
                }
                """,
                {
                    "url": act.do_goods_url,
                    "activity_id": act.activity_id,
                    "act_id": act.act_id,
                    "type": act.type,
                    "goods_param": self._goods_param(),
                },
            )
            if isinstance(rtt, (int, float)) and rtt > 0:
                self.warmup_rtt_ms = float(rtt)
                logger.info(
                    "开抢前 10s 预热连接完成（往返 %.0fms，真实 do-goods HTTP/2 复用）",
                    self.warmup_rtt_ms,
                )
            else:
                logger.info("开抢前 10s 预热连接完成 (真实 do-goods HTTP/2 复用)")
        except Exception:  # noqa: BLE001
            logger.debug("预热请求失败", exc_info=True)

    def _first_launch_delay_ms(self) -> int:
        """算出「还差多少毫秒该打出第一发」，让首个请求在开售正秒后落地。

        往返延迟的一半约等于单程；再留一点余量，让请求真正到达服务端时
        库存刚好放出来，而不是早到被判「尚未开始」白烧额度。
        """
        one_way = (self.warmup_rtt_ms or 0.0) / 2
        if one_way <= 0:
            return 0
        return int(max(0.0, one_way - max(0, settings.seckill_landing_margin_ms)))

    async def wait_for_session(self, session_time: str, offset_ms: int = 0) -> None:
        """等待到固定提前量对应的绝对 T0 发射点。

        ``SECKILL_ADVANCE_MS`` 是请求发出时间相对场次 T0 的绝对提前量，
        不是醒来后再 sleep 的相对延迟。先把北京时间 T0 换算为 monotonic
        绝对时间，再等待到 ``T0 - advance``，避免调度抖动和旧连接预热把
        发射点整体推偏。
        """
        target = datetime.strptime(session_time, "%Y-%m-%d %H:%M")
        advance_ms = max(0, settings.seckill_advance_ms)
        warmed_up = False

        while True:
            now = now_local() + timedelta(milliseconds=offset_ms)
            remaining = (target - now).total_seconds()
            if remaining <= 10.0 and not warmed_up:
                # 提前 10 秒预热 TCP/TLS；预热只建立连接，不改变绝对发射点。
                await self._warmup()
                warmed_up = True
            if remaining <= advance_ms / 1000.0:
                break
            await asyncio.sleep(min(1.0, max(0.02, remaining - advance_ms / 1000.0)))

        # 用单调时钟持续校准到绝对发射点，不能再按相对 sleep 补偿。
        server_now = now_local() + timedelta(milliseconds=offset_ms)
        target_mono = time.monotonic() + (target - server_now).total_seconds()
        fire_mono = target_mono - advance_ms / 1000.0
        while True:
            remaining = fire_mono - time.monotonic()
            if remaining <= 0:
                self._session_fire_ready = True
                logger.info(
                    "浏览器绝对发射点已到：T0-%dms",
                    advance_ms,
                )
                return
            await asyncio.sleep(min(remaining, 0.02))

    async def rapid_purchase(
        self,
        on_progress: Callable[[str], Awaitable[None]] | None = None,
    ) -> tuple[bool, dict | None]:
        concurrency = max(1, settings.seckill_concurrency)
        duration = max(1, settings.seckill_duration)
        act = current_activity()
        body_json = json.dumps({
            "activity_id": act.activity_id,
            "goods": [{
                "act_id": act.act_id,
                "type": act.type,
                "goods_param": self._goods_param(),
            }],
            "agent_channel": {
                "fromChannel": "",
                "fromSales": "",
                "fromUrl": "",
                "isAgentClient": False,
            },
            "preview": 0,
        })

        async def notify(message: str) -> None:
            logger.info(message)
            if on_progress is not None:
                await on_progress(message)

        # 浏览器通道按用户指定值严格锁定首发提前量；不再用 warmup RTT
        # 改写 800ms。连接预热只负责建链，T0 对齐由 wait_for_session 完成。
        first_delay_ms = (
            0 if self._session_fire_ready else max(0, settings.seckill_advance_ms)
        )
        backoff_ms = max(0, settings.seckill_throttle_backoff_ms)
        backoff_max_ms = max(backoff_ms, settings.seckill_throttle_max_backoff_ms)

        await notify(
            f"开始抢购：并发 {concurrency}（流式流水线），持续 {duration}s，"
            f"首发延迟 {first_delay_ms}ms（往返 {self.warmup_rtt_ms or 0:.0f}ms）"
        )

        result = await self.page.evaluate(
            """
            async (params) => {
                const controller = new AbortController();
                let success = null;
                let inflight = 0;
                let attempts = 0;
                let cooldownUntil = 0;
                let backoff = 0;
                let throttleHits = 0;
                const start = performance.now();
                const codes = {};
                let blocked = null;

                const sleep = (ms) => new Promise(r => setTimeout(r, ms));

                return new Promise((resolve) => {
                    let resolved = false;
                    function safeResolve(res) {
                        if (resolved) return;
                        resolved = true;
                        resolve(res);
                    }

                    function snapshot() {
                        return {
                            success: null,
                            attempts: attempts,
                            codes: codes,
                            blocked: blocked,
                            throttle_hits: throttleHits,
                            duration_ms: performance.now() - start
                        };
                    }

                    function launchOne() {
                        if (success || blocked || resolved) return;
                        const now = performance.now();
                        if (now - start >= params.duration_ms) return;
                        if (inflight >= params.concurrency) return;

                        inflight++;
                        attempts++;

                        fetch(params.url, {
                            method: 'POST',
                            headers: {
                                'Content-Type': 'application/json',
                                'x-csrf-token': window.__latestCsrf || ''
                            },
                            credentials: 'include',
                            body: params.body,
                            signal: controller.signal
                        })
                            .then(r => r.json().catch(() => ({})))
                            .then(d => {
                                if (d && d.code === 0 && !success) {
                                    success = d;
                                    controller.abort();
                                    safeResolve({
                                        success: d,
                                        attempts: attempts,
                                        codes: codes,
                                        blocked: null,
                                        throttle_hits: throttleHits,
                                        duration_ms: performance.now() - start
                                    });
                                    return;
                                }
                                if (d && d.code !== undefined) {
                                    const c = String(d.code);
                                    codes[c] = (codes[c] || 0) + 1;
                                    const bCodes = params.blocking_codes;
                                    if (bCodes && bCodes.includes(Number(d.code))) {
                                        if (!blocked) {
                                            blocked = {code: d.code, msg: d.msg || ''};
                                        }
                                        return;
                                    }
                                    const tCodes = params.throttled_codes;
                                    if (tCodes && tCodes.includes(Number(d.code))) {
                                        // 命中限频：真正停下来，而不是继续空转烧额度
                                        throttleHits++;
                                        const cap = params.throttle_max_ms;
                                        backoff = backoff
                                            ? Math.min(backoff * 2, cap)
                                            : params.throttle_ms;
                                        cooldownUntil = Math.max(
                                            cooldownUntil,
                                            performance.now() + backoff
                                        );
                                    }
                                }
                            })
                            .catch(e => {
                                if (e.name !== 'AbortError') {
                                    codes['-2'] = (codes['-2'] || 0) + 1;
                                }
                            })
                            .finally(() => {
                                inflight--;
                                if (success || resolved) return;
                                if (performance.now() - start < params.duration_ms) {
                                    launchOne();
                                } else if (inflight === 0) {
                                    safeResolve({
                                        success: null,
                                        attempts: attempts,
                                        codes: codes,
                                        blocked: blocked,
                                        throttle_hits: throttleHits,
                                        duration_ms: performance.now() - start
                                    });
                                }
                            });
                    }

                    (async () => {
                        if (params.first_delay_ms > 0) {
                            await sleep(params.first_delay_ms);
                        }
                        for (let i = 0; i < params.concurrency; i++) {
                            launchOne();
                        }

                        while (
                            performance.now() - start < params.duration_ms &&
                            !success && !resolved && !blocked
                        ) {
                            const now = performance.now();
                            if (now < cooldownUntil) {
                                await sleep(Math.min(60, cooldownUntil - now));
                                continue;
                            }
                            while (
                                inflight < params.concurrency &&
                                performance.now() - start < params.duration_ms
                            ) {
                                launchOne();
                            }
                            await sleep(2);
                        }

                        // 收口：等最后一个在途请求返回
                        const drainUntil = performance.now() + 1500;
                        while (inflight > 0 && performance.now() < drainUntil) {
                            await sleep(20);
                        }
                        if (!resolved) {
                            if (success) {
                                safeResolve({
                                    success: success,
                                    attempts: attempts,
                                    codes: codes,
                                    blocked: null,
                                    throttle_hits: throttleHits,
                                    duration_ms: performance.now() - start
                                });
                            } else {
                                controller.abort();
                                safeResolve(snapshot());
                            }
                        }
                    })();
                });
            }
            """,
            {
                "url": act.do_goods_url,
                "body": body_json,
                "concurrency": concurrency,
                "duration_ms": duration * 1000,
                "first_delay_ms": first_delay_ms,
                "throttle_ms": backoff_ms,
                "throttle_max_ms": backoff_max_ms,
                "blocking_codes": list(BLOCKING_CODES),
                "throttled_codes": sorted(THROTTLED_CODES),
            },
        )

        res = result if isinstance(result, dict) else {}
        success_data = res.get("success")
        attempts = res.get("attempts", 0)
        codes = res.get("codes", {})
        blocked_info = res.get("blocked")

        if success_data and isinstance(success_data, dict):
            deal = success_data.get("data") or {}
            await notify(
                "下单成功: "
                f"{(deal.get('deal_names') or ['?'])[0]} / "
                f"{deal.get('big_deal_no', '?')}"
            )
            return True, deal

        if blocked_info and isinstance(blocked_info, dict):
            b_code = blocked_info.get("code")
            b_msg = str(blocked_info.get("msg") or f"code {b_code}")
            await notify(f"服务端拒绝（{b_code}）：{b_msg[:120]}")
            logger.warning(
                "purchase 被业务规则拒绝 code=%s msg=%s", b_code, b_msg[:200]
            )
            return False, {"__blocked": b_msg}

        summary = ", ".join(
            f"{c}×{cnt}" for c, cnt in sorted(codes.items(), key=lambda x: -x[1])
        )
        detail_msg = f"，返回码 {summary}" if summary else ""
        throttle_hits = res.get("throttle_hits", 0)
        if throttle_hits:
            detail_msg += f"，限频退避 {throttle_hits} 次"
        await notify(f"抢购结束，共 {attempts} 次请求{detail_msg}，未抢到")
        return False, None


def _is_blocking_code(code: str) -> bool:
    """业务侧明确拒绝的返回码：重试不会变成功。"""
    try:
        return int(code) in BLOCKING_CODES
    except (TypeError, ValueError):
        return False


def parse_storage_state(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        state = json.loads(raw)
        return state if isinstance(state, dict) else None
    except json.JSONDecodeError:
        return None


def find_nearest_session(
    offset_ms: int = 0,
    grace_minutes: int | None = None,
) -> str:
    """选择最近的场次：优先当前场次（含宽限期），否则下一场。"""
    if grace_minutes is None:
        grace_minutes = settings.session_grace_minutes
    now = now_local() + timedelta(milliseconds=offset_ms)
    grace = timedelta(minutes=grace_minutes)
    for time_text in SECKILL_TIMES:
        candidate = datetime.strptime(
            f"{now.date()} {time_text}", "%Y-%m-%d %H:%M"
        )
        if candidate >= now - grace:
            return candidate.strftime("%Y-%m-%d %H:%M")
    tomorrow = now.date() + timedelta(days=1)
    return f"{tomorrow} {SECKILL_TIMES[0]}"
