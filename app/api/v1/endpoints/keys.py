import json
import logging
import re
import zlib
from datetime import datetime

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select

from app.api.deps import DbSession, client_ip, rate_limit_public, require_admin
from app.core.config import settings
from app.core.ratelimit import allow
from app.core.timeutil import now_local
from app.models.card_key import CardKey, utcnow
from app.schemas.key import (
    CARD_KEY_PATTERN,
    CardKeyInfoResponse,
    CardKeyQueryRequest,
    CardKeyRegionUpdate,
    LoginStartResponse,
    LoginStatusResponse,
    PurchaseStartResponse,
    PurchaseStatusResponse,
)
from app.services import login_manager, purchase_manager, purchase_queue
from app.services.activity import current as current_activity
from app.services.audit import log_event
from app.services.card_store import (
    apply_login_success,
    clear_login_state,
    ensure_qr_image,
)
from app.services.login_manager import LoginBusyError
from app.services.proxy.pool import pool as proxy_pool
from app.services.tencent import check_login_http, find_nearest_session
from app.services.time_sync import sync_time_offset

router = APIRouter(prefix="/keys", tags=["keys"])

logger = logging.getLogger(__name__)

_KEY_RE = re.compile(CARD_KEY_PATTERN)

# 卡密 key 是可猜测的（KM-YYYY-XXXX-XXXX），而 /login/status、/purchase/status
# 会以 404/200 的差异回答「这张卡密是否存在」。这两个端点前端约 2s 轮询一次，
# 不能直接套业务接口的 120/min，但必须限速，否则就是一条无限速的卡密枚举通道。
_STATUS_POLL_MULTIPLIER = 6


async def rate_limit_key_status(request: Request) -> None:
    """卡密状态轮询专用限速（按 IP 每分钟）。"""
    base = settings.public_rate_limit_per_minute
    if base <= 0:
        return
    limit = base * _STATUS_POLL_MULTIPLIER
    if not allow("key_status", client_ip(request), limit, 60.0):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="请求过于频繁，请稍后再试",
        )


# 对外错误文案里不能出现代理出口（可能带凭据）与内网地址
_PROXY_URL_RE = re.compile(
    r"\b(?:socks5h?|socks4a?|https?|wss?)://[^\s'\"<>]+", re.IGNORECASE
)
_PUBLIC_ERROR_MAX_LEN = 200


def public_error_text(text: str | None) -> str | None:
    """把内部错误文案裁剪成可以给终端客户看的形式。"""
    if not text:
        return None
    cleaned = _PROXY_URL_RE.sub("<代理出口>", str(text))
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > _PUBLIC_ERROR_MAX_LEN:
        cleaned = cleaned[: _PUBLIC_ERROR_MAX_LEN - 1] + "…"
    return cleaned or None


def batch_message(snap: dict | None) -> str:
    """把排队快照翻成一句人话——前端现有页面直接显示 message 即可看到批次。"""
    if not snap:
        return ""
    if snap.get("status") == "running":
        no = snap.get("batch_no")
        session = snap.get("batch_session") or ""
        return f"正在抢购（第 {no} 批 · {session}）" if no else "正在抢购"
    session = snap.get("batch_session")
    if not session:
        return "排队中（等待后续场次）"
    size = snap.get("batch_size")
    no = snap.get("batch_no") or 1
    ahead = int(snap.get("queue_ahead") or 0)
    in_batch = snap.get("in_batch_position") or 1
    ready = snap.get("scheduled_for") or ""
    parts = [f"第 {no} 批（{session} 场次）"]
    if size:
        parts.append(f"每批 {size} 张")
    parts.append(f"你在本批第 {in_batch} 位")
    if ahead > 0:
        parts.append(f"前面还有 {ahead} 张")
    if ready:
        parts.append(f"预计 {ready[:16]} 开抢")
    return "排队中：" + "，".join(parts)


