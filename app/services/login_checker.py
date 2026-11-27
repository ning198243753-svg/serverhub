"""登录态定时检测。

- 定时扫描已保存 login_state 的卡密，实际启动浏览器调用 get-vip-info 校验；
- 记录检测时间、检测次数、已有效时长、失效时间；
- 支持管理后台手动触发单卡检测。
"""

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.card_key import CardKey, utcnow
from app.services import purchase_manager
from app.services.audit import log_event
from app.services.proxy.pool import pool as proxy_pool
from app.services.tencent import (
    LoginProbe,
    parse_storage_state,
    probe_login_auth,
)

logger = logging.getLogger(__name__)

_running: set[int] = set()
_tasks: set[asyncio.Task] = set()
_locks: dict[int, asyncio.Lock] = {}
# 卡 id 只增不减，长期运行下 _locks 会随历史卡密数量单调增长；
# 超过阈值时回收「未持锁」的条目（未持锁即无人等待，回收不会破坏互斥）。
_LOCK_PRUNE_THRESHOLD = 1024


def _card_lock(card_id: int) -> asyncio.Lock:
    lock = _locks.get(card_id)
    if lock is None:
        if len(_locks) >= _LOCK_PRUNE_THRESHOLD:
            for stale_id in [
                key for key, item in _locks.items() if not item.locked()
            ]:
                _locks.pop(stale_id, None)
        lock = asyncio.Lock()
        _locks[card_id] = lock
    return lock


async def verify_login_state(
    storage_state: str | None,
    proxy_url: str | None = None,
    csrf_token: str | None = None,
) -> LoginProbe:
    """校验登录态：HTTP 能确认就用 HTTP，否则启动浏览器；None 表示无法确认。"""
    state = parse_storage_state(storage_state)
    if not state:
        return LoginProbe(False)
    return await probe_login_auth(
        state,
        csrf_token=csrf_token,
        proxy=proxy_url,
    )


def _seconds_since(value: datetime | None, now: datetime) -> int | None:
    if value is None:
        return None
    return max(0, int((now - value).total_seconds()))


def resolve_login_status(
    current_status: int | None,
    current_error: str | None,
    valid: bool | None,
    error: str | None = None,
) -> tuple[int | None, str | None, str]:
    """根据本次检测结果，算出 (login_status, last_error, 提示文案)。

    三种情况：
    - True：确认有效 → 状态置 1，清掉登录相关的旧错误
    - False：确认失效 → 状态置 0，记录失效
    - None：没能确认（代理不通/接口异常）→ 不改状态；
      若此前已确认失效，保留原来的结论，不要用含糊的「检测失败」覆盖它
    """
    if valid is True:
        status = 1
        keep_error = current_error
        if not keep_error or "登录" in keep_error:
            keep_error = None
        return status, keep_error, "登录态有效"

    if valid is False:
        message = error or "登录态已失效"
        return 0, message, message

    if current_status == 0:
        message = current_error or "登录态已失效"
        return current_status, current_error, message

    # 有效卡密遇到「没能确认」：这不是卡密的问题，只是代理/接口抖动。
    # 只在接口响应里说明，**不写进 last_error**，否则卡密日志会一直挂着
    # 一条看起来像故障的「最近错误」。
    message = (
        f"检测未能确认（{error}）" if error else "检测未能确认（网络或代理异常）"
    )
    return current_status, current_error, message


async def _persist_result(
    card_id: int,
    valid: bool | None,
    error: str | None = None,
) -> dict[str, Any]:
    async with SessionLocal() as db:
        card = await db.get(CardKey, card_id)
        if card is None:
            return {"valid": False, "message": "卡密不存在"}

        now = utcnow()
        card.login_checked_at = now
        card.login_check_count = (card.login_check_count or 0) + 1
        valid_seconds = _seconds_since(card.login_state_updated_at, now)
        if valid_seconds is not None:
            card.login_valid_seconds = valid_seconds

        status, last_error, message = resolve_login_status(
            card.login_status, card.last_error, valid, error
        )
        card.login_status = status
        # 「没能确认」不写 last_error：那是网络抖动，不是卡密故障，
        # 写进去会让卡密日志长期挂着一条误导性的「最近错误」。
        if valid is not None:
            card.last_error = last_error
        if valid is True:
            card.login_invalid_at = None
        elif valid is False:
            card.login_invalid_at = now

        await db.commit()
        await db.refresh(card)

        return {
            "key": card.key,
            "valid": valid,
            "message": message,
            "checked_at": now,
            "valid_for_seconds": card.login_valid_seconds,
            "login_status": card.login_status,
            "login_state_expires_at": card.login_state_expires_at,
            "login_check_count": card.login_check_count,
        }


async def _audit_check(source: str, result: dict[str, Any]) -> None:
    valid = result.get("valid")
    # valid=None 只是「这次没测出来」，不是卡密故障，不该记成 error
    level = "info" if valid is True else "warning" if valid is False else "info"
    await log_event(
        "check",
        f"check_{source}",
        result.get("message", "登录态检测"),
        key=result.get("key"),
        level=level,
        detail={
            "valid": valid,
            "valid_for_seconds": result.get("valid_for_seconds"),
            "login_state_expires_at": result.get("login_state_expires_at"),
        },
    )


