"""离线自测：审计 D 组（tencent.py / time_sync.py / notify.py）。

原则：
* 全程不联网——所有 HTTP 走 ``httpx.MockTransport``，NTP 走纯函数；
* 每个用例都同时打印「修复前」行为（就地复刻旧实现）与「修复后」行为，
  便于在 findings-D.md 里引用真实输出；
* 不修改仓库里的任何业务文件，只读导入。

用法：
    cd /e/project/serverhub-audit
    ./.venv/Scripts/python.exe audit/repro_d_selftest.py
"""

from __future__ import annotations

import asyncio
import email.utils
import json
import logging
import struct
import sys
import time
from datetime import timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Windows 控制台默认 GBK，中文断言输出会乱码，这里强制 UTF-8
try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

from app.core.config import settings  # noqa: E402

import app.services.notify as notify  # noqa: E402
import app.services.tencent as tencent  # noqa: E402
import app.services.time_sync as time_sync  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def install_network_guard() -> None:
    """硬性断网：任何走到真实 socket 的 httpx 请求立即失败。

    只影响本次自测进程；MockTransport 不经过 AsyncHTTPTransport，
    因此 mock 用例不受影响。这条护栏保证「自测永远不打腾讯接口」。
    """

    async def _boom(self, request):  # noqa: ANN001, ANN202
        raise AssertionError(f"自测禁止真实网络访问: {request.method} {request.url}")

    httpx.AsyncHTTPTransport.handle_async_request = _boom  # type: ignore[method-assign]