def _batch_fields(snap: dict | None) -> dict:
    if not snap:
        return {}
    return {
        "batch_no": snap.get("batch_no"),
        "batch_size": snap.get("batch_size"),
        "batch_session": snap.get("batch_session"),
        "queue_position": snap.get("queue_position"),
        "queue_ahead": snap.get("queue_ahead"),
        "in_batch_position": snap.get("in_batch_position"),
    }


def _login_worker_bases() -> list[str]:
    raw = settings.login_worker_urls or settings.login_worker_url
    return [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]


def _login_worker_base(card_key: str) -> str:
    bases = _login_worker_bases()
    if not bases:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="未配置登录 worker",
        )
    # 按卡密哈希粘性路由：start/status/reset 必须落在同一个登录 worker
    index = zlib.crc32(card_key.encode("utf-8")) % len(bases)
    return bases[index]


async def _forward_login(
    method: str,
    path: str,
    payload: dict | None = None,
    card_key: str = "",
) -> dict:
    base = _login_worker_base(card_key)
    url = f"{base}{settings.api_v1_prefix}{path}"
    # 扫码等待本身可能要 100s+，但建连不能也等 150s：连接卡住时要尽快失败，
    # 否则前端会一直转圈，还白占一个请求线程
    timeout = httpx.Timeout(150.0, connect=10.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(method, url, json=payload)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"登录 worker 不可用: {public_error_text(str(exc))}",
        ) from exc
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail", response.text)
        except ValueError:
            detail = response.text
        raise HTTPException(status_code=response.status_code, detail=detail)
    return response.json()


async def _get_card(db: DbSession, raw_key: str) -> CardKey:
    key = raw_key.strip().upper()
    if not _KEY_RE.match(key):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="卡密格式不合规，应为 KM-YYYY-XXXX-XXXX",
        )

    card = (
        await db.execute(select(CardKey).where(CardKey.key == key))
    ).scalars().first()
    if card is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"卡密 '{key}' 在数据库中不存在，请核对输入",
        )
    return card


_NETWORK_ERROR_MARKERS = (
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_CLOSED",
    "ERR_CONNECTION_REFUSED",
    "ERR_CONNECTION_TIMED_OUT",
    "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_PROXY_CONNECTION_FAILED",
    "ERR_SOCKS_CONNECTION_FAILED",
    "ERR_EMPTY_RESPONSE",
    "ERR_ABORTED",
    "net::",
    "ConnectError",
    "ConnectTimeout",
    "ReadTimeout",
    "ConnectionReset",
    "ConnectionError",
    "ConnectionAborted",
    "ProxyError",
    "RemoteProtocolError",
    "BrokenPipe",
)


def _is_network_error(exc: BaseException) -> bool:
    """判断是否为网络/代理层异常（可换出口重试），而非业务或配置错误。"""
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & {
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "ConnectionError",
        "ConnectionResetError",
        "ConnectionAbortedError",
        "ProxyError",
        "RemoteProtocolError",
        "BrokenPipeError",
    }:
        return True
    text = f"{type(exc).__name__}: {exc}"
    return any(marker in text for marker in _NETWORK_ERROR_MARKERS)


async def _fresh_login_ok(session, proxy_url: str | None = None) -> bool:
    """刚拿到的登录态再用 HTTP 复核一次，避免保存一份「立即失效」的状态。

    没有 CSRF token 或 HTTP 无法确认时返回 True（交给后续定时检测）。
    """
    if not session.login_state:
        return True
    try:
        state = json.loads(session.login_state)
    except (TypeError, ValueError):
        return False
    return (
        await check_login_http(state, session.csrf_token, proxy_url)
        is not False
    )


async def _build_response(db: DbSession, card: CardKey) -> CardKeyInfoResponse:
    qr_image = await ensure_qr_image(db, card)
    return CardKeyInfoResponse(
        key=card.key,
        qr_code_image=qr_image,
        key_status=card.key_status,
        login_status=card.login_status,
        session_time=card.session_time,
        region=card.region,
        order_status=card.order_status,
        pay_url=(
            current_activity().order_url
            if card.order_status == "待支付"
            else None
        ),
        fail_reason=(
            public_error_text(card.last_error)
            if card.order_status == "失败" and card.last_error
            else None
        ),
    )


