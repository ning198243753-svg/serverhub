import ipaddress
import logging
import secrets
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.ratelimit import allow
from app.db.session import get_db

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_db)]

# 管理口令爆破限速：只累计「口令错误」的次数，正确口令不受影响
ADMIN_FAIL_LIMIT = 30
ADMIN_FAIL_WINDOW_SECONDS = 60.0

_empty_token_logged = False


async def require_admin(
    request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> None:
    """管理后台口令。

    ADMIN_TOKEN 为空时按环境分流（fail-closed）：
    - dev/local：放行，只记 warning（本机开发方便）；
    - 其它环境（production/staging/...）：直接 503 禁用管理接口，
      漏配口令只会让后台不可用，而不是让任何人拿到全部管理权限。
    """
    global _empty_token_logged

    expected = (settings.admin_token or "").strip()
    if not expected:
        if not settings.is_dev:
            if not _empty_token_logged:
                _empty_token_logged = True
                logger.error(
                    "ADMIN_TOKEN 未配置且 APP_ENV=%s，管理接口已禁用（fail-closed）",
                    settings.app_env,
                )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="服务未配置管理员口令，管理接口已禁用",
            )
        if not _empty_token_logged:
            _empty_token_logged = True
            logger.warning(
                "ADMIN_TOKEN 未配置，管理后台接口当前无鉴权（仅限本机开发）"
            )
        return

    provided = (x_admin_token or "").strip()
    # 必须按 bytes 比较：secrets.compare_digest 对含非 ASCII 的 str 会抛 TypeError
    if provided and secrets.compare_digest(
        provided.encode("utf-8"), expected.encode("utf-8")
    ):
        return

    if not allow(
        "admin_auth_fail",
        client_ip(request),
        ADMIN_FAIL_LIMIT,
        ADMIN_FAIL_WINDOW_SECONDS,
    ):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="口令尝试过于频繁，请稍后再试",
        )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="管理员口令无效",
        headers={"WWW-Authenticate": "X-Admin-Token"},
    )


# 只有和本进程同机（回环）的对端才可能是隧道或反代；部署形态见 README：
# uvicorn 只监听 127.0.0.1，cloudflared/nginx 与本服务同机。
# 内网其它地址（同 LAN / 容器网桥）不默认可信，否则同网段主机能伪造限流键。
_LOOPBACK_NAMES = {"localhost", "localhost.localdomain"}


def _is_trusted_peer(host: str | None) -> bool:
    if not host:
        return False
    candidate = host.strip().strip("[]")
    if not candidate:
        return False
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return candidate.lower() in _LOOPBACK_NAMES
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def _clean_ip(value: str | None) -> str:
    """只接受合法 IP 字面量；非法值一律丢弃，避免把任意串塞进限流键。"""
    if not value:
        return ""
    candidate = value.strip().strip("[]")
    if not candidate:
        return ""
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return ""


def client_ip(request: Request) -> str:
    """取真实客户端 IP。

    服务只监听回环、经 cloudflared 隧道对外，此时 socket 对端永远是 127.0.0.1；
    只有对端是回环/内网（隧道、反代）时才信任 CF-Connecting-IP / X-Forwarded-For，
    否则任何人都能用这两个头伪造限流键，绕过限速。
    """
    peer = request.client.host if request.client else ""
    if _is_trusted_peer(peer):
        cf_ip = _clean_ip(request.headers.get("cf-connecting-ip"))
        if cf_ip:
            return cf_ip
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            first = _clean_ip(forwarded.split(",")[0])
            if first:
                return first
    return _clean_ip(peer) or "unknown"


async def rate_limit_public(request: Request) -> None:
    limit = settings.public_rate_limit_per_minute
    if limit <= 0:
        return
    ip = client_ip(request)
    if not allow("public", ip, limit, 60.0):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="请求过于频繁，请稍后再试",
        )