def check(name: str, passed: bool, detail: str = "") -> None:
    RESULTS.append((name, passed, detail))
    print(f"[{'PASS' if passed else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def reset_clients() -> None:
    tencent._SHARED_CLIENTS.clear()
    tencent._FANOUT_CLIENTS.clear()
    notify._clients.clear()


# ─────────────────────────────────────────────────────────────────────
# 修复前的旧实现复刻（只用于对照输出，不参与业务）
# ─────────────────────────────────────────────────────────────────────
def old_ntp_offset(packet: bytes, t0: float, t3: float) -> int:
    unpacked = struct.unpack("!12I", packet)
    server_sec = unpacked[10] - 2208988800
    server_frac = unpacked[11] / (2**32)
    t2 = server_sec + server_frac
    return int((t2 - (t0 + t3) / 2) * 1000)


def old_date_offset(header: str, now_ms: int) -> int:
    parsed = email.utils.parsedate_to_datetime(header)
    return int(parsed.timestamp() * 1000) - now_ms


def old_http_backoff(rate_limited: int, max_backoff: float) -> float:
    return min(max_backoff, 0.3 * (2 ** (rate_limited - 1)))


def ntp_packet(server_unix: float, *, mode: int = 4, stratum: int = 2) -> bytes:
    byte0 = (0 << 6) | (4 << 3) | mode  # LI=0 VN=4 mode
    header = bytes([byte0, stratum, 0, 0xEC]) + b"\x00" * 36
    sec = int(server_unix)
    frac = int((server_unix - sec) * (2**32))
    return header + struct.pack("!II", sec + 2208988800, frac)


# ─────────────────────────────────────────────────────────────────────
# 1. 时间偏移：NTP 报文校验
# ─────────────────────────────────────────────────────────────────────
def test_ntp_packet_validation() -> None:
    print("\n== 1. time_sync：NTP 报文校验 ==")
    base = 1_764_240_000.0  # 固定基准，纯计算，不读真实时钟

    good = ntp_packet(base + 0.120)
    new_val = time_sync._ntp_offset_from_packet(good, base, base)
    old_val = old_ntp_offset(good, base, base)
    check("1.1 正常报文：新旧都得到≈+120ms", abs(new_val - 120) <= 1 and abs(old_val - 120) <= 1,
          f"new={new_val}ms old={old_val}ms")

    # 全 0 报文（stratified / 未同步）。RFC 4330 要求丢弃。
    zero = b"\x00" * 48
    old_zero = old_ntp_offset(zero, base, base + 0.01)
    new_zero = time_sync._ntp_offset_from_packet(zero, base, base + 0.01)
    check("1.2 全 0（未同步）报文：旧实现算出天文数字，新实现丢弃",
          new_zero is None and abs(old_zero) > 10**12,
          f"old={old_zero}ms new={new_zero}")

    client_mode = ntp_packet(base, mode=3)
    check("1.3 client 模式回显（mode=3）被丢弃",
          time_sync._ntp_offset_from_packet(client_mode, base, base + 0.01) is None,
          f"old={old_ntp_offset(client_mode, base, base + 0.01)}ms new=None")

    bad_stratum = ntp_packet(base, stratum=16)
    check("1.4 stratum=16（非法）被丢弃",
          time_sync._ntp_offset_from_packet(bad_stratum, base, base + 0.01) is None)

    short = b"\x00" * 20
    try:
        old_ntp_offset(short, base, base + 0.01)
        old_short = "no-error"
    except struct.error as exc:
        old_short = f"struct.error({exc})"
    check("1.5 短包：旧实现抛 struct.error，新实现返回 None",
          time_sync._ntp_offset_from_packet(short, base, base + 0.01) is None,
          f"old={old_short} new=None")

    slow = ntp_packet(base + 0.1)
    check("1.6 往返 >2s 的样本被丢弃（排队/重传不可信）",
          time_sync._ntp_offset_from_packet(slow, base, base + 3.0) is None,
          f"old={old_ntp_offset(slow, base, base + 3.0)}ms new=None")

    huge = ntp_packet(base + 86400 * 30)
    packed_huge = time_sync._ntp_offset_from_packet(huge, base, base)
    check("1.7 越界偏移（30 天）超出 sanity 上限，调用侧会丢弃",
          abs(packed_huge) > time_sync._OFFSET_SANITY_LIMIT_MS,
          f"raw={packed_huge}ms > limit={time_sync._OFFSET_SANITY_LIMIT_MS}ms")


# ─────────────────────────────────────────────────────────────────────
# 2. 时间偏移：HTTP Date 头
# ─────────────────────────────────────────────────────────────────────
def test_date_offset() -> None:
    print("\n== 2. time_sync：HTTP Date 头 ==")
    header = "Thu, 27 Nov 2025 14:00:00 GMT"
    real = email.utils.parsedate_to_datetime(header)
    now_ms = int(real.timestamp() * 1000) + 600  # 我们比服务器晚 600ms 采样
    new_val = time_sync._date_offset_ms(header, now_ms)
    old_val = old_date_offset(header, now_ms)
    check("2.1 秒截断偏差补偿 500ms（旧 +600 / 新 -1100 不一致是预期）",
          new_val == old_val - time_sync._DATE_TRUNCATION_BIAS_MS,
          f"old={old_val}ms new={new_val}ms bias={time_sync._DATE_TRUNCATION_BIAS_MS}ms")

    # 无时区 Date：旧实现按本机时区解释（Windows 本机 +08 = 差 8 小时）
    naive_header = "Thu, 27 Nov 2025 14:00:00"
    naive_new = time_sync._date_offset_ms(naive_header, now_ms)
    try:
        naive_old = old_date_offset(naive_header, now_ms)
    except Exception as exc:  # noqa: BLE001
        naive_old = f"{type(exc).__name__}"
    tz_shift_ms = abs(int(time.timezone) * 1000) or 0
    check("2.2 无时区 Date 按 UTC 解释（不受本机时区影响）",
          abs(naive_new) <= 2000,
          f"old={naive_old}ms new={naive_new}ms（本机时区偏移 {tz_shift_ms}ms）")
    if tz_shift_ms:
        check("2.3 本机非 UTC 时，旧实现偏差≈一个时区",
              isinstance(naive_old, int) and abs(naive_old) >= tz_shift_ms * 0.9,
              f"old={naive_old}ms")

    check("2.4 缺 Date 头 / 乱码返回 None",
          time_sync._date_offset_ms(None) is None
          and time_sync._date_offset_ms("not-a-date") is None)


# ─────────────────────────────────────────────────────────────────────
# 3. 退避 & code 归一化（纯函数）
# ─────────────────────────────────────────────────────────────────────
def test_backoff_and_codes() -> None:
    print("\n== 3. tencent：退避溢出 & 上游 code 归一化 ==")
    try:
        old_val = old_http_backoff(1500, 2.0)
        old_desc = f"old={old_val}"
        old_crashed = False
    except OverflowError as exc:
        old_desc = f"old=OverflowError({exc})"
        old_crashed = True
    new_val = tencent._backoff_seconds(1500, 0.3, 2.0)
    check("3.1 限频 1500 次后退避不再抛 OverflowError",
          old_crashed and 2.0 <= new_val <= 2.0 * 1.16,
          f"{old_desc} new={new_val:.3f}s")

    check("3.2 退避为 0（配置不退避）时保持 0，不引入睡眠",
          tencent._backoff_seconds(3, 0.3, 0.0) == 0.0)

    cases = {
        "1100205": 1100205,
        0: 0,
        "0": 0,
        1101001.0: 1101001,
        True: None,
        "abc": None,
        None: None,
    }
    bad = {k: (tencent._code_int(k), v) for k, v in cases.items() if tencent._code_int(k) != v}
    check("3.3 _code_int 归一化 str/int/float，拒绝 bool/非数字", not bad, f"异常项={bad}")

    check("3.4 旧实现直接 int 比较：字符串码永远不命中",
          ("1100205" == 1100205) is False and tencent._code_int("1100205") == 1100205,
          "旧: '1100205' != 1100205 → 限频/迟到/售罄分支静默失效")


# ─────────────────────────────────────────────────────────────────────
# 4. notify：脱敏 / 重试 / 不泄露 webhook
# ─────────────────────────────────────────────────────────────────────
async def test_notify() -> None:
    print("\n== 4. notify：脱敏、重试、webhook 保密 ==")
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "url": str(request.url),
                "body": request.content.decode("utf-8", "replace"),
            }
        )
        if len(captured) <= 2:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, text="ok")

    reset_clients()
    notify._TEST_TRANSPORT = httpx.MockTransport(handler)
    old_delays = notify._RETRY_DELAYS
    notify._RETRY_DELAYS = (0.0, 0.0, 0.0)
    old_url, old_events = settings.notify_webhook_url, settings.notify_events
    settings.notify_webhook_url = "http://webhook.invalid/hook?sendkey=SECRET-SENDKEY"
    settings.notify_events = "purchase_success,purchase_fail"
    logs: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record):  # noqa: ANN001
            logs.append(record.getMessage())

    logging.getLogger("app.services.notify").addHandler(Collect())
    try:
        await notify.notify(
            "purchase_success",
            "抢单成功 KM-2025-AAAA-BBBB",
            "订单号 123",
            {
                "order_no": "202611270001",
                "cookie": "skey=@AbCdEf123456; uin=o0123456789",
                "csrf_token": "0123456789abcdef0123456789abcdef",
                "note": "原始头: skey=@AbCdEf123456; uin=o0123456789",
            },
        )
    finally:
        settings.notify_webhook_url = old_url
        settings.notify_events = old_events
        notify._RETRY_DELAYS = old_delays
        notify._TEST_TRANSPORT = None

    body = captured[-1]["body"] if captured else ""
    check("4.1 5xx 触发有限重试（2×500 后成功）", len(captured) == 3, f"requests={len(captured)}")
    check("4.2 cookie 字段被整体打码", "AbCdEf123456" not in body, body[:160])
    check("4.3 内联 cookie 片段被打码", "o0123456789" not in body)
    check("4.4 业务字段未被误伤", "202611270001" in body)
    check("4.5 日志不出现 webhook URL / SendKey",
          all("SECRET-SENDKEY" not in line for line in logs), f"logs={logs[:2]}")

    # 4xx 不重试
    captured.clear()

    def handler_404(request: httpx.Request) -> httpx.Response:
        captured.append({"url": str(request.url), "body": ""})
        return httpx.Response(404, text="nope")

    reset_clients()
    notify._TEST_TRANSPORT = httpx.MockTransport(handler_404)
    settings.notify_webhook_url = "http://webhook.invalid/hook"
    try:
        await notify.notify("purchase_fail", "t", "m", None)
    finally:
        settings.notify_webhook_url = old_url
        notify._TEST_TRANSPORT = None
    check("4.6 4xx 不重试（避免对 4xx 反复打扰）", len(captured) == 1, f"requests={len(captured)}")

    # 传输异常重试后可恢复
    attempts = {"n": 0}

    def handler_flaky(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ConnectTimeout("timeout")
        return httpx.Response(200)

    reset_clients()
    notify._TEST_TRANSPORT = httpx.MockTransport(handler_flaky)
    notify._RETRY_DELAYS = (0.0, 0.0, 0.0)
    settings.notify_webhook_url = "http://webhook.invalid/hook"
    try:
        await notify.notify("purchase_fail", "t", "m", None)
    finally:
        settings.notify_webhook_url = old_url
        notify._RETRY_DELAYS = old_delays
        notify._TEST_TRANSPORT = None
    check("4.7 传输层超时重试后成功", attempts["n"] == 2, f"attempts={attempts['n']}")


# ─────────────────────────────────────────────────────────────────────
# 5. tencent：畸形响应 / 超时 / 系统繁忙（端到端，全 mock）
# ─────────────────────────────────────────────────────────────────────
STATE = {
    "cookies": [
        {
            "name": "skey",
            "value": "@AbCdEf123456",
            "domain": ".cloud.tencent.com",
            "path": "/",
            "expires": -1,
        }
    ],
    "origins": [],
}


def tune_purchase_settings() -> None:
    settings.seckill_http_concurrency = 1
    settings.seckill_duration = 2
    settings.seckill_http_interval_ms = 0
    settings.seckill_http_start_concurrency = 1
    settings.seckill_http_burst_concurrency = 1
    settings.seckill_http_ramp_step = 1
    settings.seckill_http_max_backoff_ms = 50
    settings.seckill_http_max_inflight_per_slot = 0


async def test_purchase_http_malformed() -> None:
    print("\n== 5. tencent.rapid_purchase_http：畸形 JSON / 超时 / 繁忙 ==")
    tune_purchase_settings()
    script = [
        httpx.Response(200, content=b"[1,2,3]"),                    # JSON 但不是 dict
        httpx.Response(200, content=b"<html>oops</html>"),          # 不是 JSON
        httpx.Response(200, json={"code": "1100205", "msg": "系统繁忙"}),
        httpx.Response(200, json={"code": "1101001", "msg": "秒杀尚未开始"}),
        httpx.Response(200, json={"code": 0, "data": {"deal_names": ["4核4G"], "big_deal_no": "D-9001"}}),
    ]
    cursor = {"i": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        idx = min(cursor["i"], len(script) - 1)
        cursor["i"] += 1
        return script[idx]

    reset_clients()
    tencent._TEST_TRANSPORT = httpx.MockTransport(handler)
    try:
        started = time.monotonic()
        success, deal = await tencent.rapid_purchase_http(
            STATE, "0123456789abcdef", {"regionId": 8}, proxy=None
        )
        elapsed = time.monotonic() - started
    finally:
        tencent._TEST_TRANSPORT = None

    check("5.1 畸形/非 dict/非 JSON/繁忙 全部不崩，最终拿到成功单",
          success is True and isinstance(deal, dict) and deal.get("big_deal_no") == "D-9001",
          f"success={success} deal={deal} elapsed={elapsed:.2f}s")
    check("5.2 有界结束（无无限重试）", elapsed < 6.0, f"elapsed={elapsed:.2f}s")


async def test_purchase_http_timeout() -> None:
    print("\n== 6. tencent.rapid_purchase_http：传输层全失败 ==")
    tune_purchase_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timeout", request=request)

    reset_clients()
    tencent._TEST_TRANSPORT = httpx.MockTransport(handler)
    try:
        success, deal = await tencent.rapid_purchase_http(
            STATE, "0123456789abcdef", {"regionId": 8}, proxy=None
        )
    finally:
        tencent._TEST_TRANSPORT = None
    check("6.1 连续传输失败 → (False, {'__transport_failed': N}) 契约不变",
          success is False and isinstance(deal, dict) and "__transport_failed" in deal,
          f"deal={deal}")


async def test_fanout_throttle_and_crash_guard() -> None:
    print("\n== 7. tencent.rapid_purchase_fanout：字符串码限频 + 退出条件 ==")
    settings.seckill_fanout_congestion_backoff_ms = 120
    settings.seckill_fanout_congestion_max_backoff_ms = 200
    settings.seckill_fanout_fail_streak_limit = 3
    settings.seckill_fanout_advance_min_ms = 0
    settings.seckill_fanout_advance_max_ms = 10
    settings.seckill_fanout_late_step_ms = 5
    settings.seckill_fanout_late_max_ms = 20

    stamps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        stamps.append(time.monotonic())
        return httpx.Response(200, json={"code": "1100205", "msg": "系统繁忙"})

    slot = tencent.FanoutSlot(label="slot-1", proxy="http://127.0.0.1:1")
    reset_clients()
    # fan-out 的客户端带 proxy，httpx 会用 proxy 挂载覆盖 transport=，
    # 所以这里直接预填缓存，让 fanout_client 返回一个纯 mock 客户端。
    loop = asyncio.get_running_loop()
    fake = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tencent._FANOUT_CLIENTS.setdefault(loop, {})[slot.proxy] = fake
    try:
        started = time.monotonic()
        success, deal = await asyncio.wait_for(
            tencent.rapid_purchase_fanout(
                STATE,
                "0123456789abcdef",
                {"regionId": 8},
                [slot],
                per_slot=2,
                wave_gap_ms=10,
                duration_s=2,
                max_per_slot=3,
                slow_gap_ms=50,
            ),
            timeout=10,
        )
        elapsed = time.monotonic() - started
    finally:
        await fake.aclose()
        tencent._TEST_TRANSPORT = None

    gaps = [round(b - a, 3) for a, b in zip(stamps, stamps[1:])]
    check("7.1 字符串 code '1100205' 被识别为系统繁忙（旧实现不休息）",
          len(stamps) >= 2 and min(gaps) >= 0.10,
          f"requests={len(stamps)} gaps={gaps[:6]}")
    # duration_s=2 时旧实现会空转到 2s 再收口 1.2s ≈ 3.2s；
    # 额度用尽后立刻收尾 ≈ 最后一次请求 + 1.2s 收口
    check("7.2 齐射在额度用尽后提前收尾（不再空转到 deadline）",
          len(stamps) == 3 and elapsed < 2.6,
          f"elapsed={elapsed:.2f}s requests={len(stamps)}（空转到 deadline 需≈3.2s）")
    check("7.3 契约不变：未抢到返回 (False, None)",
          success is False and deal is None, f"({success}, {deal})")


async def test_do_goods_and_goods_probe() -> None:
    print("\n== 8. tencent：CSRF 拒绝契约 / 畸形 body 探测 ==")

    def handler_csrf(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="CSRF-ERROR")

    reset_clients()
    tencent._TEST_TRANSPORT = httpx.MockTransport(handler_csrf)
    raised = None
    try:
        await tencent.do_goods_http_once(STATE, "0123456789abcdef", {"regionId": 8})
    except tencent.CsrfRejected as exc:
        raised = str(exc)
    finally:
        tencent._TEST_TRANSPORT = None
    check("8.1 do_goods_http_once 仍抛 CsrfRejected（调用方依赖此契约）",
          raised is not None, f"CsrfRejected({raised})")

    def handler_html(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>502 bad gateway</html>")

    reset_clients()
    tencent._TEST_TRANSPORT = httpx.MockTransport(handler_html)
    probe = None
    try:
        probe = await tencent.check_goods_available(STATE, "0123456789abcdef")
    finally:
        tencent._TEST_TRANSPORT = None
    check("8.2 check_goods_available 遇非 JSON body 返回 None 而非崩溃",
          probe is None, f"probe={probe}")

    check("8.3 客户端复用：同 loop 同参数返回同一实例",
          tencent._client_for(None, 6.0) is tencent._client_for(None, 6.0))


async def test_login_check_and_offset_cache() -> None:
    print("\n== 9. check_login_http 契约 & 时间偏移缓存 ==")

    def handler_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "data": {"uin": 1}})

    reset_clients()
    tencent._TEST_TRANSPORT = httpx.MockTransport(handler_ok)
    try:
        valid = await tencent.check_login_http(STATE, "0123456789abcdef")
    finally:
        tencent._TEST_TRANSPORT = None
    check("9.1 已登录返回 True（复用客户端后语义不变）", valid is True, f"valid={valid}")

    def handler_403(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="forbidden")

    reset_clients()
    tencent._TEST_TRANSPORT = httpx.MockTransport(handler_403)
    try:
        unknown = await tencent.check_login_http(STATE, "0123456789abcdef")
    finally:
        tencent._TEST_TRANSPORT = None
    check("9.2 4xx 视为无法确认返回 None（不会被误判为登录失效）",
          unknown is None, f"result={unknown}")

    # 偏移缓存：用假 sync 验证「刷新失败沿用上次成功值」
    old_interval = settings.time_sync_interval_seconds
    old_cached, old_at = time_sync._cached_offset_ms, time_sync._cached_at
    old_sync = time_sync._sync_offset_ms
    seq = [120, None, 60]
    calls = {"n": 0}

    async def fake_sync(samples: int = 7, timeout: float = 3.0):  # noqa: ANN202
        calls["n"] += 1
        return seq[min(calls["n"] - 1, len(seq) - 1)]

    settings.time_sync_interval_seconds = 1
    time_sync._cached_offset_ms, time_sync._cached_at = None, 0.0
    time_sync._sync_offset_ms = fake_sync
    try:
        first = await time_sync.current_offset_ms()
        second = await time_sync.current_offset_ms()  # 命中缓存
        after_second = calls["n"]
        time_sync._cached_at -= 2.0  # 强制过期
        third = await time_sync.current_offset_ms()  # 校准失败
        time_sync._cached_at -= 2.0
        fourth = await time_sync.current_offset_ms()  # 恢复正常
    finally:
        time_sync._sync_offset_ms = old_sync
        time_sync._cached_offset_ms, time_sync._cached_at = old_cached, old_at
        settings.time_sync_interval_seconds = old_interval

    check("9.3 缓存命中不重复对时",
          first == 120 and second == 120 and after_second == 1,
          f"first={first} second={second} sync_calls_after_2nd={after_second} total={calls['n']}")
    check("9.4 刷新失败沿用上次成功值（不再静默清 0）", third == 120, f"third={third}")
    check("9.5 恢复后采用新值", fourth == 60, f"fourth={fourth}")


async def main() -> int:
    install_network_guard()
    test_ntp_packet_validation()
    test_date_offset()
    test_backoff_and_codes()
    await test_notify()
    await test_purchase_http_malformed()
    await test_purchase_http_timeout()
    await test_fanout_throttle_and_crash_guard()
    await test_do_goods_and_goods_probe()
    await test_login_check_and_offset_cache()

    failed = [r for r in RESULTS if not r[1]]
    print("\n" + "=" * 68)
    print(f"总计 {len(RESULTS)} 项，通过 {len(RESULTS) - len(failed)} 项，失败 {len(failed)} 项")
    for name, _passed, detail in failed:
        print(f"  FAIL: {name} — {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