@router.post(
    "/query",
    response_model=CardKeyInfoResponse,
    summary="根据卡密查询对应二维码与契约状态信息",
    dependencies=[Depends(rate_limit_public)],
)
async def query_card_key(
    payload: CardKeyQueryRequest,
    db: DbSession,
) -> CardKeyInfoResponse:
    card = await _get_card(db, payload.key)
    return await _build_response(db, card)


@router.get(
    "/first",
    response_model=CardKeyInfoResponse,
    summary="获取数据库首条卡密记录（仅管理端）",
    # 卡密 key 是自助接口的唯一凭证：该端点以前匿名可访问，
    # 等于公开任意一张卡密的 key（可被拿去重置登录态、改地域）。
    dependencies=[Depends(require_admin)],
)
async def get_first_card_key(db: DbSession) -> CardKeyInfoResponse:
    card = (
        await db.execute(select(CardKey).order_by(CardKey.id.asc()))
    ).scalars().first()
    if not card:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="数据库中暂无卡密记录",
        )
    return await _build_response(db, card)


@router.patch(
    "/{key}/region",
    response_model=CardKeyInfoResponse,
    summary="修改卡密地域",
    dependencies=[Depends(rate_limit_public)],
)
async def update_region(
    key: str,
    payload: CardKeyRegionUpdate,
    db: DbSession,
) -> CardKeyInfoResponse:
    card = await _get_card(db, key)

    if card.order_status in {"待支付", "已支付"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="订单已创建，无法修改地域",
        )

    if card.region != payload.region:
        card.region = payload.region
        card.qr_payload = (
            f"https://auth.server-hub.local/scan?key={card.key}"
            f"&region={payload.region}"
        )
        card.qr_image = None
        card.qr_updated_at = None
        card.purchase_started_at = None
        if card.order_status == "失败":
            card.order_status = "待完成"
        card.last_error = None
        await db.commit()
        await db.refresh(card)
        if card.session_time and card.login_status == 1:
            # 已排队任务同步新地域，避免按旧地域下单
            await purchase_queue.refresh_queued(
                card.key,
                card.session_time,
                card.region,
                proxy_pool.proxy_for_card(card),
            )
        await log_event(
            "admin",
            "region_update",
            f"地域修改为 {payload.region}",
            key=card.key,
            detail={"region": payload.region},
        )

    return await _build_response(db, card)


# ----------------------------- 扫码登录 -----------------------------


