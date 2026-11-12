"""自动抢购调度器。

按固定间隔扫描数据库，把「待完成 + 登录正常 + 已到抢购窗口」的卡密
写入 purchase_jobs 队列（带 not_before），由 Purchase Worker 到点执行。
调度与执行解耦，worker 不会为等待场次而占用浏览器。
"""

import asyncio
import logging
import time
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select, update

from app.core.config import settings
from app.core.timeutil import now_local
from app.db.session import SessionLocal
from app.models.card_key import CardKey, utcnow
from app.models.purchase_job import PurchaseJob as PurchaseJobRecord
from app.services import lease, login_manager, purchase_manager, purchase_queue
from app.services.audit import log_event
from app.services.proxy.pool import pool as proxy_pool
from app.services.tencent import find_nearest_session
from app.services.time_sync import sync_time_offset

logger = logging.getLogger(__name__)


class PurchaseScheduler:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._offset_ms = 0
        self._last_sync = 0.0
        self._last_order_check = 0.0
        self._last_repair = 0.0

    async def start(self) -> None:
        if not settings.scheduler_enabled:
            logger.info("自动抢购调度器已关闭")
            return
        self._task = asyncio.create_task(self._run())
        logger.info(
            "自动抢购调度器已启动（间隔 %ss，提前 %ss）",
            settings.scheduler_interval_seconds,
            settings.purchase_start_lead_seconds,
        )

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        self._task = None
        await lease.release("scheduler")

    async def _run(self) -> None:
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("调度器执行异常")
            await asyncio.sleep(max(1, settings.scheduler_interval_seconds))

    async def _refresh_offset(self) -> None:
        now = time.monotonic()
        if now - self._last_sync < settings.time_sync_interval_seconds:
            return
        self._offset_ms = await sync_time_offset(samples=3)
        self._last_sync = now

    async def _maybe_refresh_proxy(self, db, now: datetime) -> None:
        if not settings.proxy_enabled:
            return
        if purchase_manager.has_running_jobs() or login_manager.has_active_sessions():
            return
        if await purchase_queue.has_pending(within_seconds=120):
            return
        if not proxy_pool.needs_refresh(
            settings.proxy_refresh_before_seconds
        ):
            return

        horizon = (
            now + timedelta(seconds=settings.proxy_refresh_before_seconds)
        ).strftime("%Y-%m-%d %H:%M")
        current = now.strftime("%Y-%m-%d %H:%M")
        upcoming = (
            await db.execute(
                select(func.count())
                .select_from(CardKey)
                .where(
                    CardKey.order_status == "待完成",
                    CardKey.session_time.is_not(None),
                    CardKey.session_time >= current,
                    CardKey.session_time <= horizon,
                )
            )
        ).scalar_one()
        if upcoming:
            # 一次完整刷新要依次体检几十个候选节点（实测 2~3 分钟），
            # 期间会重启 sing-box 把所有槽位连接打断。如果它跨过开售时刻，
            # 等于我们自己把出口搞挂了——所以必须要求「刷新能赶在开抢前收工」。
            soonest = await self._soonest_session(db, now)
            budget = max(0, settings.proxy_refresh_start_guard_seconds)
            if soonest is not None and (
                soonest - now
            ).total_seconds() < budget:
                logger.info(
                    "距最近场次仅 %.0fs，跳过本轮代理池刷新（需预留 %ss）",
                    (soonest - now).total_seconds(),
                    budget,
                )
                return
            logger.info("开抢前刷新代理池，即将开始场次 %s 个", upcoming)
            proxy_pool.start_refresh()

    async def _maybe_repair_proxy(self, db, now: datetime) -> None:
        """临近开抢时把不通的槽位换掉。

        与 refresh 不同：只动 Clash selector，不重启 sing-box，不会断流，
        所以可以放到开抢前几分钟做——正好把「体检报告说健康、实际出不去」
        的那批槽位救回来。
        """
        if not settings.proxy_enabled:
            return
        if purchase_manager.has_running_jobs() or login_manager.has_active_sessions():
            return
        if not proxy_pool.last_refresh_monotonic:
            return
        soonest = await self._soonest_session(db, now)
        if soonest is None:
            return
        remaining = (soonest - now).total_seconds()
        window = max(0, settings.proxy_repair_window_seconds)
        if window <= 0 or not (0 <= remaining <= window):
            return
        if time.monotonic() - self._last_repair < window:
            return
        self._last_repair = time.monotonic()
        try:
            result = await proxy_pool.repair_slots()
        except Exception:  # noqa: BLE001 - 修复失败不该阻断抢购
            logger.exception("开抢前槽位修复失败")
            return
        logger.info(
            "开抢前槽位修复：可用 %s/%s（换掉 %s 个）",
            result.get("alive"),
            result.get("total"),
            result.get("repaired"),
        )

    async def _soonest_session(self, db, now: datetime) -> datetime | None:
        rows = (
            await db.execute(
                select(CardKey.session_time)
                .where(
                    CardKey.order_status == "待完成",
                    CardKey.session_time.is_not(None),
                )
                .distinct()
            )
        ).scalars().all()
        candidates: list[datetime] = []
        for value in rows:
            try:
                dt = datetime.strptime(value, "%Y-%m-%d %H:%M")
            except (TypeError, ValueError):
                continue
            if dt >= now - timedelta(seconds=60):
                candidates.append(dt)
        return min(candidates) if candidates else None

    async def _expire_unpaid_orders(self) -> None:
        """待支付超过保留时长后释放卡密，避免永久占位。"""
        timeout = settings.order_pay_timeout_seconds
        if timeout <= 0:
            return
        now = time.monotonic()
        if (
            now - self._last_order_check
            < settings.order_expire_check_interval_seconds
        ):
            return
        self._last_order_check = now
        cutoff = utcnow() - timedelta(seconds=timeout)
        async with SessionLocal() as db:
            result = await db.execute(
                update(CardKey)
                .where(
                    CardKey.order_status == "待支付",
                    CardKey.order_paid_at.is_(None),
                    CardKey.order_created_at.is_not(None),
                    CardKey.order_created_at < cutoff,
                )
                .values(
                    order_status="失败",
                    order_no=None,
                    big_deal_no=None,
                    order_created_at=None,
                    last_error="支付超时，订单已释放",
                    purchase_started_at=None,
                    updated_at=utcnow(),
                )
            )
            await db.commit()
        if result.rowcount:
            await log_event(
                "purchase",
                "order_expired",
                f"释放 {result.rowcount} 个支付超时的卡密",
                level="warning",
            )

    async def _tick(self) -> None:
        if not await lease.acquire(
            "scheduler", ttl_seconds=settings.lease_ttl_seconds
        ):
            return
        await self._expire_unpaid_orders()
        await self._refresh_offset()
        now = now_local() + timedelta(milliseconds=self._offset_ms)
        lead = timedelta(seconds=settings.purchase_start_lead_seconds)

        async with SessionLocal() as db:
            await self._maybe_refresh_proxy(db, now)
            await self._maybe_repair_proxy(db, now)
            cards = (
                await db.execute(
                    select(CardKey).where(
                        CardKey.key_status == "已使用",
                        CardKey.order_status == "待完成",
                        CardKey.login_status == 1,
                        CardKey.login_state.is_not(None),
                        CardKey.session_time.is_not(None),
                        # 占位超过一个抢购窗口即视为上一场遗留，允许重新调度
                        or_(
                            CardKey.purchase_started_at.is_(None),
                            CardKey.purchase_started_at
                            < utcnow() - timedelta(minutes=15),
                        ),
                    )
                )
            ).scalars().all()

            # 统计当前各个场次已在队列或运行中的任务数（控制同场次并发上限）
            scheduled_counts = dict(
                (
                    await db.execute(
                        select(PurchaseJobRecord.session_time, func.count())
                        .where(PurchaseJobRecord.status.in_(["queued", "running"]))
                        .group_by(PurchaseJobRecord.session_time)
                    )
                ).all()
            )
            max_capacity = max(1, settings.purchase_max_concurrency)

            for card in cards:
                try:
                    target = datetime.strptime(card.session_time, "%Y-%m-%d %H:%M")
                except (TypeError, ValueError):
                    continue

                # 只在场次「开抢前 lead 秒 ~ 开抢后迟到容忍内」调度。
                # 原来上界用的是 10 分钟窗口，导致场次开始 6 分钟后仍在
                # 反复排任务，执行器每次都以「迟到」拒绝，刷出一堆失败记录。
                grace = timedelta(
                    seconds=max(0, settings.purchase_late_start_grace_seconds)
                )
                if not (target - lead <= now <= target + grace):
                    continue

                # 检查同场次并发上限：最多 max_capacity 个账号同时抢，
                # 超出名额的多余账号自动顺延排入下一场次，保持「待完成」。
                current_cnt = scheduled_counts.get(card.session_time, 0)
                if current_cnt >= max_capacity:
                    next_session = find_nearest_session(
                        self._offset_ms, grace_minutes=0
                    )
                    if next_session and next_session != card.session_time:
                        old_session = card.session_time
                        card.session_time = next_session
                        card.purchase_started_at = None
                        await db.commit()
                        logger.info(
                            "卡密 %s 本场次 %s 名额已达上限（%d），自动顺延至下一场 %s",
                            card.key,
                            old_session,
                            max_capacity,
                            next_session,
                        )
                        await log_event(
                            "purchase",
                            "purchase_auto_rollover",
                            f"本场满员（上限 {max_capacity}），"
                            f"顺延至下一场 {next_session}",
                            key=card.key,
                            detail={
                                "from_session": old_session,
                                "to_session": next_session,
                                "capacity": max_capacity,
                            },
                        )
                    continue

                scheduled_counts[card.session_time] = current_cnt + 1

                # 先占位，避免下一轮重复调度
                card.purchase_started_at = utcnow()
                await db.commit()

                logger.info(
                    "调度抢购 key=%s session=%s region=%s",
                    card.key,
                    card.session_time,
                    card.region,
                )
                try:
                    # 占位后任何一步失败都必须回滚占位：否则该卡密 15 分钟内
                    # 无法再被调度（时间窗可能直接错过一整场）。
                    await log_event(
                        "purchase",
                        "purchase_scheduled",
                        f"自动调度抢购，场次 {card.session_time}",
                        key=card.key,
                        detail={
                            "session_time": card.session_time,
                            "region": card.region,
                        },
                    )
                    proxy_url = (
                        await proxy_pool.ensure_card_proxy(db, card)
                        if settings.proxy_enabled
                        else None
                    )
                    await purchase_queue.enqueue(
                        card.key,
                        card.session_time,
                        card.region,
                        proxy_url,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.exception("启动抢购任务失败: %s", card.key)
                    card.purchase_started_at = None
                    await db.commit()
                    await log_event(
                        "purchase",
                        "purchase_schedule_fail",
                        f"自动调度抢购失败: {exc}",
                        key=card.key,
                        level="error",
                    )


scheduler = PurchaseScheduler()
