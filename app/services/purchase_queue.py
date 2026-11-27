"""数据库抢购任务队列与多 worker 执行器。"""

import asyncio
import functools
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.timeutil import local_tz, now_local
from app.db.session import SessionLocal
from app.models.card_key import utcnow
from app.models.purchase_job import PurchaseJob as PurchaseJobRecord
from app.services import purchase_manager, runtime_config
from app.services.audit import log_event
from app.services.lease import worker_id

logger = logging.getLogger(__name__)


def scheduled_at(session_time: str | None) -> datetime | None:
    """把场次时间换算成「允许开抢」的 UTC 时间（提前 lead 秒）。

    以此作为队列的 not_before：抢购 worker 不会提前几小时领取任务、
    更不会在场次开始前长时间占着浏览器与并发槽位。
    """
    if not session_time:
        return None
    try:
        target = datetime.strptime(session_time, "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return None
    tz = local_tz()
    target_local = target.replace(tzinfo=tz)
    ready = target_local - timedelta(
        seconds=max(0, settings.purchase_start_lead_seconds)
    )
    return ready.astimezone(UTC).replace(tzinfo=None)


def scheduled_at_text(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (
        value.replace(tzinfo=UTC)
        .astimezone(local_tz())
        .strftime("%Y-%m-%d %H:%M:%S")
    )


async def enqueue(
    card_key: str,
    session_time: str | None,
    region: str | None,
    proxy_url: str | None,
) -> PurchaseJobRecord:
    not_before = scheduled_at(session_time)
    async with SessionLocal() as db:
        existing = (
            await db.execute(
                select(PurchaseJobRecord)
                .where(PurchaseJobRecord.active_key == card_key)
                .limit(1)
            )
        ).scalars().first()
        if existing is not None:
            # 排队中的任务随卡密最新场次/地域刷新，避免执行旧参数
            if existing.status == "queued":
                existing.session_time = session_time
                existing.region = region
                existing.proxy_url = proxy_url
                existing.not_before = not_before
                existing.message = "排队中"
                await db.commit()
                await db.refresh(existing)
            return existing

        record = PurchaseJobRecord(
            card_key=card_key,
            active_key=card_key,
            status="queued",
            session_time=session_time,
            region=region,
            proxy_url=proxy_url,
            not_before=not_before,
            message="排队中",
        )
        db.add(record)
        try:
            await db.commit()
        except IntegrityError:
            # 并发入队由 active_key 唯一索引收敛到同一条活动任务。
            await db.rollback()
            existing = (
                await db.execute(
                    select(PurchaseJobRecord)
                    .where(PurchaseJobRecord.active_key == card_key)
                    .limit(1)
                )
            ).scalars().first()
            if existing is None:
                raise
            return existing
        await db.refresh(record)
        await log_event(
            "purchase",
            "purchase_queued",
            f"抢购任务入队，场次 {session_time}",
            key=card_key,
            detail={
                "job_id": record.id,
                "proxy": bool(proxy_url),
                "ready_at": scheduled_at_text(not_before),
            },
        )
        return record


async def refresh_queued(
    card_key: str,
    session_time: str | None,
    region: str | None,
    proxy_url: str | None,
) -> None:
    """只更新「已排队」任务，不新建；用于地域/参数变化后同步。

    注意：**不要**在这里重算 `not_before` / `session_time`。分批之后这两个字段
    代表「你在第几场第几批」，由 `assign_batches()` 统一维护；如果这里按卡密
    自己的场次重写，客户改一次地域就会把队尾的卡密顶到下一场的最前面，
    破坏「每场只抢 5 张、按入队顺序」的语义（还可能提前开打）。
    """
    async with SessionLocal() as db:
        record = (
            await db.execute(
                select(PurchaseJobRecord)
                .where(
                    PurchaseJobRecord.card_key == card_key,
                    PurchaseJobRecord.status == "queued",
                )
                .order_by(PurchaseJobRecord.id.desc())
                .limit(1)
            )
        ).scalars().first()
        if record is None:
            return
        record.region = region
        record.proxy_url = proxy_url
        if record.batch_session is None:
            # 还没排批的任务才用调用方的场次兜底
            record.session_time = session_time
            record.not_before = scheduled_at(session_time)
        record.message = "排队中"
        await db.commit()

    # 让新参数尽快反映到批次排布上（幂等操作）
    try:
        await assign_batches()
    except Exception:  # noqa: BLE001 - 排批失败不影响参数更新
        logger.warning("参数更新后重排批次失败，等下一个 tick", exc_info=True)


async def cancel_queued(card_key: str, reason: str = "任务已取消") -> None:
    async with SessionLocal() as db:
        await db.execute(
            update(PurchaseJobRecord)
            .where(
                PurchaseJobRecord.card_key == card_key,
                PurchaseJobRecord.status == "queued",
            )
            .values(
                status="failed",
                message=reason,
                last_error=reason,
                active_key=None,
                lease_token=None,
                finished_at=utcnow(),
            )
        )
        await db.commit()


async def has_pending(within_seconds: int = 120) -> bool:
    """是否有任务马上要开抢（用于避免此时重启代理/sing-box）。"""
    deadline = utcnow() + timedelta(seconds=within_seconds)
    async with SessionLocal() as db:
        count = (
            await db.execute(
                select(func.count())
                .select_from(PurchaseJobRecord)
                .where(
                    PurchaseJobRecord.status.in_(["queued", "running"]),
                    or_(
                        PurchaseJobRecord.not_before.is_(None),
                        PurchaseJobRecord.not_before <= deadline,
                    ),
                )
            )
        ).scalar_one()
    return count > 0


async def latest_for_key(card_key: str) -> PurchaseJobRecord | None:
    async with SessionLocal() as db:
        return (
            await db.execute(
                select(PurchaseJobRecord)
                .where(PurchaseJobRecord.card_key == card_key)
                .order_by(PurchaseJobRecord.id.desc())
                .limit(1)
            )
        ).scalars().first()


# ------------------------- 排队分批（每场 N 张） -------------------------


def batch_size() -> int:
    """每批（每场次）执行多少张卡密。"""
    return max(1, int(settings.purchase_batch_size))


def batches_per_session() -> int:
    return max(1, int(settings.purchase_batches_per_session))


def session_capacity() -> int:
    """单个场次能执行多少张（= 每批张数 × 每场波数）。"""
    return batch_size() * batches_per_session()


def upcoming_sessions(count: int = 8, now: datetime | None = None) -> list[str]:
    """从现在起连续的场次时间串（含宽限期内的当前场）。

    与 `tencent.find_nearest_session` 保持同一套场次来源（SECKILL_TIMES），
    避免「排队排进一个根本不存在的场次」。
    """
    from app.services.tencent import SECKILL_TIMES

    base = now or now_local()
    grace = timedelta(minutes=max(0, settings.session_grace_minutes))
    out: list[str] = []
    day = base.date()
    # 每天 len(SECKILL_TIMES) 场，多翻两天足够覆盖 count
    for _ in range(max(2, count // max(1, len(SECKILL_TIMES)) + 2)):
        for time_text in SECKILL_TIMES:
            candidate = datetime.strptime(f"{day} {time_text}", "%Y-%m-%d %H:%M")
            if candidate >= base - grace:
                out.append(candidate.strftime("%Y-%m-%d %H:%M"))
        if len(out) >= count:
            break
        day = day + timedelta(days=1)
    return out[:count]


def batch_ready_at(session_text: str, batch_no: int) -> datetime | None:
    """某个场次第 batch_no 批的「允许开抢」UTC 时间。"""
    ready = scheduled_at(session_text)
    if ready is None:
        return None
    gap = max(0, int(settings.purchase_batch_wave_gap_seconds))
    if gap and batch_no > 1:
        ready = ready + timedelta(seconds=(batch_no - 1) * gap)
    return ready


async def assign_batches(now: datetime | None = None) -> dict[str, int]:
    """把排队中的任务按「每场 N 张」排进未来场次（幂等 + 自愈）。

    规则完全由 `created_at` 顺序决定，重复调用结果不变：

    - 第 i 张排队卡密（0 基）落在 slot = i // batch_size；
      场次 = sessions[slot // batches_per_session]，批次号 = slot % batches + 1；
    - `not_before` = 该场次开抢准备时刻 + (批次号-1) × wave_gap；
    - 场次只取「当前仍可抢」的名单，所以被排进**已过期场次**的任务会被自动
      改排到未来场次 —— 进程停机/错过 T0 都能自愈，不会变成一条无用的 failed。

    为什么幂等很重要：调度器每个 tick 都会调用它，多进程部署时两个进程同时
    调用也必须得到同一结果，否则同一张卡会在两个批次里被执行两次。
    """
    size = batch_size()
    waves = batches_per_session()
    base_now = now or now_local()

    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(PurchaseJobRecord)
                .where(PurchaseJobRecord.status == "queued")
                .order_by(
                    PurchaseJobRecord.created_at.asc(),
                    PurchaseJobRecord.id.asc(),
                )
            )
        ).scalars().all()
        if not rows:
            return {"queued": 0, "updated": 0, "sessions": 0}

        needed_slots = (len(rows) + size - 1) // size
        needed_sessions = (needed_slots + waves - 1) // waves
        # 多要一个场次：排不下的保持「排队中」，等下一轮 tick 顺延
        look_ahead = max(
            int(settings.purchase_queue_sessions_ahead),
            needed_sessions + 1,
        )
        sessions = upcoming_sessions(count=look_ahead, now=base_now)

        updated = 0
        used: set[str] = set()
        for index, row in enumerate(rows):
            slot = index // size
            session_index = slot // waves
            batch_no = slot % waves + 1
            session_text = (
                sessions[session_index] if session_index < len(sessions) else None
            )

            if session_text is None:
                # 场次名额不够用：保持排队，但**必须给一个远期 not_before**，
                # 不能留 NULL —— 否则 worker 会立刻领走，在窗口外白打一轮。
                far_future = utcnow() + timedelta(days=1)
                if row.not_before is None or row.not_before < far_future:
                    row.not_before = far_future
                    row.batch_session = None
                    row.batch_no = None
                    row.message = "排队中（等待后续场次）"
                    updated += 1
                continue

            ready = batch_ready_at(session_text, batch_no)
            if (
                row.batch_session != session_text
                or row.batch_no != batch_no
                or row.not_before != ready
                or row.session_time != session_text
            ):
                row.session_time = session_text
                row.batch_session = session_text
                row.batch_no = batch_no
                row.not_before = ready
                row.message = "排队中"
                updated += 1
            used.add(session_text)

        await db.commit()

    if updated:
        logger.info(
            "排队分批：%s 张排队卡密，%s 张被重排，占用 %s 个场次（每场 %s 张）",
            len(rows),
            updated,
            len(used),
            size,
        )
    return {"queued": len(rows), "updated": updated, "sessions": len(used)}


async def queue_snapshot(card_key: str) -> dict | None:
    """公开接口用的排队快照：自己在第几场、第几批、本批第几位、前面还有几张。"""
    async with SessionLocal() as db:
        job = (
            await db.execute(
                select(PurchaseJobRecord)
                .where(
                    PurchaseJobRecord.card_key == card_key,
                    PurchaseJobRecord.status.in_(["queued", "running"]),
                )
                .order_by(PurchaseJobRecord.id.desc())
                .limit(1)
            )
        ).scalars().first()
        if job is None:
            return None

        size = batch_size()
        # 「前面还有几张」= 同队列里 created_at 更早、且仍在排队的任务数
        ahead = (
            await db.execute(
                select(func.count())
                .select_from(PurchaseJobRecord)
                .where(
                    PurchaseJobRecord.status == "queued",
                    or_(
                        PurchaseJobRecord.created_at < job.created_at,
                        (PurchaseJobRecord.created_at == job.created_at)
                        & (PurchaseJobRecord.id < job.id),
                    ),
                )
            )
        ).scalar_one()

        position = int(ahead) + (1 if job.status == "queued" else 0)
        in_batch = (int(ahead) % size) + 1 if job.status == "queued" else None
        return {
            "job_id": job.id,
            "status": job.status,
            "batch_no": job.batch_no,
            "batch_size": size,
            "batch_session": job.batch_session,
            "queue_position": position,
            "queue_ahead": int(ahead),
            "in_batch_position": in_batch,
            "scheduled_for": scheduled_at_text(job.not_before),
            "message": job.message,
        }


async def claim(worker: str, limit: int) -> list[PurchaseJobRecord]:
    """原子领取可执行任务。

    用**单条** `UPDATE ... WHERE id IN (SELECT ... ORDER BY created_at LIMIT n)`
    完成领取，而不是「先 SELECT 再逐行 UPDATE」：

    - 条件里带 `status='queued'`，两个 worker 并发时由数据库收敛，永不重复领取；
    - 不再依赖驱动「只读语句自动提交」的行为，换驱动（Postgres/asyncpg）或调整
      隔离级别都不会退化成读快照升级失败（SQLITE_BUSY_SNAPSHOT）；
    - 领取只发生一次写事务，不会出现「领了几个、剩下的下轮再说」；
    - lease_token 本地生成后一次写入，省掉原来每行一次额外的 SELECT（每任务 2 次往返）。
    """
    if limit <= 0:
        return []
    now = utcnow()
    lease_token = secrets.token_hex(16)
    candidates = (
        select(PurchaseJobRecord.id)
        .where(
            PurchaseJobRecord.status == "queued",
            or_(
                PurchaseJobRecord.not_before.is_(None),
                PurchaseJobRecord.not_before <= now,
            ),
        )
        .order_by(
            PurchaseJobRecord.created_at.asc(),
            PurchaseJobRecord.id.asc(),
        )
        .limit(limit)
    )
    async with SessionLocal() as db:
        await db.execute(
            update(PurchaseJobRecord)
            .where(PurchaseJobRecord.id.in_(candidates))
            .values(
                status="running",
                worker_id=worker,
                lease_token=lease_token,
                started_at=now,
                # 领取即打第一次心跳：否则「刚开始跑」的任务在 recover_stale 眼里
                # 与「僵死任务」无法区分（heartbeat_at 为空）
                heartbeat_at=now,
                message="执行中",
            )
        )
        claimed = (
            await db.execute(
                select(PurchaseJobRecord)
                .where(
                    PurchaseJobRecord.lease_token == lease_token,
                    PurchaseJobRecord.worker_id == worker,
                    PurchaseJobRecord.status == "running",
                )
                .order_by(
                    PurchaseJobRecord.created_at.asc(),
                    PurchaseJobRecord.id.asc(),
                )
            )
        ).scalars().all()
        await db.commit()
    for row in claimed:
        logger.info(
            "任务领取 job=%s key=%s worker=%s session=%s",
            row.id,
            row.card_key,
            worker,
            row.session_time,
        )
    return list(claimed)


async def finish(
    job_id: int,
    status: str,
    message: str,
    order_status: str | None = None,
    order_no: str | None = None,
    big_deal_no: str | None = None,
    last_error: str | None = None,
    lease_token: str | None = None,
) -> None:
    async with SessionLocal() as db:
        conditions = [PurchaseJobRecord.id == job_id]
        if lease_token is not None:
            conditions.extend(
                [
                    PurchaseJobRecord.lease_token == lease_token,
                    PurchaseJobRecord.status == "running",
                ]
            )
        result = await db.execute(
            update(PurchaseJobRecord)
            .where(*conditions)
            .values(
                status=status,
                message=message,
                order_status=order_status,
                order_no=order_no,
                big_deal_no=big_deal_no,
                last_error=last_error,
                active_key=(
                    None
                    if status in {"success", "failed"}
                    else PurchaseJobRecord.active_key
                ),
                lease_token=(
                    None
                    if status in {"success", "failed"}
                    else PurchaseJobRecord.lease_token
                ),
                finished_at=utcnow() if status in {"success", "failed"} else None,
            )
        )
        await db.commit()
    if result.rowcount != 1:
        logger.info("忽略过期 worker 写回 job=%s token=%s", job_id, lease_token)
        return
    logger.info(
        "任务完成 job=%s status=%s order_status=%s order_no=%s err=%s",
        job_id,
        status,
        order_status,
        order_no,
        last_error,
    )


async def release(job_id: int, lease_token: str | None = None) -> bool:
    """把「已领取但没跑完」的任务还回队列（worker 关停时用）。

    与 finish 的区别：这里把 lease/worker/started_at 一起清掉，等价于
    recover_stale 的回收结果，但立即生效、不必等回收阈值。
    只匹配仍为 running 的行：任务已写下终态时不会被覆盖。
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
            .values(
                status="queued",
                worker_id=None,
                lease_token=None,
                started_at=None,
                message="排队中",
            )
        )
        await db.commit()
    return (result.rowcount or 0) == 1


def worst_case_runtime_seconds() -> int:
    """一个合法任务从被领走到结束的最长耗时估算（用于回收阈值兜底）。"""
    return (
        max(0, settings.purchase_start_lead_seconds)
        + max(0, settings.purchase_prepare_seconds)
        + max(0, settings.purchase_window_seconds)
        + max(1, settings.seckill_duration)
        + 120
    )


def stale_threshold_seconds(max_age_seconds: int | None = None) -> int:
    """running 任务的回收阈值（秒）。

    默认 900s，但必须覆盖「一次完整抢购」的合法耗时，否则把还在等开抢的任务
    当成卡死回收掉（原来硬编码 900s，与 lead / prepare / window 配置无关）。
    """
    base = 900 if max_age_seconds is None else max(1, int(max_age_seconds))
    return max(base, worst_case_runtime_seconds())


def heartbeat_stale_seconds() -> int:
    """多久没心跳就认为执行进程已死（跨进程 liveness 的判定窗口）。"""
    interval = max(1.0, float(settings.purchase_heartbeat_interval_seconds))
    factor = max(2, int(settings.purchase_heartbeat_stale_factor))
    return int(interval * factor)


async def recover_stale(
    max_age_seconds: int | None = None,
    protect_ids: set[int] | None = None,
) -> int:
    """回收「进程已死但状态还停在 running」的任务；返回回收条数。

    判定分两条路，缺一不可：

    1. **有心跳**（新任务）：`heartbeat_at` 超过 `interval × factor` 没更新 →
       执行进程确实死了，立刻回收，不必等 900s（原来只能靠 started_at，一次
       进程崩溃就要占着名额等 15 分钟）。
    2. **没心跳**（升级前的老任务）：退回 `started_at` + 最坏耗时阈值。

    `protect_ids` 是**本进程正在执行**的 job id，永不回收：内存里还有协程在跑，
    改回 queued 就会被别的 worker 再领一次 → 同一卡密重复下单。

    排队任务的「场次已过」不再判失败：分批（assign_batches）会在下一个 tick
    把它们顺延到未来的场次，停机/错过 T0 都不丢单。
    """
    threshold = utcnow() - timedelta(seconds=stale_threshold_seconds(max_age_seconds))
    heartbeat_threshold = utcnow() - timedelta(seconds=heartbeat_stale_seconds())
    protected = set(protect_ids or ())
    recovered = 0
    async with SessionLocal() as db:
        heartbeat_ids = (
            await db.execute(
                select(PurchaseJobRecord.id).where(
                    PurchaseJobRecord.status == "running",
                    PurchaseJobRecord.heartbeat_at.is_not(None),
                    PurchaseJobRecord.heartbeat_at < heartbeat_threshold,
                )
            )
        ).scalars().all()
        legacy_ids = (
            await db.execute(
                select(PurchaseJobRecord.id).where(
                    PurchaseJobRecord.status == "running",
                    PurchaseJobRecord.heartbeat_at.is_(None),
                    PurchaseJobRecord.started_at.is_not(None),
                    PurchaseJobRecord.started_at < threshold,
                )
            )
        ).scalars().all()
        stale_ids = [
            job_id
            for job_id in [*heartbeat_ids, *legacy_ids]
            if job_id not in protected
        ]
        for start in range(0, len(stale_ids), 200):
            chunk = stale_ids[start : start + 200]
            result = await db.execute(
                update(PurchaseJobRecord)
                .where(
                    PurchaseJobRecord.id.in_(chunk),
                    PurchaseJobRecord.status == "running",
                )
                .values(
                    status="queued",
                    worker_id=None,
                    lease_token=None,
                    started_at=None,
                    heartbeat_at=None,
                    message="排队中",
                )
            )
            recovered += result.rowcount or 0
        # 只有「没有分批信息」的历史任务才按场次判失败；分批任务交给
        # assign_batches 顺延，避免把本可以下一场执行的卡密直接判死。
        grace_seconds = max(
            settings.purchase_window_seconds,
            settings.purchase_late_start_grace_seconds,
        )
        ended = (now_local() - timedelta(seconds=grace_seconds)).strftime(
            "%Y-%m-%d %H:%M"
        )
        await db.execute(
            update(PurchaseJobRecord)
            .where(
                PurchaseJobRecord.status == "queued",
                PurchaseJobRecord.batch_session.is_(None),
                PurchaseJobRecord.session_time.is_not(None),
                PurchaseJobRecord.session_time < ended,
            )
            .values(
                status="failed",
                message="场次已结束，任务未执行",
                last_error="场次已结束",
                active_key=None,
                lease_token=None,
                finished_at=utcnow(),
            )
        )
        await db.commit()
    if recovered:
        logger.warning("回收 %s 个卡在 running 的抢购任务", recovered)
    return recovered


def concurrent_capacity() -> int:
    """当前允许多少个账号同时抢。

    HTTP 通道只是 httpx 请求，几乎不吃内存；浏览器通道每个任务要一个
    浏览器上下文（实测约 860MB），小内存机器必须用更低的上限兜底。
    """
    limit = max(1, settings.purchase_max_concurrency)
    if not runtime_config.purchase_http_first():
        limit = min(limit, max(1, settings.purchase_browser_max_concurrency))
    return limit


class PurchaseWorker:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._running: set[asyncio.Task] = set()
        self._running_by_key: dict[str, tuple[asyncio.Task, PurchaseJobRecord]] = {}
        # 本进程正在执行的 job id：recover_stale 必须放过它们，否则会被重复领取
        self._active_job_ids: set[int] = set()

    async def start(self) -> None:
        if not settings.purchase_worker_enabled:
            logger.info("抢购 worker 已关闭")
            return
        if self._task is not None and not self._task.done():
            # 幂等：重复 start()（重复 lifespan / reload）不能再起第二个轮询，
            # 否则两个轮询各自按 len(self._running) 算容量 → 实际并发翻倍（浏览器 OOM）。
            logger.info("抢购 worker 已在运行，忽略重复启动")
            return
        await recover_stale(protect_ids=self._active_job_ids)
        self._task = asyncio.create_task(self._run(), name="purchase-worker")
        self._task.add_done_callback(self._on_loop_exit)
        logger.info("抢购 worker 已启动: %s", worker_id())

    def _on_loop_exit(self, task: asyncio.Task) -> None:
        """轮询协程意外退出必须留痕，不能让 worker 静默死掉。"""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "抢购 worker 轮询协程异常退出，队列将不再被消费", exc_info=exc
            )

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        pending = list(self._running)
        claimed = [record for _task, record in self._running_by_key.values()]
        for item in pending:
            item.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        # 被取消但可能还没来得及跑起来的任务（协程未进入 → 自己的 finally 不会执行），
        # 库里仍是 running。立即还回队列，不必等 recover_stale：
        # 否则该卡密会被 enqueue 的 active_key 去重一直挡到回收阈值。
        # release 只匹配「仍为 running 且 lease 一致」的行，不会覆盖任务已写下的终态。
        for record in claimed:
            if not record.lease_token:
                continue
            try:
                await release(record.id, record.lease_token)
            except Exception:  # noqa: BLE001 - 关停阶段尽力而为
                logger.exception("关停时释放任务失败 job=%s", record.id)
        self._running.clear()
        self._running_by_key.clear()
        self._active_job_ids.clear()

    async def cancel_key(self, card_key: str, reason: str = "任务已取消") -> None:
        """取消某个卡密的任务。

        顺序很关键：**先让执行协程真正停下来，再落终态**。
        原来先改库（failed + 清 active_key）再取消，取消期间进程还在发请求，
        而 active_key 已释放 → 客户立刻重排就会同一账号重复下单。
        """
        running = self._running_by_key.get(card_key)
        if running is not None:
            task, record = running
            current_loop = asyncio.get_running_loop()
            task_loop = task.get_loop()
            if task_loop is current_loop:
                task.cancel()
                try:
                    await asyncio.wait_for(
                        asyncio.gather(task, return_exceptions=True), timeout=15.0
                    )
                except TimeoutError:
                    logger.warning("取消任务超时，强制落终态 key=%s", card_key)
            elif task_loop.is_running():
                task_loop.call_soon_threadsafe(task.cancel)
            async with SessionLocal() as db:
                # 只覆盖这一条任务自己写下的非成功终态：绝不碰 success，
                # 也不按 card_key 批量改（避免误伤同卡密新排的任务）。
                await db.execute(
                    update(PurchaseJobRecord)
                    .where(
                        PurchaseJobRecord.id == record.id,
                        PurchaseJobRecord.status.in_(["failed", "running"]),
                    )
                    .values(
                        status="failed",
                        message=reason,
                        order_status="失败",
                        last_error=reason,
                        active_key=None,
                        lease_token=None,
                        finished_at=utcnow(),
                    )
                )
                await db.commit()
            return

        # 没有正在执行的任务：可能还停在 queued
        async with SessionLocal() as db:
            await db.execute(
                update(PurchaseJobRecord)
                .where(
                    PurchaseJobRecord.card_key == card_key,
                    PurchaseJobRecord.status == "queued",
                )
                .values(
                    status="failed",
                    message=reason,
                    order_status="失败",
                    last_error=reason,
                    active_key=None,
                    lease_token=None,
                    finished_at=utcnow(),
                )
            )
            await db.commit()

    def _forget(self, card_key: str, job_id: int, task: asyncio.Task) -> None:
        """任务结束：只清理属于自己的登记。

        原来无条件 pop(card_key)，同一卡密前后两个任务并存时会把**新任务**的
        映射删掉，导致之后 cancel_key 取不到 task（只改库、进程继续打请求）。
        """
        self._running.discard(task)
        self._active_job_ids.discard(job_id)
        current = self._running_by_key.get(card_key)
        if current is not None and current[0] is task:
            self._running_by_key.pop(card_key, None)

    async def _run(self) -> None:
        last_recover = time.monotonic()
        backoff = 0.0
        interval = max(0.5, settings.purchase_worker_poll_seconds)
        while True:
            try:
                # 定期回收卡死的 running 任务：只在启动时跑一次的话，
                # 某个任务一旦卡在 running，对应的卡密会被 enqueue 去重逻辑
                # 永久挡住（点「立即抢单」永远显示「执行中」）。
                if time.monotonic() - last_recover > 120:
                    last_recover = time.monotonic()
                    await recover_stale(protect_ids=self._active_job_ids)
                capacity = concurrent_capacity() - len(self._running)
                if capacity > 0:
                    jobs = await claim(
                        worker_id(),
                        min(capacity, settings.purchase_queue_batch_size),
                    )
                    for record in jobs:
                        task = asyncio.create_task(
                            self._execute(record), name=f"purchase-{record.id}"
                        )
                        self._running.add(task)
                        self._active_job_ids.add(record.id)
                        self._running_by_key[record.card_key] = (task, record)
                        task.add_done_callback(
                            functools.partial(
                                self._forget, record.card_key, record.id
                            )
                        )
                backoff = 0.0
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                # DB 故障时不能 1Hz 刷日志/冲击数据库：指数退避，成功一次即复位
                backoff = min(30.0, interval if backoff == 0 else backoff * 2)
                logger.exception(
                    "抢购 worker 轮询异常（%.0fs 后重试）",
                    backoff,
                )
            await asyncio.sleep(backoff if backoff else interval)

    async def _execute(self, record: PurchaseJobRecord) -> None:
        try:
            await purchase_manager.execute_db_job(record)
        except asyncio.CancelledError:
            await finish(
                record.id,
                "failed",
                "worker 已停止",
                order_status="失败",
                last_error="worker 已停止",
                lease_token=record.lease_token,
            )
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("抢购任务执行失败: %s", record.id)
            await finish(
                record.id,
                "failed",
                f"任务异常: {exc}",
                order_status="失败",
                last_error=str(exc),
                lease_token=record.lease_token,
            )


worker = PurchaseWorker()