@router.post(
    "/{key}/login/start",
    response_model=LoginStartResponse,
    summary="启动扫码登录并返回登录二维码",
    dependencies=[Depends(rate_limit_public)],
)
async def start_login(key: str, db: DbSession) -> LoginStartResponse:
    card = await _get_card(db, key)
    if _login_worker_bases() and not settings.login_worker_mode:
        data = await _forward_login(
            "POST",
            f"/keys/{card.key}/login/start",
            card_key=card.key,
        )
        return LoginStartResponse(**data)

    # 必须先初始化：代理池/浏览器启动在下面任一环节抛异常时，except 分支
    # 会引用 proxy_url；未赋值会产生 UnboundLocalError，把 503 变成 500。
    proxy_url: str | None = None
    try:
        proxy_url = await proxy_pool.ensure_card_proxy(db, card)
        try:
            session = await login_manager.start_login(
                card.key,
                card.login_state,
                proxy_url,
                card.login_csrf_token,
            )
        except Exception as exc:  # noqa: BLE001
            # 代理节点可能在两次刷新之间失效：连接被重置时换一个出口再试一次
            if proxy_url and _is_network_error(exc):
                await log_event(
                    "proxy",
                    "proxy_slot_reset",
                    f"槽位连接被重置，自动换出口重试（{proxy_url}）",
                    key=card.key,
                    level="warning",
                    detail={"error": str(exc)[:200]},
                )
                await proxy_pool.invalidate_card_slot(db, card, "连接被重置")
                retry_proxy = await proxy_pool.ensure_card_proxy(db, card)
                if retry_proxy and retry_proxy != proxy_url:
                    proxy_url = retry_proxy
                    session = await login_manager.start_login(
                        card.key,
                        card.login_state,
                        proxy_url,
                        card.login_csrf_token,
                    )
                else:
                    raise
            else:
                raise
    except LoginBusyError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
        ) from exc
    except Exception as exc:  # noqa: BLE001
        await log_event(
            "login",
            "login_start_fail",
            f"启动扫码登录失败: {exc}",
            key=card.key,
            level="error",
        )
        hint = (
            "（代理出口异常，已尝试自动切换；请重试或检查代理池）"
            if _is_network_error(exc) and proxy_url
            else ""
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"浏览器启动失败{hint}: {public_error_text(str(exc))}",
        ) from exc

    if session.status == "logged_in" and session.login_state:
        if not await _fresh_login_ok(session, proxy_url):
            await log_event(
                "login",
                "login_invalid_after_save",
                "新登录态保存前校验失败，已拒绝写入",
                key=card.key,
                level="error",
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="登录态刚保存即校验失败，请重新扫码",
            )
        offset_ms = await sync_time_offset(samples=3)
        await apply_login_success(
            db,
            card,
            json.loads(session.login_state),
            offset_ms,
            csrf_token=session.csrf_token,
        )
        await ensure_qr_image(db, card, force=True)
        await log_event(
            "login",
            "login_success",
            f"扫码登录成功，场次 {card.session_time}",
            key=card.key,
            detail={
                "session_time": card.session_time,
                "region": card.region,
                "csrf_cached": bool(card.login_csrf_token),
            },
        )
        return LoginStartResponse(
            key=card.key,
            status="logged_in",
            qr_code_image=card.qr_image,
            expires_in=0,
            message="登录态有效",
        )

    if session.qr_image:
        card.qr_image = session.qr_image
        card.qr_updated_at = utcnow()
        card.last_error = None
        await db.commit()
        await log_event(
            "login",
            "login_start",
            "已生成腾讯云登录二维码，等待扫码",
            key=card.key,
        )

    return LoginStartResponse(
        key=card.key,
        status=session.status,
        qr_code_image=session.qr_image or card.qr_image,
        expires_in=settings.login_qr_timeout,
        message="请使用微信扫码登录",
    )