async def _save_csrf_token(card_id: int, token: str | None) -> None:
    if not token:
        return
    async with SessionLocal() as db:
        card = await db.get(CardKey, card_id)
        if card is None:
            return
        card.login_csrf_token = token
        card.updated_at = utcnow()
        await db.commit()


async def check_card(card_id: int, source: str = "single") -> dict[str, Any]:
    """立即检测一张卡密的登录态（HTTP 优先，无法确认才用浏览器）。"""
    async with _card_lock(card_id):
        async with SessionLocal() as db:
            card = await db.get(CardKey, card_id)
            if card is None:
                return {"valid": False, "message": "卡密不存在"}
            if not card.login_state:
                return {"valid": False, "message": "该卡密尚未保存登录态"}
            storage_state = card.login_state
            csrf_token = card.login_csrf_token
            card_key = card.key
            proxy_url = proxy_pool.proxy_for_card(card)

        try:
            probe = await verify_login_state(
                storage_state,
                proxy_url=proxy_url,
                csrf_token=csrf_token,
            )
            # 探测"没能确认"多半是这条出口线路的问题：同一条线重试没用，
            # 换一个健康槽位再探一次，能显著减少「检测未能确认」。
            if probe.valid is None and proxy_url and proxy_pool.enabled:
                try:
                    new_proxy, info = await proxy_pool.prepare_card_proxy(card_key)
                except Exception as exc:  # noqa: BLE001 - 换线失败不影响主流程
                    logger.info("检测换线失败 %s: %s", card_key, exc)
                    new_proxy = None
                if new_proxy and new_proxy != proxy_url:
                    logger.info(
                        "检测未能确认，换出口重试 %s → 槽位 %s",
                        card_key,
                        info.get("slot"),
                    )
                    await log_event(
                        "check",
                        "check_rotate_proxy",
                        f"检测未能确认，换出口重试（槽位 {info.get('slot')}）",
                        key=card_key,
                        level="info",
                        detail={
                            "from_proxy": proxy_url,
                            "to_proxy": new_proxy,
                            "to_latency_ms": info.get("latency_ms"),
                        },
                    )
                    retry = await verify_login_state(
                        storage_state,
                        proxy_url=new_proxy,
                        csrf_token=csrf_token,
                    )
                    if retry.valid is not None:
                        probe = retry
                        proxy_url = new_proxy

            if probe.valid is True and probe.csrf_token:
                await _save_csrf_token(card_id, probe.csrf_token)
            reason = None
            if probe.valid is None:
                reason = (
                    "代理不通或腾讯接口未响应"
                    if proxy_url
                    else "腾讯接口未响应"
                )
            result = await _persist_result(card_id, probe.valid, reason)
        except Exception as exc:  # noqa: BLE001
            logger.exception("登录态检测失败: %s", card_id)
            result = await _persist_result(card_id, None, f"检测失败: {exc}")

        await _audit_check(source, result)
        return result


class LoginStateChecker:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if not settings.login_check_enabled:
            logger.info("登录态定时检测已关闭")
            return
        self._task = asyncio.create_task(self._run())
        logger.info(
            "登录态定时检测已启动（间隔 %ss，并发 %s）",
            settings.login_check_interval_seconds,
            settings.login_check_concurrency,
        )

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            # gather(return_exceptions=True) 只收掉被取消任务自己的 CancelledError，
            # 不会把调用方的取消信号一起吞掉（原来的 except 会）
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        for task in list(_tasks):
            task.cancel()
        if _tasks:
            await asyncio.gather(*_tasks, return_exceptions=True)

    async def _run(self) -> None:
        await asyncio.sleep(max(0, settings.login_check_initial_delay_seconds))
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("登录态检测轮询异常")
            await asyncio.sleep(max(30, settings.login_check_interval_seconds))

    async def _tick(self) -> None:
        threshold = utcnow() - timedelta(
            seconds=settings.login_check_interval_seconds
        )
        async with SessionLocal() as db:
            cards = (
                await db.execute(
                    select(CardKey)
                    .where(
                        CardKey.login_state.is_not(None),
                        CardKey.login_status == 1,
                        or_(
                            CardKey.login_checked_at.is_(None),
                            CardKey.login_checked_at < threshold,
                        ),
                    )
                    .order_by(CardKey.login_checked_at.asc().nullsfirst())
                    .limit(max(1, settings.login_check_batch_size))
                )
            ).scalars().all()

        semaphore = asyncio.Semaphore(max(1, settings.login_check_concurrency))
        jobs = []
        for card in cards:
            job = purchase_manager.get_job(card.key)
            if job is not None and job.status in {"queued", "running"}:
                continue
            jobs.append(self._check_with_limit(card.id, semaphore))

        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)

    async def _check_with_limit(
        self,
        card_id: int,
        semaphore: asyncio.Semaphore,
    ) -> None:
        async with semaphore:
            if card_id in _running:
                return
            _running.add(card_id)
            task = asyncio.current_task()
            if task is not None:
                _tasks.add(task)
            try:
                started = time.monotonic()
                result = await check_card(card_id, source="auto")
                logger.info(
                    "登录态检测 %s: %s（%.1fs）",
                    result.get("key"),
                    result.get("message"),
                    time.monotonic() - started,
                )
            finally:
                _running.discard(card_id)
                if task is not None:
                    _tasks.discard(task)


checker = LoginStateChecker()
