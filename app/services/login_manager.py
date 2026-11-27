"""卡密登录会话管理：每个卡密对应一个浏览器上下文。"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field

from app.core.config import settings
from app.services.tencent import (
    TencentClient,
    check_login_http,
    parse_storage_state,
)

logger = logging.getLogger(__name__)


class LoginBusyError(RuntimeError):
    """登录并发已满。"""


@dataclass
class LoginSession:
    key: str
    client: TencentClient
    status: str = "starting"  # starting / waiting_qr / logged_in / expired / failed
    qr_image: str | None = None
    login_state: str | None = None
    csrf_token: str | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.monotonic)
    task: asyncio.Task | None = None
    slot_acquired: bool = False

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.created_at > settings.login_qr_timeout


_sessions: dict[str, LoginSession] = {}
_lock = asyncio.Lock()
_semaphore: asyncio.Semaphore | None = None


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(max(1, settings.login_max_concurrency))
    return _semaphore


def _release_slot(session: LoginSession) -> None:
    if not session.slot_acquired:
        return
    session.slot_acquired = False
    _get_semaphore().release()


async def _acquire_slot() -> None:
    try:
        await asyncio.wait_for(
            _get_semaphore().acquire(),
            timeout=max(1.0, settings.login_queue_timeout),
        )
    except TimeoutError as exc:
        raise LoginBusyError(
            "当前扫码登录人数较多，请稍后重试"
        ) from exc


def get_session(key: str) -> LoginSession | None:
    return _sessions.get(key)


def has_active_sessions() -> bool:
    return any(
        session.status in {"starting", "waiting_qr"}
        for session in _sessions.values()
    )


async def start_login(
    key: str,
    storage_state_raw: str | None,
    proxy: str | None = None,
    csrf_token: str | None = None,
) -> LoginSession:
    """启动或复用登录会话；成功登录时返回 logged_in。"""
    stale_session: LoginSession | None = None
    async with _lock:
        current = _sessions.get(key)
        if (
            current
            and current.status in {"starting", "waiting_qr", "logged_in"}
            and not current.expired
        ):
            return current
        if current is not None and current.expired:
            stale_session = current

    # 二维码超时后再次扫码：先取消旧轮询并关闭旧 context，再创建新会话。
    if stale_session is not None:
        await stop_login(key)

    # 已有登录态且 HTTP 校验通过时不必再拉起浏览器
    state = parse_storage_state(storage_state_raw)
    if state and await check_login_http(state, csrf_token, proxy) is True:
        async with _lock:
            current = _sessions.get(key)
            if (
                current
                and current.status in {"starting", "waiting_qr", "logged_in"}
                and not current.expired
            ):
                return current
            session = LoginSession(
                key=key,
                client=TencentClient(state),
                csrf_token=csrf_token,
            )
            session.status = "logged_in"
            session.login_state = storage_state_raw
            _sessions[key] = session
        logger.info("登录态 HTTP 校验有效，跳过浏览器启动: %s", key)
        return session

    await _acquire_slot()

    # 名额已经拿到：从这里到把 session 交给下面的 try 之前，任何异常都必须
    # 把名额还回去，否则 INVALID 一次就永久少一个登录并发位（泄漏到重启为止）。
    slot_handed_over = False
    try:
        async with _lock:
            current = _sessions.get(key)
            if (
                current
                and current.status in {"starting", "waiting_qr", "logged_in"}
                and not current.expired
            ):
                _get_semaphore().release()
                return current

            client = TencentClient(
                parse_storage_state(storage_state_raw),
                proxy=proxy,
                csrf_token=csrf_token,
            )
            session = LoginSession(
                key=key,
                client=client,
                csrf_token=csrf_token,
                slot_acquired=True,
            )
            slot_handed_over = True
            _sessions[key] = session
    except BaseException:
        if not slot_handed_over:
            _get_semaphore().release()
        raise

    try:
        await client.start()

        # 必须由接口确认已登录，不能只看 skey Cookie（扫码流程中 Cookie 会提前出现）
        if await client.check_login(strict=True):
            session.csrf_token = (
                await client.capture_csrf_token(timeout=5) or csrf_token
            )
            session.login_state = json.dumps(
                await client.export_storage_state(), ensure_ascii=False
            )
            session.status = "logged_in"
            logger.info(
                "登录确认成功: %s (csrf=%s)",
                key,
                bool(session.csrf_token),
            )
            await client.close()
            _release_slot(session)
            return session

        qr_image = await client.capture_login_qr()
        if not qr_image:
            raise RuntimeError("未能获取登录二维码")

        session.qr_image = qr_image
        session.status = "waiting_qr"
        logger.info("登录二维码已生成，等待扫码: %s", key)
        session.task = asyncio.create_task(_poll_login(session))
        return session
    except Exception as exc:  # noqa: BLE001
        logger.exception("启动登录会话失败: %s", key)
        session.status = "failed"
        session.error = str(exc)
        await client.close()
        _release_slot(session)
        raise


async def _poll_login(session: LoginSession) -> None:
    deadline = time.monotonic() + settings.login_qr_timeout
    try:
        while time.monotonic() < deadline:
            await asyncio.sleep(2)
            try:
                state = await session.client.probe_login_state()
                if state == "not-logged":
                    continue
                if state == "unknown":
                    # 还停留在登录页时不要跳走，避免打断扫码回调
                    page = session.client.page
                    if page is not None and "login" in page.url.lower():
                        continue
                    if not await session.client.has_login_cookie():
                        continue

                # 已登录：回活动页连续确认两次再落库，避免保存半成品登录态
                if not await session.client.confirm_login():
                    continue
                session.csrf_token = (
                    await session.client.capture_csrf_token()
                    or session.csrf_token
                )
                session.login_state = json.dumps(
                    await session.client.export_storage_state(),
                    ensure_ascii=False,
                )
                session.status = "logged_in"
                logger.info(
                    "登录态已确认: %s (csrf=%s)",
                    session.key,
                    bool(session.csrf_token),
                )
                return
            except Exception:  # noqa: BLE001
                logger.debug("登录轮询失败", exc_info=True)

        session.status = "expired"
        session.error = "二维码已过期，请重新获取"
        logger.info("扫码登录超时: %s", session.key)
    except asyncio.CancelledError:
        session.status = "expired"
        logger.info("扫码登录会话被取消: %s", session.key)
    finally:
        # close() 自己也可能抛（浏览器已崩）。这里必须吞掉并记日志：
        # 从 finally 里往外抛会盖掉真正的失败原因，还会让名额永远还不上。
        try:
            await session.client.close()
        except Exception:  # noqa: BLE001
            logger.warning(
                "关闭登录上下文失败（不影响名额归还）: %s", session.key, exc_info=True
            )
        finally:
            _release_slot(session)


async def stop_login(key: str) -> None:
    async with _lock:
        session = _sessions.pop(key, None)
    if session is None:
        return
    if session.task is not None:
        session.task.cancel()
        # 只吞掉「被取消的任务」自己抛的 CancelledError；用 gather 可以避免
        # 把调用方（如 shutdown）自身的取消信号一起吞掉
        await asyncio.gather(session.task, return_exceptions=True)
    try:
        await session.client.close()
    finally:
        _release_slot(session)


async def shutdown() -> None:
    for key in list(_sessions):
        await stop_login(key)