@router.get(
    "/{key}/login/status",
    response_model=LoginStatusResponse,
    summary="查询扫码登录状态",
    dependencies=[Depends(rate_limit_key_status)],
)
async def login_status(key: str, db: DbSession) -> LoginStatusResponse:
    card = await _get_card(db, key)
    if _login_worker_bases() and not settings.login_worker_mode:
        data = await _forward_login(
            "GET", f"/keys/{card.key}/login/status", card_key=card.key
        )
        return LoginStatusResponse(**data)
    session = login_manager.get_session(card.key)

    if session is None:
        return LoginStatusResponse(
            key=card.key,
            status="idle",
            login_status=card.login_status,
            qr_code_image=card.qr_image,
            message="尚未启动登录",
        )

    if session.status == "logged_in" and session.login_state:
        if card.login_status != 1:
            if not await _fresh_login_ok(
                session, proxy_pool.proxy_for_card(card)
            ):
                await log_event(
                    "login",
                    "login_invalid_after_save",
                    "新登录态保存前校验失败，已拒绝写入",
                    key=card.key,
                    level="error",
                )
                return LoginStatusResponse(
                    key=card.key,
                    status="failed",
                    login_status=card.login_status,
                    qr_code_image=None,
                    message="登录态刚保存即校验失败，请重新扫码",
                )
            offset_ms = await sync_time_offset(samples=3)
            await apply_login_success(
                db,
                card,
                json.loads(session.login_state),
                offset_ms,
                csrf_token=session.csrf_token,
            )
            await ensure_qr_image(db, card, force=True)
            await log_event(
                "login",
                "login_success",
                f"扫码登录成功，场次 {card.session_time}",
                key=card.key,
                detail={
                    "session_time": card.session_time,
                    "region": card.region,
                    "csrf_cached": bool(card.login_csrf_token),
                },
            )
        return LoginStatusResponse(
            key=card.key,
            status="logged_in",
            login_status=1,
            qr_code_image=card.qr_image,
            message="登录成功",
        )

    if session.status in {"expired", "failed"}:
        # 只有确实没有可用登录态时才把卡密标记为「登录不正常」，
        # 避免一次过期的二维码把仍然有效的扫码登录态误判为失效。
        has_valid_state = bool(card.login_state) and card.login_status == 1
        card.qr_image = None
        card.qr_updated_at = None
        if has_valid_state:
            await db.commit()
            return LoginStatusResponse(
                key=card.key,
                status="logged_in",
                login_status=1,
                qr_code_image=None,
                message="已有有效登录态，无需重新扫码",
            )

        changed = card.login_status != 0 or card.last_error != session.error
        # 「expired」= 二维码过期，确实没登录成功；
        # 「failed」= 浏览器/网络异常，属于「没能确认」，不该把卡密打成失效。
        if session.status == "expired":
            card.login_status = 0
            card.last_error = session.error or "登录二维码已过期"
        elif card.key_status == "未使用":
            # 未使用的卡密本来就没有登录态，保持 NULL，不要写成 0
            card.login_status = None
        else:
            # 浏览器启动失败等：不改状态，只给出提示
            card.last_error = card.last_error or session.error
        await db.commit()
        if changed:
            await log_event(
                "login",
                "login_fail",
                session.error or "登录二维码已过期",
                key=card.key,
                level="warning",
            )

    return LoginStatusResponse(
        key=card.key,
        status=session.status,
        login_status=card.login_status,
        qr_code_image=session.qr_image or card.qr_image,
        message=session.error or "等待扫码",
    )


@router.post(
    "/{key}/login/qr",
    response_model=LoginStatusResponse,
    summary="刷新登录二维码（复用当前会话，不重建浏览器上下文）",
    dependencies=[Depends(rate_limit_public)],
)
async def refresh_login_qr(key: str, db: DbSession) -> LoginStatusResponse:
    card = await _get_card(db, key)
    if _login_worker_bases() and not settings.login_worker_mode:
        data = await _forward_login(
            "POST", f"/keys/{card.key}/login/qr", card_key=card.key
        )
        return LoginStatusResponse(**data)

    session = await login_manager.refresh_qr(card.key)
    if session is None:
        return LoginStatusResponse(
            key=card.key,
            status="idle",
            login_status=card.login_status,
            qr_code_image=card.qr_image,
            message="尚未启动登录，请先获取二维码",
        )
    return LoginStatusResponse(
        key=card.key,
        status=session.status,
        login_status=card.login_status,
        qr_code_image=session.qr_image or card.qr_image,
        message="二维码已刷新" if session.qr_image else "二维码刷新失败，请重新获取",
    )


@router.post(
    "/{key}/login/reset",
    response_model=LoginStatusResponse,
    summary="清除卡密登录态",
    dependencies=[Depends(rate_limit_public)],
)
async def reset_login(key: str, db: DbSession) -> LoginStatusResponse:
    card = await _get_card(db, key)
    if _login_worker_bases() and not settings.login_worker_mode:
        data = await _forward_login(
            "POST", f"/keys/{card.key}/login/reset", card_key=card.key
        )
        return LoginStatusResponse(**data)
    await login_manager.stop_login(card.key)
    await clear_login_state(db, card)
    await purchase_queue.cancel_queued(card.key, "登录态已重置，排队任务取消")
    await purchase_queue.worker.cancel_key(card.key, "登录态已重置，执行任务取消")
    await log_event("login", "login_reset", "登录态已清除", key=card.key)
    return LoginStatusResponse(
        key=card.key,
        status="idle",
        login_status=card.login_status,
        qr_code_image=None,
        message="登录态已清除",
    )


