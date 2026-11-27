"""自动抢购调度器。

按固定间隔扫描数据库，把「待完成 + 登录正常 + 已到抢购窗口」的卡密
写入 purchase_jobs 队列（带 not_before），由 Purchase Worker 到点执行。
调度与执行解耦，worker 不会为等待场次而占用浏览器。
"""

import asyncio
import logging
import time
from datetime import datetime, timedelta

from sqlalchemy import delete, func, or_, select, update

from app.core.config import settings
from app.core.timeutil import now_local
from app.db.session import SessionLocal
from app.models.card_key import CardKey, utcnow
from app.models.operation_log import OperationLog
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
        # 操作日志清理的时间戳：每天最多跑一次，不能拖慢秒级 tick
        self._last_log_purge = 0.0

    async def start(self) -> None:
        if not settings.scheduler_enabled:
            logger.info("自动抢购调度器已关闭")
            return
        if self._task is not None and not self._task.done():
            # 幂等：重复 start()（重复 lifespan / reload）不能起第二个调度循环
            logger.info("自动抢购调度器已在运行，忽略重复启动")
            return
        self._task = asyncio.create_task(self._run(), name="purchase-scheduler")
        self._task.add_done_callback(self._on_loop_exit)
        logger.info(
            "自动抢购调度器已启动（间隔 %ss，提前 %ss）",
            settings.scheduler_interval_seconds,
            settings.purchase_start_lead_seconds,
        )

    def _on_loop_exit(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("调度器循环异常退出，自动排单停止", exc_info=exc)

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        # 即使从未启动也要释放租约：否则要等 TTL 过期别的进程才能接管
        await lease.release("scheduler")

    async def _run(self) -> None:
        interval = max(1.0, float(settings.scheduler_interval_seconds))
        while True:
            started = time.monotonic()
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("调度器执行异常")
            # 扣掉本轮耗时，避免「间隔 + 耗时」越跑越晚（开抢前时间分辨率会变差）
            await asyncio.sleep(max(1.0, interval - (time.monotonic() - started)))

    async def _renew_lease(self) -> bool:
        """续约调度租约；返回 False 表示本进程已不是 leader。

        一次 tick 里的代理体检/槽位修复是分钟级，而 lease_ttl_seconds 默认 45s。
        不在长步骤后续约，租约一定会在 tick 中途过期 → 另一个进程接管 →
        双调度器同时写占位、同时入队。
        """
        try:
            return await lease.acquire(
                "scheduler", ttl_seconds=settings.lease_ttl_seconds
            )
        except Exception:  # noqa: BLE001 - 续约失败按丢失租约处理
            logger.exception("调度租约续约失败")
            return False

    async def _assign_batches(self, stage: str) -> None:
        """把排队任务重新分批（每场 N 张），幂等 + 自愈。

        - 分批失败（DB 抖动/锁冲突）只记日志，**绝不中断 tick**：入队是本轮
          最关键的动作，而分批在下一个 tick 会重跑，语义上可以补偿。
        - 分批必须在「入队之前」与「入队之后」各跑一次：入队前是为了让
          名额判断基于最新批次，入队后是为了让新任务立刻带上批次，
          否则前端要等一个完整 tick 周期才看得到「第几场第几批」。
        """
        try:
            result = await purchase_queue.assign_batches()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 分批失败不得影响抢购排单
            logger.exception("排队分批失败（%s），下个 tick 会重试", stage)
            return
        if result.get("updated"):
            logger.info(
                "排队分批（%s）：排队 %s 张，重排 %s 张，占用 %s 个场次（每场 %s 张）",
                stage,
                result.get("queued"),
                result.get("updated"),
                result.get("sessions"),
                purchase_queue.session_capacity(),
            )

    async def _purge_operation_logs(self) -> int:
        """每天最多一次清理过老的 operation_logs；返回删除条数。

        operation_logs 没有保留策略会随运行时间无限增长（抢购高峰期每条任务
        都写日志）。`operation_log_retention_days = 0` 表示关闭清理。
        """
        days = int(settings.operation_log_retention_days)
        if days <= 0:
            return 0
        now = time.monotonic()
        # 0.0 表示「本进程还没清理过」：不能用 `now - 0 < 86400` 判断，
        # time.monotonic() 是开机以来的秒数（可能远小于 86400），
        # 那样会让首次清理被无故推迟到开机满一天之后。
        if self._last_log_purge and now - self._last_log_purge < 86400:
            return 0
        # 先置时间戳：清理本身失败也不该每秒重试，明天再来
        self._last_log_purge = now
        cutoff = utcnow() - timedelta(days=days)
        try:
            async with SessionLocal() as db:
                result = await db.execute(
                    delete(OperationLog).where(OperationLog.created_at < cutoff)
                )
                await db.commit()
        except Exception:  # noqa: BLE001 - 清理失败只 warning
            logger.warning("操作日志清理失败（保留 %s 天）", days, exc_info=True)
            return 0
        purged = result.rowcount or 0
        if purged:
            logger.info("清理 %s 条超过 %s 天的操作日志", purged, days)
        return purged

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
        if not await self._renew_lease():
            return
        await self._refresh_offset()
        if not await self._renew_lease():
            return
        now = now_local() + timedelta(milliseconds=self._offset_ms)

        async with SessionLocal() as db:
            # 先入队（开抢关键路径），再做代理维护：
            # _maybe_repair_proxy 会同步等一个可能分钟级的槽位修复，
            # 放在入队之前会把这轮该排的任务一起推迟到开抢之后。
            if not await self._schedule_cards(db, now):
                return
            await self._maybe_refresh_proxy(db, now)
            await self._maybe_repair_proxy(db, now)
        # 操作日志保留策略：放在 tick 末尾，且每天最多一次，秒级 tick 不受影响
        await self._purge_operation_logs()

    async def _schedule_cards(self, db, now: datetime) -> bool:
        """把到点的卡密排进队列；返回 False 表示已丢失调度租约。"""
        # 入队前先分批：名额判断要基于最新批次，且被排进已过期场次的任务
        # 在这一步就被顺延到未来场次（停机/错过 T0 自愈）。
        await self._assign_batches("tick-before-schedule")

        lead = timedelta(seconds=settings.purchase_start_lead_seconds)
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
        # 同场次名额 = min(执行侧硬上限, 每场容量)。
        # 执行侧（浏览器通道）仍可能夹一次 purchase_browser_max_concurrency，
        # 而业务上「每场只抢排好队的 batch_size × batches_per_session 张」，
        # 两者取小，保证不会把 6~12 张都塞进同一场。
        max_capacity = max(
            1,
            min(
                purchase_queue.concurrent_capacity(),
                purchase_queue.session_capacity(),
            ),
        )

        for index, card in enumerate(cards):
            if index and index % 25 == 0 and not await self._renew_lease():
                return False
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
                next_session = find_nearest_session(self._offset_ms, grace_minutes=0)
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
        # 入队之后再分批一次：新任务立刻带上「哪一场、第几批」，
        # 否则前端要等下一个 tick 才看得到自己的批次。
        await self._assign_batches("after-enqueue")
        return True


scheduler = PurchaseScheduler()
