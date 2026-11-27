"""抢购任务管理：异步后台执行，结果回写数据库字段。"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select, update

from app.core.config import settings
from app.core.timeutil import now_local
from app.db.session import SessionLocal
from app.models.card_key import CardKey, utcnow
from app.models.purchase_job import PurchaseJob as PurchaseJobRecord
from app.services import runtime_config
from app.services.activity import current as current_activity
from app.services.audit import log_event
from app.services.notify import notify_later
from app.services.proxy.manager import manager as proxy_manager
from app.services.proxy.pool import pool as proxy_pool
from app.services.tencent import (
    REGIONS,
    FanoutSlot,
    TencentClient,
    check_goods_available,
    check_login_http,
    find_nearest_session,
    measure_slot_rtt_ms,
    measure_slots_rtt,
    parse_storage_state,
    qualification_of,
    rapid_purchase_fanout,
    rapid_purchase_http,
    resolve_slot_advance_ms,
    warmup_fanout_slots,
)
from app.services.time_sync import current_offset_ms

logger = logging.getLogger(__name__)


@dataclass
class PurchaseJob:
    key: str
    status: str = "queued"  # queued / running / success / failed
    message: str = "排队中"
    logs: list[str] = field(default_factory=list)
    order_status: str | None = None
    order_no: str | None = None
    big_deal_no: str | None = None
    started_at: float = field(default_factory=time.monotonic)

    async def log(self, message: str) -> None:
        line = f"[{now_local().strftime('%H:%M:%S')}] {message}"
        logger.info("purchase[%s] %s", self.key, message)
        self.logs.append(line)
        if len(self.logs) > 100:
            del self.logs[: len(self.logs) - 100]
        self.message = message


_jobs: dict[str, PurchaseJob] = {}

# 完成后保留的任务数，避免进程长期运行导致 _jobs 无界增长
MAX_FINISHED_JOBS = 50

# 浏览器并发闸：HTTP 模式按 10 个账号领任务，但每个任务都可能回退浏览器，
# 每个 Chromium context 约 860MB，不设闸门会 10 个同时拉起把容器 OOM 掉。
# 值里带上 loop 引用：只用 id(loop) 当 key 时，旧 loop 被 GC 后 id 会被复用，
# 于是取回一个绑定在已死 loop 上的 Semaphore（首次 await 就 RuntimeError）。
_browser_gates: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Semaphore]] = {}


def _browser_gate() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    cached = _browser_gates.get(id(loop))
    if cached is not None and cached[0] is loop:
        return cached[1]
    gate = asyncio.Semaphore(max(1, settings.purchase_browser_max_concurrency))
    _browser_gates[id(loop)] = (loop, gate)
    return gate


def _prune_jobs() -> None:
    if len(_jobs) <= MAX_FINISHED_JOBS:
        return
    for key, job in list(_jobs.items()):
        if len(_jobs) <= MAX_FINISHED_JOBS:
            break
        if job.status in {"success", "failed"}:
            _jobs.pop(key, None)


def get_job(key: str) -> PurchaseJob | None:
    return _jobs.get(key)


def has_running_jobs() -> bool:
    return any(job.status in {"queued", "running"} for job in _jobs.values())


# ---------------------- 执行中心跳（跨进程 liveness） ----------------------
#
# 领取任务时 queue.claim() 会写第一次 heartbeat_at。之后如果执行进程活着，
# 这里每 purchase_heartbeat_interval_seconds 秒续一次；进程崩了心跳就停，
# 别的进程 recover_stale() 在 interval × factor 秒后就能回收任务，不必像
# 以前那样只能等 started_at + 最坏耗时（默认 900s 起）才发现任务已死。


def heartbeat_interval_seconds() -> float:
    """心跳写入周期（秒）；与 queue.heartbeat_stale_seconds() 同一份配置。"""
    return max(1.0, float(settings.purchase_heartbeat_interval_seconds))


async def _write_heartbeat(job_id: int, lease_token: str | None) -> bool:
    """写一次心跳；返回 False 表示这一行已经不再归本执行者所有。

    条件里必须带 `status='running'` 与 `lease_token`：任务被 recover_stale
    回收、或被别的 worker 重新领取之后，这条 UPDATE 影响 0 行 —— 既不会把
    僵尸任务刷成「还活着」，也不会覆盖别人已经写下的终态。
    """
    conditions = [
        PurchaseJobRecord.id == job_id,
        PurchaseJobRecord.status == "running",
    ]
    if lease_token is not None:
        conditions.append(PurchaseJobRecord.lease_token == lease_token)
    async with SessionLocal() as db:
        result = await db.execute(
            update(PurchaseJobRecord)
            .where(*conditions)
            .values(heartbeat_at=utcnow())
        )
        await db.commit()
    return (result.rowcount or 0) > 0


async def _heartbeat_loop(job_id: int, lease_token: str | None) -> None:
    """周期写心跳；单轮失败只记日志，绝不打断抢购本身。"""
    interval = heartbeat_interval_seconds()
    while True:
        await asyncio.sleep(interval)
        try:
            still_ours = await _write_heartbeat(job_id, lease_token)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # SQLITE_BUSY / 库被锁 / 连接瞬断：心跳丢了最坏结果是本任务被
            # 别的进程当僵尸回收（可重试），而让异常冒出去会直接毁掉正在
            # 进行的抢购 —— 所以这里只降级记录，下一轮继续。
            logger.debug("任务心跳写入失败 job=%s: %s", job_id, exc)
            continue
        if not still_ours:
            # 已经写到终态或被回收：继续刷新没有意义，退出协程
            logger.debug("任务心跳停止 job=%s：本行已不归本 worker", job_id)
            return


def _start_heartbeat(job_id: int, lease_token: str | None) -> asyncio.Task | None:
    """起心跳协程；必须在 finally 里用 _stop_heartbeat 收掉，避免协程泄漏。"""
    try:
        return asyncio.create_task(
            _heartbeat_loop(job_id, lease_token),
            name=f"purchase-heartbeat-{job_id}",
        )
    except RuntimeError:  # 没有运行中的事件循环（保护性分支）
        logger.debug("无法启动任务心跳 job=%s：没有运行中的事件循环", job_id)
        return None


async def _stop_heartbeat(task: asyncio.Task | None) -> None:
    """取消并等待心跳协程结束；本身被取消时也不把取消抛给调用方。"""
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as exc:  # noqa: BLE001 - 收尾阶段尽力而为
        logger.debug("停止任务心跳时异常: %s", exc)


async def execute_db_job(record) -> None:
    """由 purchase worker 领取数据库任务后执行。"""
    from app.services import purchase_queue

    async with SessionLocal() as db:
        card = (
            await db.execute(select(CardKey).where(CardKey.key == record.card_key))
        ).scalars().first()
        if card is None:
            await purchase_queue.finish(
                record.id,
                "failed",
                "卡密不存在",
                last_error="卡密不存在",
                lease_token=record.lease_token,
            )
            return
        storage_state = card.login_state
        csrf_token = card.login_csrf_token

    job = PurchaseJob(key=record.card_key, status="running")
    _jobs[record.card_key] = job
    await log_event(
        "purchase",
        "purchase_start",
        f"worker 执行抢购任务 {record.card_key}",
        key=record.card_key,
        detail={
            "job_id": record.id,
            "session_time": record.session_time,
            "region": record.region,
            "proxy": bool(record.proxy_url),
        },
    )

    # 心跳覆盖「真正开始执行 → 写下终态」的整个区间：中间可能有长达
    # purchase_prepare_seconds 的等待，没有心跳时别的进程无法区分「在等
    # 开抢」和「进程已经崩了」。
    heartbeat = _start_heartbeat(record.id, record.lease_token)
    try:
        if not storage_state:
            job.status = "failed"
            job.message = "缺少登录态"
            return
        await _execute(
            job,
            storage_state,
            record.session_time,
            record.region,
            record.proxy_url,
            csrf_token=csrf_token,
        )
    finally:
        # 先停心跳再落终态：否则终态写完之后心跳仍可能多打一次，
        # 与 finish() 的 UPDATE 争同一行的写锁（SQLite 下就是无谓的 BUSY）。
        await _stop_heartbeat(heartbeat)
        await purchase_queue.finish(
            record.id,
            job.status,
            job.message,
            order_status=job.order_status,
            order_no=job.order_no,
            big_deal_no=job.big_deal_no,
            last_error=None if job.status == "success" else job.message,
            lease_token=record.lease_token,
        )


async def _load_login_auth(key: str) -> tuple[str | None, str | None]:
    async with SessionLocal() as db:
        card = (
            await db.execute(select(CardKey).where(CardKey.key == key))
        ).scalars().first()
        if card is None:
            return None, None
        return card.login_state, card.login_csrf_token


async def _save_csrf_token(key: str, token: str | None) -> None:
    if not token:
        return
    async with SessionLocal() as db:
        card = (
            await db.execute(select(CardKey).where(CardKey.key == key))
        ).scalars().first()
        if card is None:
            return
        card.login_csrf_token = token
        card.updated_at = utcnow()
        await db.commit()


async def _persist_http_success(job: PurchaseJob, deal: dict) -> None:
    """HTTP 通道下单成功：与浏览器路径相同的回写与通知。"""
    deal_names = deal.get("deal_names") or ["?"]
    order_no = str(deal_names[0])
    big_deal_no = str(deal.get("big_deal_no", "")) or None
    job.order_status = "待支付"
    job.order_no = order_no
    job.big_deal_no = big_deal_no
    job.status = "success"
    await job.log("下单成功（HTTP 通道），订单保留 1 小时，请尽快支付")
    await _persist(
        job.key,
        order_status="待支付",
        order_no=order_no,
        big_deal_no=big_deal_no,
        last_error=None,
        key_status="已使用",
        order_created_at=utcnow(),
        reset_paid=True,
    )
    await log_event(
        "purchase",
        "purchase_success",
        f"下单成功（HTTP）：{order_no}",
        key=job.key,
        detail={"order_no": order_no, "big_deal_no": big_deal_no, "via": "http"},
    )
    notify_later(
        "purchase_success",
        f"抢单成功 {job.key}",
        f"订单号 {order_no}，请尽快支付",
        {"order_no": order_no, "big_deal_no": big_deal_no, "via": "http"},
    )


async def _mark_purchase_failed(job: PurchaseJob, reason: str) -> None:
    """HTTP 通道未抢到：与浏览器路径相同的失败回写。"""
    job.status = "failed"
    job.order_status = "失败"
    await job.log("未抢到，已停止；可点击「立即抢单」在本场次内重试")
    await _persist(
        job.key,
        order_status="失败",
        last_error=reason,
        key_status="已使用",
    )
    await log_event(
        "purchase",
        "purchase_fail",
        f"抢购结束，未抢到（HTTP）: {reason}",
        key=job.key,
        level="warning",
    )
    notify_later(
        "purchase_fail",
        f"抢单未成功 {job.key}",
        "本场次未抢到，可在窗口内手动重试",
    )


async def _mark_relogin_needed(key: str, error: str) -> None:
    async with SessionLocal() as db:
        card = (
            await db.execute(select(CardKey).where(CardKey.key == key))
        ).scalars().first()
        if card is None:
            return
        # 终态守卫：已抢到单（待支付/已支付）的卡不能被回退成待完成，
        # 否则调度器会把它当新任务再排一场 → 重复下单。
        if card.order_status in {"待支付", "已支付"}:
            logger.warning(
                "purchase[%s] 检测到登录异常，但订单已是 %s，不回退状态",
                key,
                card.order_status,
            )
            return
        card.login_status = 0
        card.order_status = "待完成"
        card.purchase_started_at = None
        card.last_error = error
        card.updated_at = utcnow()
        await db.commit()


async def _persist(
    key: str,
    *,
    order_status: str | None = None,
    order_no: str | None = None,
    big_deal_no: str | None = None,
    last_error: str | None = None,
    key_status: str | None = None,
    order_created_at: datetime | None = None,
    order_paid_at: datetime | None = None,
    reset_paid: bool = False,
) -> None:
    async with SessionLocal() as db:
        card = (
            await db.execute(select(CardKey).where(CardKey.key == key))
        ).scalars().first()
        if card is None:
            return
        if order_status is not None:
            card.order_status = order_status
        if order_no is not None:
            card.order_no = order_no
        if big_deal_no is not None:
            card.big_deal_no = big_deal_no
        if key_status is not None:
            card.key_status = key_status
        if order_created_at is not None:
            card.order_created_at = order_created_at
        if order_paid_at is not None:
            card.order_paid_at = order_paid_at
        if reset_paid:
            card.order_paid_at = None
        card.last_error = last_error
        card.updated_at = utcnow()
        await db.commit()


async def _wait_until_session_start(
    target_dt: datetime,
    offset_ms: int,
    on_wait=None,
    advance_ms: int | None = None,
) -> None:
    """阻塞到「场次开始 - 提前量」。

    浏览器路径由 TencentClient.wait_for_session 负责等待；HTTP 路径没有浏览器，
    必须自己等待，否则突发会在开抢前几十秒打完（实测导致整场白跑）。

    两段式（2026-11-27 实测改进，见 audit/SECKILL-CHANNEL.md）：

    1. 粗等：只按墙钟睡到「目标时刻 - 50ms」就停，剩下的交给第 2 段；
    2. 精对齐：用 monotonic 校准到绝对发射点，2ms 粒度收尾。

    旧实现是一段 `sleep(min(remaining, 5.0))`，最后一段完全依赖调度器一次睡准，
    在手机（Linux/arm64）上实测平均迟到 +1.71ms、p90 +2.28ms、最差 +2.90ms；
    两段式后平均 +0.83ms、p90 +1.21ms、最差 +1.48ms。这点毫秒在 T0 正秒就是
    一封请求「落在闸门内」和「被判尚未开始」的差别。
    """
    if advance_ms is None:
        advance_ms = settings.seckill_advance_ms
    advance = timedelta(milliseconds=max(0, advance_ms))
    fire_at = target_dt - advance
    guard = 0.05

    while True:
        now = now_local() + timedelta(milliseconds=offset_ms)
        remaining = (fire_at - now).total_seconds()
        if remaining <= guard:
            break
        if on_wait is not None and remaining > 1:
            await on_wait(f"等待开抢：{fire_at:%H:%M:%S}（剩 {remaining:.0f}s）")
            on_wait = None
        await asyncio.sleep(min(remaining - guard, 5.0))

    # 精对齐：把「到点」换算成 monotonic 绝对时刻，避免墙钟在最后 50ms 里跳变
    server_now = now_local() + timedelta(milliseconds=offset_ms)
    fire_mono = time.monotonic() + (fire_at - server_now).total_seconds()
    while True:
        left = fire_mono - time.monotonic()
        if left <= 0:
            return
        await asyncio.sleep(min(left, 0.002))


# 开售前探测里出现这些信号，说明缓存的 CSRF / Cookie 已经死了
_CSRF_DEAD_HTTP_CODES = {401, 403}
_CSRF_DEAD_MARKERS = (
    "CSRF",
    "csrf",
    "NOT-LOGINED",
    "NOTLOGINED",
    "未登录",
    "登录已失效",
    "登录态已失效",
    "no login",
)


def csrf_state_from_probe(available: dict | None) -> str:
    """用开售前那次 `check_goods_available` 的结果判断缓存的 CSRF 还能不能用。

    返回 ``"ok"`` / ``"dead"`` / ``"unknown"``。

    为什么需要这个判定：HTTP 通道**只用缓存的 CSRF**，一旦它在开售前已经失效，
    旧逻辑要等到 T0 打出第一发、被服务端回 CSRF 错误后，才回退浏览器 ——
    那时候再拉起 Chromium（3~5s）早就错过开售窗口，等于整场报废。
    探测发生在 T0 前几十秒，是唯一能提前发现并换道的时机。
    """
    if not isinstance(available, dict):
        return "unknown"
    code = available.get("code")
    if code in _CSRF_DEAD_HTTP_CODES:
        return "dead"
    msg = str(available.get("msg") or "")
    if msg and any(marker in msg for marker in _CSRF_DEAD_MARKERS):
        return "dead"
    return "ok"


async def _pick_live_proxy(
    csrf_token: str | None,
    job=None,
) -> str | None:
    """实测所有槽位，返回最快且真能出网的出口地址。

    代理池的 healthy 标记不可靠（并发切 selector 会串味），浏览器登录态校验
    又必须依赖一个真能出网的出口，所以在开抢前亲自打一遍只读接口来挑。
    """
    slots = [
        FanoutSlot(
            label=f"槽位{info['index']}",
            proxy=f"http://127.0.0.1:{info['port']}",
        )
        for info in proxy_manager.slots()
    ]
    if not slots:
        return None
    rtts = await asyncio.gather(
        *(measure_slot_rtt_ms(s.proxy, csrf_token) for s in slots)
    )
    measured = [
        (slot, rtt)
        for slot, rtt in zip(slots, rtts, strict=False)
        if rtt is not None
    ]
    if not measured:
        return None
    measured.sort(key=lambda item: item[1])
    best, rtt = measured[0]
    logger.info("齐射模式选中可用出口 %s（%.0fms）", best.label, rtt)
    if job is not None:
        await job.log(f"齐射模式：可用出口 {len(measured)} 个，最快 {best.label}")
    return best.proxy


async def _run_fanout(
    *,
    job,
    target_dt: datetime,
    offset_ms: int,
    state: dict,
    csrf_token: str | None,
    region_id: int,
) -> tuple[bool, dict | None]:
    """多出口齐射：把同一个账号的会话分散到全部可用代理出口上开火。

    实测结论：408 是按「出口 IP」判的硬惩罚，且会持续数十分钟。所以
    一个 IP 打很多发等于自杀；正确做法是每个 IP 只打几发、全部 IP 一起上。

    2026-11-10 修正：提前量必须**逐出口**计算。此前用最快出口的 RTT 套到
    全部出口，快出口因此提前抵达被判「尚未开始」（1101001 × 3），慢出口
    拖在队尾吃「系统繁忙」（1100205 × 25），两头都在烧额度。
    现在每个出口按自己的实测 RTT 算自己的提前量，目标是让**到达时刻**
    对齐开售正秒，而不是让发出时刻对齐。
    """
    slots = [
        FanoutSlot(label=f"槽位{info['index']}", proxy=f"http://127.0.0.1:{info['port']}")
        for info in proxy_manager.slots()
    ]
    if not slots:
        await job.log("没有可用代理出口，回落到浏览器单出口抢购")
        return False, None

    # 逐出口实测：先预热常驻连接，再复用同一条连接测 RTT。
    # 必须复用预热连接——用新建客户端测到的是「冷连接含握手」，比开火时
    # 真实使用的 keep-alive 连接高 100~300ms，据此算的提前量必然偏大。
    rtt_by_label = await measure_slots_rtt(slots, csrf_token)
    measured: list[tuple[FanoutSlot, float]] = [
        (slot, rtt)
        for slot in slots
        for rtt in [rtt_by_label.get(slot.label)]
        if rtt is not None
    ]
    if not measured:
        await job.log("所有代理出口都不可用，回落到浏览器单出口抢购")
        return False, None
    # 慢出口也留着（多一个 IP 多一份额度），但优先把快的排在前面
    measured.sort(key=lambda item: item[1])
    live_slots = [slot for slot, _rtt in measured]
    rtt_ms = measured[0][1]

    # 逐出口提前量：单程 ≈ RTT × ratio，再减掉「落在正秒后多少毫秒」的余量
    advances: dict[str, int] = {}
    for slot, rtt in measured:
        if settings.seckill_fanout_per_slot_advance:
            advances[slot.label] = resolve_slot_advance_ms(rtt)
        else:
            advances[slot.label] = resolve_slot_advance_ms(rtt_ms)
    lead_ms = max(advances.values()) if advances else 0
    advance_ms = lead_ms  # 等待到「最早需要出发」的那个时刻
    warmed = await warmup_fanout_slots(live_slots, csrf_token)
    await job.log(
        f"齐射准备：{len(live_slots)} 个可用出口（预热成功 {warmed} 个），"
        f"最快往返 {rtt_ms:.0f}ms，"
        f"逐出口提前量 {min(advances.values())}~{max(advances.values())}ms"
        f"（目标：各出口请求同时落到开售正秒后 "
        f"{settings.seckill_landing_margin_ms}ms）"
    )

    await _wait_until_session_start(
        target_dt, offset_ms, job.log, advance_ms=advance_ms
    )
    # 等待循环的睡眠粒度最长 5s，醒来时未必正好是目标时刻。用「校正后的
    # 服务端当前时间」反推 T0 落在哪个 monotonic 点上，而不是假定刚好睡到点。
    #   服务端现在 = now_local() + offset
    #   T0 距现在 = target_dt − 服务端现在
    server_now = now_local() + timedelta(milliseconds=offset_ms)
    session_monotonic = time.monotonic() + (target_dt - server_now).total_seconds()
    await job.log(
        f"T0 基准已锁定：距发射窗口 {max(0.0, session_monotonic - time.monotonic()):.3f}s"
    )

    goods_param = {
        **current_activity().goods_param,
        "regionId": region_id,
    }
    return await rapid_purchase_fanout(
        state,
        csrf_token,
        goods_param,
        live_slots,
        on_progress=job.log,
        per_slot=max(1, settings.seckill_fanout_per_slot),
        wave_gap_ms=max(30, settings.seckill_fanout_wave_gap_ms),
        duration_s=max(1, settings.seckill_duration),
        max_per_slot=max(1, settings.seckill_fanout_max_per_slot),
        slow_gap_ms=max(100, settings.seckill_fanout_slow_gap_ms),
        slot_advance_ms=advances,
        session_monotonic=session_monotonic,
    )


def _resolve_http_advance(slot_latency_ms: int | None) -> int:
    """算出 HTTP 通道该提前多少毫秒开打。

    目标是「让首个请求在开售那一刻到达服务端」：
    提前量 ≈ 单程延迟（约往返的一半）+ 抖动余量。
    提前太多只会在开售前空打、换来「秒杀尚未开始」；提前太少则前几次全部晚到。
    """
    fixed = max(0, settings.seckill_http_advance_ms)
    if not settings.seckill_http_adaptive_advance or not slot_latency_ms:
        return fixed
    one_way = max(0, slot_latency_ms) / 2
    value = int(one_way + max(0, settings.seckill_http_advance_margin_ms))
    return max(
        settings.seckill_http_advance_min_ms,
        min(settings.seckill_http_advance_max_ms, value),
    )


async def _execute(
    job: PurchaseJob,
    storage_state_raw: str | None,
    session_time: str | None,
    region: str | None,
    proxy_url: str | None = None,
    csrf_token: str | None = None,
) -> None:
    job.status = "running"
    # 客户没选地域时必须落到明确默认值，而不是静默按某个 regionId 下单
    effective_region = (region or "").strip()
    if not effective_region:
        effective_region = settings.default_region
        region_missing = True
    else:
        region_missing = effective_region not in REGIONS
    region = effective_region
    region_id = REGIONS.get(effective_region, REGIONS[settings.default_region])
    state = parse_storage_state(storage_state_raw)
    if not state:
        job.status = "failed"
        job.message = "缺少登录态，请重新扫码"
        return

    offset_ms = await current_offset_ms()
    target = session_time or find_nearest_session(offset_ms)
    try:
        target_dt = datetime.strptime(target, "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        job.status = "failed"
        job.message = f"场次格式不正确: {target}"
        return

    # 地域必须明确：客户没选时按默认值下单，并在任务日志里说清楚
    if region_missing:
        await job.log(
            f"未指定地域，按默认地域「{effective_region}」下单"
            f"（regionId={region_id}）"
        )

    # 1. 先用 HTTP + 缓存的 CSRF 复核登录态：确认有效时可省掉浏览器预检
    http_login = await check_login_http(state, csrf_token, proxy_url)
    if http_login is True:
        await job.log("登录态预检通过")
    elif http_login is False:
        job.status = "failed"
        job.message = "登录态已失效，请重新扫码登录"
        await job.log(job.message)
        await _mark_relogin_needed(job.key, "登录态已失效")
        notify_later(
            "login_invalid",
            f"登录态失效 {job.key}",
            "开抢前 HTTP 校验未通过，已跳过本次抢购",
        )
        return
    else:
        await job.log("登录态将在开抢前由浏览器复核")
    await job.log(f"目标场次 {target}，地域 {region or '默认'}")

    # 2. 等待期间不启动浏览器，只在开抢前 purchase_prepare_seconds 秒拉起
    prepare_at = target_dt - timedelta(
        seconds=max(5, settings.purchase_prepare_seconds)
    )
    now = now_local() + timedelta(milliseconds=offset_ms)
    if (prepare_at - now).total_seconds() > 3600:
        # 队列理论上不会把这么远的任务派发出来；避免长期占用 worker 槽位
        job.status = "failed"
        job.message = f"距离场次 {target} 过远，请在开抢前重新发起"
        await job.log(job.message)
        return

    # 并发槽位不足时任务会在队列里干等；等到开抢后才轮到就没意义了，
    # 与其打一轮注定失败的突发，不如明确告诉客户「并发已满」。
    grace = max(0, settings.purchase_late_start_grace_seconds)
    late_by = (now - target_dt).total_seconds()
    if late_by > grace:
        delay = (
            f"{int(late_by // 60)} 分 {int(late_by % 60)} 秒"
            if late_by >= 60
            else f"{int(late_by)} 秒"
        )
        job.status = "failed"
        job.order_status = "失败"
        job.message = (
            f"并发槽位已满，比开抢时间晚了 {delay}，本场次已放弃"
            f"（当前同时抢购上限 {settings.purchase_max_concurrency} 个账号）"
        )
        await job.log(job.message)
        await _persist(
            job.key,
            order_status="失败",
            last_error=job.message,
            key_status="已使用",
        )
        await log_event(
            "purchase",
            "purchase_late_skip",
            f"并发已满，错过开抢 {delay}：{job.key}",
            key=job.key,
            level="warning",
            detail={
                "session_time": target,
                "late_by_seconds": int(late_by),
                "max_concurrency": settings.purchase_max_concurrency,
            },
        )
        notify_later(
            "purchase_fail",
            f"抢单未开始 {job.key}",
            job.message,
        )
        return

    while True:
        now = now_local() + timedelta(milliseconds=offset_ms)
        remaining = (prepare_at - now).total_seconds()
        if remaining <= 0:
            break
        await asyncio.sleep(min(remaining, 30.0))

    # 排队期间客户可能重新扫码，开抢前重新读取一次最新登录态与 CSRF token
    fresh_state_raw, fresh_csrf = await _load_login_auth(job.key)
    fresh_state = parse_storage_state(fresh_state_raw)
    if fresh_state:
        state = fresh_state
    if fresh_csrf:
        csrf_token = fresh_csrf

    # 开抢前挑最快的出口：入队时分配的槽位可能已经变慢或失效
    slot_latency_ms: int | None = None
    if settings.proxy_optimize_before_purchase and proxy_pool.enabled:
        try:
            new_proxy, info = await proxy_pool.prepare_card_proxy(job.key)
        except Exception as exc:  # noqa: BLE001 - 优化失败不该阻断抢购
            logger.warning("purchase[%s] 出口优化失败: %s", job.key, exc)
            new_proxy, info = None, {}
        if new_proxy:
            slot_latency_ms = info.get("latency_ms")
            if new_proxy != proxy_url:
                await job.log(
                    f"出口优化：切到槽位 {info.get('slot')} "
                    f"{info.get('node_name')}（{info.get('latency_ms')}ms）"
                )
            else:
                await job.log(
                    f"出口最优：槽位 {info.get('slot')} "
                    f"{info.get('node_name')}（{info.get('latency_ms')}ms）"
                )
            proxy_url = new_proxy

    # 开抢前最后一次 HTTP 复核 + 商品可用性探测（preview，不会下单）
    if fresh_state:
        recheck = await check_login_http(state, csrf_token, proxy_url)
        if recheck is False:
            job.status = "failed"
            job.message = "登录态已失效，请重新扫码登录"
            await job.log(job.message)
            await _mark_relogin_needed(job.key, "登录态已失效")
            notify_later(
                "login_invalid",
                f"登录态失效 {job.key}",
                "开抢前复核未通过，已跳过本次抢购",
            )
            return
        if recheck is True:
            await job.log("开抢前登录态复核通过")

    available = await check_goods_available(state, csrf_token, proxy_url)
    if available is not None:
        await job.log(f"商品探测: {str(available)[:160]}")

    # 资格闸门：check-available 的 user_available / idcard_available 直接决定
    # 「这个账号本场能不能买」。以前只把整个 JSON 截 160 字打进日志，从不判定，
    # 于是「库存有货、账号 0 额度」的场次照样打满 36 发（2026-11-10 10:00 场次
    # 实测 user_available=0，全数白打）。判定结果只是「劝退信号」，
    # 默认不拦截——开售前额度可能尚未下发，误判代价比白打一轮更大。
    qualified, qual_reason = qualification_of(available)
    if qualified is True:
        await job.log(f"资格检查通过：{qual_reason}")
    elif qualified is False:
        await job.log(f"资格检查：{qual_reason}")
        logger.warning("purchase[%s] 资格检查未通过: %s", job.key, qual_reason)
        # 这里**只告警、绝不中止**。开售前几十秒额度可能尚未下发，
        # 此时就放弃会误杀本来能买的账号。真正有决定权的是开售前
        # （T0−3s）那次复检：两次都判定无额度才放弃（见 _run_fanout）。
        await job.log(
            "（早于开售，额度可能尚未下发；将在开售前 3 秒复检后再决定）"
            if settings.seckill_qualification_gate
            else "（资格闸门已关闭，继续尝试）"
        )
    else:
        await job.log(f"资格检查跳过：{qual_reason}")

    # 开售前资格复检（有决定权的那一次）。
    # 前面那次探测距开售还有几十秒，额度有可能到开售才下发，所以必须先告警、
    # 到这里再决定。放在通道分叉之前，HTTP 与浏览器/齐射两条路径都能覆盖。
    # 只有这里也判定为无额度，才真的放弃本场——两次都说没有，基本可排除
    # 「字段恰好卡在 T0 才翻转」的误判（2026-11-10 两次场次实测该账号
    # user_available 全程为 0，整场 35~36 发全部白打）。
    if settings.seckill_qualification_gate:
        gate_probe_ms = max(1500, int((slot_latency_ms or 500) * 2) + 800)
        await _wait_until_session_start(
            target_dt, offset_ms, job.log, advance_ms=gate_probe_ms
        )
        recheck = await check_goods_available(state, csrf_token, proxy_url)
        qualified2, reason2 = qualification_of(recheck)
        await job.log(f"开售前资格复检：{reason2}")
        if qualified2 is False:
            job.status = "failed"
            job.order_status = "失败"
            job.message = f"账号不具备本场购买资格（复检确认）：{reason2}"
            await _persist(
                job.key,
                order_status="失败",
                last_error=job.message,
                key_status="已使用",
            )
            await log_event(
                "purchase",
                "purchase_no_qualification",
                f"开售前复检仍未通过，已放弃本场：{reason2}",
                key=job.key,
                level="warning",
                detail={"reason": reason2},
            )
            notify_later(
                "purchase_fail",
                f"抢单未开始 {job.key}",
                job.message,
            )
            return
    else:
        await job.log("资格闸门已关闭，不做开售前复检")

    # HTTP 快速通道：token 有效时纯 HTTP 突发，不加载活动页浏览器；
    # token 失效（CSRF 拒绝）自动回退浏览器路径。
    # 通道由运行时开关决定（管理后台可热切换），环境变量只是缺省值。
    #
    # 开售前那次探测顺带告诉我们「缓存的 CSRF 还活着吗」：如果已经失效，
    # 必须**在 T0 之前**改道浏览器，否则要等第一发被服务端拒了才回退，
    # 而拉起 Chromium 要 3~5s，那时开售窗口早过了。
    csrf_state = csrf_state_from_probe(available)
    # 实测（audit/SECKILL-EVIDENCE.md）：这台机器的对时偏差中位数 -668ms、
    # 60% 的采样 |偏差| ≥500ms —— 这个量级足以让任何通道都打不准 T0。
    # 提前把偏移量打给客户看，比事后怀疑通道更有用。
    if abs(offset_ms) >= 300:
        await job.log(
            f"时间偏移 {offset_ms:+d}ms（|偏移|≥300ms 会明显影响落点，建议检查对时/网络）"
        )
    http_ok = (
        runtime_config.purchase_http_first()
        and available is not None
        and csrf_state != "dead"
    )
    if csrf_state == "dead" and runtime_config.purchase_http_first():
        await job.log(
            "开售前探测发现 CSRF/登录态已失效，提前改用浏览器通道"
            "（避免开抢后才回退，那时已错过窗口）"
        )
        logger.warning("purchase[%s] 探测判定 CSRF 已失效，提前改道浏览器", job.key)

    if http_ok:
        await job.log("抢购通道: HTTP")
        logger.info(
            "purchase[%s] 通道=HTTP proxy=%s csrf=%s",
            job.key,
            bool(proxy_url),
            bool(csrf_token),
        )
        # 关键：HTTP 路径没有浏览器去等场次，必须自己等到开抢时刻，
        # 否则突发会在场次开始前几十秒全部打完（等于整场白跑）。
        # 提前量按实测往返延迟推算：请求应在「开售时刻」到达服务端，
        # 所以提前量 ≈ 单程时间 + 一点抖动余量，而不是拍一个固定值。
        advance_ms = _resolve_http_advance(slot_latency_ms)
        await _wait_until_session_start(
            target_dt,
            offset_ms,
            job.log,
            advance_ms=advance_ms,
        )
        # 记录实际开打时刻与计划的偏差：>200ms 就说明还有时序问题要查。
        # 必须与等待循环同一时钟（now_local + offset），否则 offset 非 0 时
        # drift 会被系统性偏移一整个 offset 值，WARNING 天天误报。
        drift_ms = (
            now_local() + timedelta(milliseconds=offset_ms)
            - (target_dt - timedelta(milliseconds=advance_ms))
        ).total_seconds() * 1000
        await job.log(
            f"到点开抢（{target}），提前量 {advance_ms}ms"
            + (
                f"（按实测 {slot_latency_ms}ms 推算，单程约 "
                f"{int(slot_latency_ms / 2)}ms）"
                if slot_latency_ms
                else "（固定值）"
            )
            + f"，实际偏差 {drift_ms:+.0f}ms"
        )
        if abs(drift_ms) > 200:
            logger.warning(
                "purchase[%s] 开打时刻偏差 %+.0fms",
                job.key,
                drift_ms,
            )
        # 等待期间客户可能改了地域：任务 claim 后 region 已固化在 job 里，
        # 不回读就会按旧地域下单（腾讯云地域不可改单）。
        try:
            async with SessionLocal() as db:
                latest_region = (
                    await db.execute(
                        select(CardKey.region).where(CardKey.key == job.key)
                    )
                ).scalar()
            if latest_region and latest_region != region:
                await job.log(
                    f"地域已更新：{region} → {latest_region}，按新地域下单"
                )
                region = latest_region
                region_id = REGIONS.get(
                    latest_region, REGIONS[settings.default_region]
                )
        except Exception:  # noqa: BLE001 - 回读失败不阻断开抢
            logger.exception("purchase[%s] 回读地域失败", job.key)
        success, deal = await rapid_purchase_http(
            state,
            csrf_token,
            {**current_activity().goods_param, "regionId": region_id},
            proxy=proxy_url,
            on_progress=job.log,
        )
        if success:
            await _persist_http_success(job, deal)
            return
        if isinstance(deal, dict) and deal.get("__blocked"):
            # 服务端业务规则拒绝：原因必须贯穿到 message/日志/通知，
            # 不能复用 _mark_purchase_failed（它会把 message 覆盖成「未抢到」）
            reason = str(deal.get("__blocked"))[:200]
            job.status = "failed"
            job.order_status = "失败"
            job.message = reason
            await job.log(f"服务端拒绝：{reason[:120]}")
            await _persist(
                job.key,
                order_status="失败",
                last_error=reason,
                key_status="已使用",
            )
            await log_event(
                "purchase",
                "purchase_blocked",
                f"服务端拒绝下单（HTTP）: {reason[:120]}",
                key=job.key,
                level="warning",
                detail={"reason": reason, "via": "http"},
            )
            notify_later(
                "purchase_fail",
                f"抢单未成功 {job.key}",
                reason,
            )
            return
        if isinstance(deal, dict) and deal.get("__transport_failed"):
            # 请求根本没发出去（代理/网络异常）：不能当成「售罄」收尾，
            # 否则浏览器兜底永远不会触发，日志也无法区分原因。
            await job.log(
                "HTTP 请求全部失败（网络/代理异常 "
                f"{deal.get('__transport_failed')} 次），改用浏览器通道"
            )
            logger.warning(
                "purchase[%s] HTTP 请求全部失败，回退浏览器", job.key
            )
        elif not (isinstance(deal, dict) and deal.get("__csrf_rejected")):
            # 非 CSRF 原因的失败（售罄/风控），按未抢到处理
            await _mark_purchase_failed(job, "未抢到")
            return
        else:
            await job.log("HTTP 通道 CSRF 失效，回退浏览器路径")
            logger.warning(
                "purchase[%s] HTTP 通道 CSRF 失效，回退浏览器", job.key
            )
            # token 已失效，重新从数据库读取（可能已被其它任务刷新）
            _, fresh_csrf = await _load_login_auth(job.key)
            if fresh_csrf:
                csrf_token = fresh_csrf
    else:
        if not runtime_config.purchase_http_first():
            reason = "通道设置为浏览器"
        elif csrf_state == "dead":
            reason = "开售前探测显示 CSRF/登录态失效，已提前改用浏览器"
        else:
            reason = "商品探测未返回结果，改用浏览器"
        await job.log(f"抢购通道: 浏览器（{reason}）")
        logger.info("purchase[%s] 通道=浏览器 (%s)", job.key, reason)

    if settings.seckill_fanout_enabled and proxy_pool.enabled:
        live_proxy = await _pick_live_proxy(csrf_token, job)
        if live_proxy:
            proxy_url = live_proxy

    client = TencentClient(
        state,
        region_id=region_id,
        proxy=proxy_url,
        csrf_token=csrf_token,
    )
    browser_started = False
    # HTTP 模式按 purchase_max_concurrency（默认 10）领任务，
    # 但每个任务都可能回退到浏览器；每个 Chromium context 约 860MB，
    # 没有闸门就会 10 个同时拉起把容器 OOM 掉。这里按浏览器并发上限排队。
    browser_gate = _browser_gate()
    gate_acquired = False
    gate_timeout = max(
        5.0, float(max(0, settings.purchase_late_start_grace_seconds)) + 60.0
    )
    try:
        await asyncio.wait_for(browser_gate.acquire(), timeout=gate_timeout)
        gate_acquired = True
    except TimeoutError:
        # 原来这里是无限等待：闸被占满时任务永远停在 running，worker 并发槽位被
        # 占死，还会被 recover_stale 当成卡死回收 → 同一卡密被再执行一遍。
        # 等不到槽位就没有意义了，到点明确放弃（与「并发已满」路径同文案风格）。
        job.status = "failed"
        job.order_status = "失败"
        job.message = (
            f"排队等待浏览器并发槽位超过 {int(gate_timeout)} 秒，本场次已放弃"
            f"（当前同时抢购上限 {settings.purchase_browser_max_concurrency} 个账号）"
        )
        await job.log(job.message)
        await _persist(
            job.key,
            order_status="失败",
            last_error=job.message,
            key_status="已使用",
        )
        await log_event(
            "purchase",
            "purchase_late_skip",
            f"浏览器并发槽位排队超时，已放弃本场：{job.key}",
            key=job.key,
            level="warning",
            detail={"gate_timeout_seconds": int(gate_timeout)},
        )
        notify_later("purchase_fail", f"抢单未开始 {job.key}", job.message)
        return
    try:
        # 抢到闸后复核是否已迟到：闸只有 2 个，多个账号同时回退浏览器时，
        # 后面的任务会被排队推到 T+7 / T+17…，此时再打满 10 秒纯属浪费，
        # 还会长期占住 worker 并发槽位把其它账号一起拖晚。
        # 时间基准必须带业务时钟偏移，与文件其它判定保持一致。
        late_by = (
            now_local() + timedelta(milliseconds=offset_ms) - target_dt
        ).total_seconds()
        if late_by > max(0, settings.purchase_late_start_grace_seconds):
            job.status = "failed"
            job.order_status = "失败"
            job.message = f"排队等待浏览器并发槽位，已错过开抢 {late_by:.0f}s，本场次已放弃"
            await job.log(job.message)
            # 与「并发已满，错过开抢」路径一致：卡密必须落「失败」并释放占位，
            # 否则前端看到任务失败、卡密却停在「待完成 + 占位」，15 分钟内无法重排。
            await _persist(
                job.key,
                order_status="失败",
                last_error=job.message,
                key_status="已使用",
            )
            await log_event(
                "purchase",
                "purchase_late_skip",
                f"并发槽位排队导致迟到，已放弃本场：{job.key}",
                key=job.key,
                level="warning",
                detail={"late_by_seconds": int(late_by)},
            )
            return
        await job.log("启动浏览器并恢复登录态")
        try:
            await client.start()
            browser_started = True
        except Exception as exc:  # noqa: BLE001
            if not settings.seckill_fanout_enabled:
                raise
            # 齐射模式不靠浏览器开火：只是借它刷新 CSRF。
            # 出口挂掉时绝不能因为页面打不开就把整场判死。
            await job.log(
                f"浏览器启动失败（{type(exc).__name__}），"
                "改用库内 CSRF 继续齐射"
            )
            logger.warning(
                "purchase[%s] 浏览器启动失败，继续齐射: %s", job.key, exc
            )

        logged_in = browser_started and await client.check_login()
        if not logged_in:
            if settings.seckill_fanout_enabled:
                # 齐射模式不依赖这个浏览器出口：CSRF 沿用库里已有的 token，
                # 真正的抢购会分散到全部可用出口上，这里不做「登录失效」判定。
                await job.log("浏览器出口校验未通过，继续走多出口齐射")
                logger.warning(
                    "purchase[%s] 浏览器出口校验未通过，继续齐射", job.key
                )
            else:
                # 先区分是登录态真的失效，还是代理出口挂了：代理不通时
                # check_login 同样返回 False，不能据此判客户登录失效。
                if proxy_url and not await proxy_pool.check_card_slot_alive(
                    job.key
                ):
                    job.status = "failed"
                    job.message = "代理出口不可用，请重试"
                    await job.log(job.message)
                    await log_event(
                        "purchase",
                        "purchase_proxy_dead",
                        "抢购前代理出口不可用，未判定登录失效",
                        key=job.key,
                        level="warning",
                    )
                    return
                job.status = "failed"
                job.message = "登录态无效，请重新扫码登录"
                await job.log("登录态无效，已标记为待重新登录")
                await _mark_relogin_needed(job.key, "登录态无效")
                await log_event(
                    "purchase",
                    "purchase_login_invalid",
                    "抢购前登录态校验失败，已标记为待重新登录",
                    key=job.key,
                    level="warning",
                )
                notify_later(
                    "login_invalid",
                    f"登录态失效 {job.key}",
                    "抢购前校验失败，客户需要重新扫码",
                )
                return

        # 顺手刷新 CSRF token，后续检测/抢购可直接走 HTTP 预检
        if browser_started:
            new_token = await client.capture_csrf_token(timeout=5)
            if new_token and new_token != csrf_token:
                csrf_token = new_token
                await _save_csrf_token(job.key, new_token)

        max_retries = (
            max(0, settings.purchase_max_retries)
            if settings.purchase_auto_retry
            else 0
        )
        attempt = 0
        blocked_reason: str | None = None
        success = False
        deal: dict | None = None

        if settings.seckill_fanout_enabled:
            success, deal = await _run_fanout(
                job=job,
                target_dt=target_dt,
                offset_ms=offset_ms,
                state=state,
                csrf_token=csrf_token,
                region_id=region_id,
            )
            if not success and isinstance(deal, dict) and deal.get("__blocked"):
                blocked_reason = str(deal.get("__blocked"))
                await job.log(f"服务端拒绝：{blocked_reason[:120]}")
        else:
            await client.wait_for_session(target, offset_ms)
            while True:
                success, deal = await client.rapid_purchase(job.log)
                if not success and isinstance(deal, dict) and deal.get("__blocked"):
                    blocked_reason = str(deal.get("__blocked"))
                    await job.log(f"服务端拒绝：{blocked_reason[:120]}")
                    break
                if success or attempt >= max_retries:
                    break
                attempt += 1
                window_end = target_dt + timedelta(
                    seconds=settings.purchase_window_seconds
                )
                if now_local() >= window_end:
                    await job.log("场次窗口已结束，停止自动重试")
                    break
                await job.log(
                    f"未抢到，{settings.purchase_retry_interval_seconds}s 后自动重试"
                    f"（{attempt}/{max_retries}）"
                )
                await asyncio.sleep(
                    max(0, settings.purchase_retry_interval_seconds)
                )

        if success and deal:
            deal_names = deal.get("deal_names") or ["?"]
            order_no = str(deal_names[0])
            big_deal_no = str(deal.get("big_deal_no", "")) or None
            job.order_status = "待支付"
            job.order_no = order_no
            job.big_deal_no = big_deal_no
            job.status = "success"
            await job.log("下单成功，订单保留 1 小时，请尽快支付")
            await _persist(
                job.key,
                order_status="待支付",
                order_no=order_no,
                big_deal_no=big_deal_no,
                last_error=None,
                key_status="已使用",
                order_created_at=utcnow(),
                reset_paid=True,
            )
            await log_event(
                "purchase",
                "purchase_success",
                f"下单成功：{order_no}",
                key=job.key,
                detail={"order_no": order_no, "big_deal_no": big_deal_no},
            )
            notify_later(
                "purchase_success",
                f"抢单成功 {job.key}",
                f"订单号 {order_no}，请尽快支付",
                {"order_no": order_no, "big_deal_no": big_deal_no},
            )
        else:
            job.status = "failed"
            job.order_status = "失败"
            if blocked_reason:
                # 服务端业务规则拒绝：重试无意义，直接把原因告诉客户
                job.message = blocked_reason[:200]
                await job.log(f"未抢到：{blocked_reason[:120]}")
                await _persist(
                    job.key,
                    order_status="失败",
                    last_error=blocked_reason[:200],
                    key_status="已使用",
                )
                await log_event(
                    "purchase",
                    "purchase_blocked",
                    f"服务端拒绝下单：{blocked_reason[:120]}",
                    key=job.key,
                    level="warning",
                    detail={"reason": blocked_reason[:300]},
                )
                notify_later(
                    "purchase_fail",
                    f"抢单未成功 {job.key}",
                    blocked_reason[:200],
                )
            else:
                await job.log("未抢到，已停止；可点击「立即抢单」在本场次内重试")
                await _persist(
                    job.key,
                    order_status="失败",
                    last_error="未抢到",
                    key_status="已使用",
                )
                await log_event(
                    "purchase",
                    "purchase_fail",
                    "抢购结束，未抢到",
                    key=job.key,
                    level="warning",
                )
                notify_later(
                    "purchase_fail",
                    f"抢单未成功 {job.key}",
                    "本场次未抢到，可在窗口内手动重试",
                )
    except asyncio.CancelledError:
        job.status = "failed"
        job.message = "任务已取消"
        if browser_started:
            await _persist(job.key, order_status="失败", last_error="任务已取消")
        await log_event(
            "purchase",
            "purchase_cancel",
            "抢购任务已取消",
            key=job.key,
            level="warning",
        )
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("抢购任务失败: %s", job.key)
        job.status = "failed"
        job.message = str(exc)
        await job.log(f"任务失败: {exc}")
        if browser_started:
            job.order_status = "失败"
            await _persist(job.key, order_status="失败", last_error=str(exc))
        else:
            # 还没开抢就失败（网络/浏览器启动异常），保留待完成，允许重试
            await _persist(job.key, last_error=str(exc))
        await log_event(
            "purchase",
            "purchase_fail",
            f"抢购任务异常: {exc}",
            key=job.key,
            level="error",
            detail={"error": str(exc)},
        )
    finally:
        await client.close()
        # 不能用 locked() 判断是否要释放：locked() 只在许可数归零时为 True，
        # limit=2 时本任务持有 1 个、locked() 为 False，release 会被跳过，
        # 许可就永久泄漏（并发从 2 塌成 1）。
        if gate_acquired:
            browser_gate.release()
        _prune_jobs()


async def shutdown() -> None:
    _jobs.clear()
    # 闸按 loop 缓存，进程内重建 loop 时不清会滞留旧 loop 引用
    _browser_gates.clear()