# ----------------------------- 抢购任务 -----------------------------


@router.post(
    "/{key}/purchase/start",
    response_model=PurchaseStartResponse,
    summary="自助发起抢购任务（到点自动开抢）",
    dependencies=[Depends(rate_limit_public)],
)
async def start_purchase(key: str, db: DbSession) -> PurchaseStartResponse:
    card = await _get_card(db, key)

    if card.order_status in {"待支付", "已支付"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="订单已创建，请直接前往腾讯云支付/查看订单",
        )
    if card.key_status != "已使用" or not card.login_state:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该卡密尚未登录，请先扫码登录",
        )
    if card.login_status != 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="登录态不正常，请重新扫码登录后再抢单",
        )

    if not card.session_time:
        card.session_time = find_nearest_session()

    rebound_note = ""
    if card.session_time:
        try:
            target = datetime.strptime(card.session_time, "%Y-%m-%d %H:%M")
        except ValueError:
            target = None
        if target is not None:
            late_seconds = (now_local() - target).total_seconds()
            grace = max(0, settings.purchase_late_start_grace_seconds)
            # 超过「迟到容忍」就换下一场：继续排本场只会得到一条
            # 「已放弃」的失败记录，对客户没有任何价值。
            if late_seconds > grace:
                # 必须用 grace_minutes=0 严格取「下一场」；
                # 默认的 2 分钟宽限会让 30~120s 的迟到仍返回本场，
                # 于是换场逻辑不生效，任务照旧排进已过期的场次。
                next_session = find_nearest_session(grace_minutes=0)
                if next_session and next_session != card.session_time:
                    card.session_time = next_session
                    if late_seconds > settings.purchase_window_seconds:
                        rebound_note = "上一场次已结束，已改为 "
                    else:
                        rebound_note = "本场已过开抢时机，已改为 "
                    card.last_error = None

    # 自助重试：清掉上一次失败结果与占位，本场次内允许再次排队
    if card.order_status == "失败":
        card.order_status = "待完成"
        card.last_error = None
    # 没有场次时不要入队：not_before 为空的任务会被 worker 立刻领取，
    # 在没有任何场次窗口的情况下直接打一轮 do-goods，只会烧掉限频额度。
    if not card.session_time:
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="当前没有可抢购的场次，请稍后再试",
        )
    card.purchase_started_at = utcnow()
    await db.commit()
    await db.refresh(card)

    try:
        proxy_url = (
            await proxy_pool.ensure_card_proxy(db, card)
            if settings.proxy_enabled
            else None
        )
        job = await purchase_queue.enqueue(
            card.key,
            card.session_time,
            card.region,
            proxy_url,
        )
    except Exception as exc:  # noqa: BLE001
        await db.rollback()
        card = await _get_card(db, key)
        card.purchase_started_at = None
        await db.commit()
        await log_event(
            "purchase",
            "purchase_manual_fail",
            f"加入抢单队列失败: {exc}",
            key=card.key,
            level="error",
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"加入抢单队列失败: {exc}",
        ) from exc
    # 入队后立刻排批：客户在响应里就能看到自己是第几批、哪一场、前面还有几张。
    # 分批失败不能影响「已入队」这个事实，所以单独 try。
    try:
        await purchase_queue.assign_batches()
    except Exception:  # noqa: BLE001
        logger.warning("排队分批失败（入队已完成，下个 tick 会重排）", exc_info=True)
    try:
        snap = await purchase_queue.queue_snapshot(card.key)
    except Exception:  # noqa: BLE001
        logger.warning("读取排队快照失败", exc_info=True)
        snap = None

    scheduled_for = purchase_queue.scheduled_at_text(job.not_before)
    message = job.message or "排队中"
    batch_text = batch_message(snap)
    if batch_text:
        message = batch_text
    elif job.status == "queued" and scheduled_for:
        message = f"已加入抢单队列，将在 {scheduled_for} 自动开抢"
    if rebound_note:
        message = f"{rebound_note}{card.session_time} 场次；{message}"
    await log_event(
        "purchase",
        "purchase_manual_start",
        message,
        key=card.key,
        detail={
            "job_id": job.id,
            "session_time": card.session_time,
            "ready_at": scheduled_for,
        },
    )
    return PurchaseStartResponse(
        key=card.key,
        status=job.status,
        message=message,
        scheduled_for=scheduled_for,
        **_batch_fields(snap),
    )


