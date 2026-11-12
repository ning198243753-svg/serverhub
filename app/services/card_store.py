"""卡密记录的二维码 / 登录态字段读写。"""

import json
from datetime import datetime, timedelta, timezone

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.timeutil import now_local
from app.models.card_key import CardKey, utcnow
from app.services.qr import generate_qr_data_url
from app.services.tencent import find_nearest_session

QR_TTL = timedelta(minutes=5)

AUTH_COOKIE_NAMES = {"skey", "p_skey", "RK", "uin", "uid", "pt2gguin", "qq_uid"}


def login_state_expiry(state: dict) -> datetime | None:
    """从 storage_state 的 cookies 中取最早的登录 Cookie 过期时间。

    skey 通常是会话 Cookie（expires=-1），真正有效期由服务端决定；
    此时返回 None，避免拿 qcloud_uid 的 13 个月误导成登录态有效期。
    """
    expiries: list[datetime] = []
    for cookie in state.get("cookies", []):
        name = str(cookie.get("name", ""))
        if name not in AUTH_COOKIE_NAMES and "skey" not in name.lower():
            continue
        expires = cookie.get("expires")
        if isinstance(expires, (int, float)):
            if expires <= 0:
                if "skey" in name.lower():
                    return None
                continue
            expiries.append(
                datetime.fromtimestamp(expires, UTC).replace(tzinfo=None)
            )
    return min(expiries) if expiries else None


def default_payload(card: CardKey) -> str:
    if card.qr_payload:
        return card.qr_payload
    if card.key_status == "未使用":
        return f"https://auth.server-hub.local/activate?key={card.key}"
    return (
        "https://auth.server-hub.local/scan"
        f"?key={card.key}&region={card.region or ''}"
    )


async def ensure_qr_image(
    db: AsyncSession,
    card: CardKey,
    force: bool = False,
) -> str:
    """二维码优先复用字段缓存，过期或强制时重新生成并落库。"""
    fresh = (
        card.qr_image
        and card.qr_updated_at
        and utcnow() - card.qr_updated_at < QR_TTL
    )
    if fresh and not force:
        return card.qr_image

    payload = default_payload(card)
    image = generate_qr_data_url(payload)
    card.qr_payload = payload
    card.qr_image = image
    card.qr_updated_at = utcnow()
    await db.commit()
    await db.refresh(card)
    return image


async def save_login_state(
    db: AsyncSession,
    card: CardKey,
    state: dict,
    mark_used: bool = True,
    csrf_token: str | None = None,
) -> None:
    card.login_state = json.dumps(state, ensure_ascii=False)
    if csrf_token:
        card.login_csrf_token = csrf_token
    card.login_state_updated_at = utcnow()
    card.login_state_expires_at = login_state_expiry(state)
    card.login_status = 1
    card.last_error = None
    # 客户没选地域时直接落默认值，避免 region 长期为 NULL
    if not card.region:
        card.region = settings.default_region
        card.qr_payload = default_payload(card)
    if mark_used:
        card.key_status = "已使用"
    await db.commit()
    await db.refresh(card)


async def apply_login_success(
    db: AsyncSession,
    card: CardKey,
    state: dict,
    offset_ms: int = 0,
    csrf_token: str | None = None,
) -> None:
    """扫码成功后：保存登录态、选择最近场次、进入待完成。"""
    card.login_state = json.dumps(state, ensure_ascii=False)
    if csrf_token:
        card.login_csrf_token = csrf_token
    card.login_state_updated_at = utcnow()
    card.login_state_expires_at = login_state_expiry(state)
    card.login_status = 1
    card.key_status = "已使用"
    if not _session_still_upcoming(card.session_time, offset_ms):
        card.session_time = find_nearest_session(offset_ms)
    # 终态不可回退：已支付/待支付的订单不能被一次重新扫码改回「待完成」，
    # 否则调度器会把它当新任务再打一次 → 重复下单、重复扣费。
    if card.order_status not in {"待支付", "已支付"}:
        card.order_status = "待完成"
    card.purchase_started_at = None
    card.last_error = None
    # 同上：登录成功即固化地域，抢购时不会出现"未指定"
    if not card.region:
        card.region = settings.default_region
        card.qr_payload = default_payload(card)
    await db.commit()
    await db.refresh(card)


def _session_still_upcoming(session_time: str | None, offset_ms: int) -> bool:
    """已绑定的场次仍在抢购窗口内时保持不动，避免把 15:00 场改回 10:00。"""
    if not session_time:
        return False
    try:
        target = datetime.strptime(session_time, "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return False
    now = now_local() + timedelta(milliseconds=offset_ms)
    return target > now - timedelta(minutes=settings.session_grace_minutes)


async def clear_login_state(db: AsyncSession, card: CardKey) -> None:
    card.login_state = None
    card.login_csrf_token = None
    card.login_state_updated_at = None
    card.login_state_expires_at = None
    card.login_status = None if card.key_status == "未使用" else 0
    card.purchase_started_at = None
    card.qr_image = None
    card.qr_updated_at = None
    await db.commit()
    await db.refresh(card)
