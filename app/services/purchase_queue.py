"""数据库抢购任务队列与多 worker 执行器。"""

import asyncio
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
    """只更新「已排队」任务，不新建；用于地域/参数变化后同步。"""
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
        record.session_time = session_time
        record.region = region
        record.proxy_url = proxy_url
        record.not_before = scheduled_at(session_time)
        record.message = "排队中"
        await db.commit()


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
    now = utcnow()
    deadline = now + timedelta(seconds=within_seconds)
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


async def claim(worker: str, limit: int) -> list[PurchaseJobRecord]:
    if limit <= 0:
        return []
    now = utcnow()
    claimed: list[PurchaseJobRecord] = []
    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(PurchaseJobRecord)
                .where(
                    PurchaseJobRecord.status == "queued",
                    or_(
                        PurchaseJobRecord.not_before.is_(None),
                        PurchaseJobRecord.not_before <= now,
                    ),
                )
                .order_by(PurchaseJobRecord.created_at.asc())
                .limit(limit)
            )
        ).scalars().all()
        for row in rows:
            result = await db.execute(
                update(PurchaseJobRecord)
                .where(
                    PurchaseJobRecord.id == row.id,
                    PurchaseJobRecord.status == "queued",
                )
                .values(
                    status="running",
                    worker_id=worker,
                    lease_token=secrets.token_hex(16),
                    started_at=utcnow(),
                    message="执行中",
                )
            )
            if result.rowcount == 1:
                row.status = "running"
                row.worker_id = worker
                row.lease_token = (
                    await db.execute(
                        select(PurchaseJobRecord.lease_token).where(
                            PurchaseJobRecord.id == row.id
                        )
                    )
                ).scalar_one()
                row.started_at = utcnow()
                claimed.append(row)
                logger.info(
                    "任务领取 job=%s key=%s worker=%s session=%s",
                    row.id,
                    row.card_key,
                    worker,
                    row.session_time,
                )
        await db.commit()
    return claimed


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


async def recover_stale(max_age_seconds: int = 900) -> None:
    threshold = utcnow() - timedelta(seconds=max_age_seconds)
    async with SessionLocal() as db:
        await db.execute(
            update(PurchaseJobRecord)
            .where(
                PurchaseJobRecord.status == "running",
                PurchaseJobRecord.started_at < threshold,
            )
            .values(
                status="queued",
                worker_id=None,
                lease_token=None,
                started_at=None,
            )
        )
        # 场次已经结束的排队任务不再执行，避免开机后对着过期场次空跑
        ended = (
            now_local()
            - timedelta(seconds=settings.purchase_window_seconds)
        ).strftime("%Y-%m-%d %H:%M")
        await db.execute(
            update(PurchaseJobRecord)
            .where(
                PurchaseJobRecord.status == "queued",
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

    async def start(self) -> None:
        if not settings.purchase_worker_enabled:
            logger.info("抢购 worker 已关闭")
            return
        await recover_stale()
        self._task = asyncio.create_task(self._run())
        logger.info("抢购 worker 已启动: %s", worker_id())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        for task in list(self._running):
            task.cancel()
        if self._running:
            await asyncio.gather(*self._running, return_exceptions=True)


    async def cancel_key(self, card_key: str, reason: str = "任务已取消") -> None:
        async with SessionLocal() as db:
            await db.execute(
                update(PurchaseJobRecord)
                .where(
                    PurchaseJobRecord.card_key == card_key,
                    PurchaseJobRecord.status == "running",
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
        running = self._running_by_key.get(card_key)
        if running is not None:
            task, _record = running
            current_loop = asyncio.get_running_loop()
            task_loop = task.get_loop()
            if task_loop is current_loop:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            elif task_loop.is_running():
                task_loop.call_soon_threadsafe(task.cancel)

    async def _run(self) -> None:
        last_recover = time.monotonic()
        while True:
            try:
                # 定期回收卡死的 running 任务：只在启动时跑一次的话，
                # 某个任务一旦卡在 running，对应的卡密会被 enqueue 去重逻辑
                # 永久挡住（点「立即抢单」永远显示「执行中」）。
                if time.monotonic() - last_recover > 120:
                    last_recover = time.monotonic()
                    await recover_stale()
                capacity = concurrent_capacity() - len(self._running)
                if capacity > 0:
                    jobs = await claim(
                        worker_id(),
                        min(capacity, settings.purchase_queue_batch_size),
                    )
                    for record in jobs:
                        task = asyncio.create_task(self._execute(record))
                        self._running.add(task)
                        self._running_by_key[record.card_key] = (task, record)
                        task.add_done_callback(self._running.discard)
                        task.add_done_callback(
                            lambda _task, key=record.card_key: self._running_by_key.pop(
                                key, None
                            )
                        )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("抢购 worker 轮询异常")
            await asyncio.sleep(max(0.5, settings.purchase_worker_poll_seconds))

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