@router.get(
    "/{key}/purchase/status",
    response_model=PurchaseStatusResponse,
    summary="查询抢购任务状态",
    dependencies=[Depends(rate_limit_key_status)],
)
async def purchase_status(key: str, db: DbSession) -> PurchaseStatusResponse:
    card = await _get_card(db, key)
    job = purchase_manager.get_job(card.key)
    record = await purchase_queue.latest_for_key(card.key)

    if (
        record is not None
        and record.status == "queued"
        and (job is None or job.status in {"success", "failed"})
    ):
        # 上一轮任务已结束、新的任务正在排队：以队列记录为准
        job = None

    if job is None and record is None:
        return PurchaseStatusResponse(
            key=card.key,
            status="idle",
            message="尚未启动抢购",
            order_status=card.order_status,
            order_no=card.order_no,
            big_deal_no=card.big_deal_no,
            pay_url=(
                current_activity().order_url
                if card.order_status == "待支付"
                else None
            ),
            logs=[],
        )

    status = job.status if job else (record.status if record else "idle")
    message = job.message if job else (record.message if record else "")

    # 排队/执行中的任务附上分批信息：客户能直接看到「第几批、哪一场、前面还有几张」
    snap = None
    if status in {"queued", "running"}:
        try:
            snap = await purchase_queue.queue_snapshot(card.key)
        except Exception:  # noqa: BLE001
            logger.warning("读取排队快照失败", exc_info=True)
        batch_text = batch_message(snap)
        if batch_text:
            message = batch_text

    scheduled_for = (
        purchase_queue.scheduled_at_text(record.not_before) if record else None
    )
    if snap and snap.get("scheduled_for"):
        scheduled_for = snap["scheduled_for"]
    elif status == "queued" and scheduled_for:
        message = f"排队中，预计 {scheduled_for} 自动开抢"
    # 卡密是订单当前状态的权威来源；只有仍在活动中的任务才可提供
    # 尚未回写到卡密的临时订单字段，避免历史任务覆盖支付超时后的释放结果。
    active_record = (
        record if record and record.status in {"queued", "running"} else None
    )
    active_job = job if job and job.status in {"queued", "running"} else None
    order_status = (
        active_job.order_status
        if active_job and active_job.order_status
        else (active_record.order_status if active_record else None)
    ) or card.order_status
    order_no = (
        active_job.order_no
        if active_job and active_job.order_no
        else (active_record.order_no if active_record else None)
    ) or card.order_no
    big_deal_no = (
        active_job.big_deal_no
        if active_job and active_job.big_deal_no
        else (active_record.big_deal_no if active_record else None)
    ) or card.big_deal_no

    return PurchaseStatusResponse(
        key=card.key,
        status=status,
        message=message,
        order_status=order_status,
        order_no=order_no,
        big_deal_no=big_deal_no,
        pay_url=(
            current_activity().order_url
            if order_status == "待支付"
            else None
        ),
        scheduled_for=scheduled_for,
        logs=job.logs[-30:] if job else [],
        **_batch_fields(snap),
    )
