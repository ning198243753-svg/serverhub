import secrets
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.ratelimit import allow
from app.db.session import get_db

DbSession = Annotated[AsyncSession, Depends(get_db)]


async def require_admin(
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> None:
    """管理后台口令；ADMIN_TOKEN 为空时不启用（仅限本机开发）。"""
    expected = (settings.admin_token or "").strip()
    if not expected:
        return
    if not x_admin_token or not secrets.compare_digest(
        x_admin_token.strip(), expected
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="管理员口令无效",
            headers={"WWW-Authenticate": "X-Admin-Token"},
        )


def client_ip(request: Request) -> str:
    """取真实客户端 IP。

    服务只监听回环、经 cloudflared 隧道对外，此时 socket 对端永远是 127.0.0.1。
    Cloudflare 会写权威的 CF-Connecting-IP；X-Forwarded-For 可能被客户端伪造，
    只在其缺失时作为退化取值。
    """
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return cf_ip
    forwarded = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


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
