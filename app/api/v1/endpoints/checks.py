import re

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select

from app.api.deps import DbSession, require_admin
from app.core.config import settings
from app.models.card_key import CardKey
from app.schemas.admin import (
    AdminLoginCheckResponse,
    BatchLoginCheckStartResponse,
    BatchLoginCheckStatusResponse,
    CheckStatusResponse,
    SingleCheckRequest,
)
from app.schemas.key import CARD_KEY_PATTERN
from app.services import login_batch, login_checker
from app.services.proxy.pool import pool as proxy_pool
from app.services.tencent import TencentClient, parse_storage_state

router = APIRouter(
    prefix="/admin/checks",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)

_KEY_RE = re.compile(CARD_KEY_PATTERN)


def _job_to_status(job) -> BatchLoginCheckStatusResponse:
    return BatchLoginCheckStatusResponse(
        job_id=job.job_id,
        status=job.status,
        total=job.total,
        checked=job.checked,
        valid_count=job.valid_count,
        invalid_count=job.invalid_count,
        skipped_count=job.skipped_count,
        error_count=job.error_count,
        message=job.message,
        started_at=job.started_at,
        finished_at=job.finished_at,
        results=job.results,
    )


@router.get(
    "/status",
    response_model=CheckStatusResponse,
    summary="检测中心状态",
)
async def check_status(db: DbSession) -> CheckStatusResponse:
    async def _count(condition) -> int:
        return (
            await db.execute(select(func.count()).select_from(CardKey).where(condition))
        ).scalar_one()

    job = login_batch.get_job()
    return CheckStatusResponse(
        login_check_enabled=settings.login_check_enabled,
        login_check_interval_seconds=settings.login_check_interval_seconds,
        pending_total=await _count(CardKey.order_status == "待完成"),
        login_normal=await _count(CardKey.login_status == 1),
        login_abnormal=await _count(CardKey.login_status == 0),
        last_batch=_job_to_status(job) if job else None,
    )


@router.post(
    "/single",
    response_model=AdminLoginCheckResponse,
    summary="单卡检测登录态",
)
async def check_single(
    payload: SingleCheckRequest,
    db: DbSession,
) -> AdminLoginCheckResponse:
    key = payload.key.strip().upper()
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
            detail=f"卡密 '{key}' 在数据库中不存在",
        )
    if not card.login_state:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该卡密尚未保存登录态，请先扫码登录",
        )

    result = await login_checker.check_card(card.id, source="single")
    return AdminLoginCheckResponse(**result)


@router.post(
    "/batch",
    response_model=BatchLoginCheckStartResponse,
    summary="批量检测待完成卡密登录态",
)
async def check_batch() -> BatchLoginCheckStartResponse:
    job = await login_batch.start_batch_check()
    return BatchLoginCheckStartResponse(
        job_id=job.job_id,
        status=job.status,
        total=job.total,
        message=job.message,
    )


@router.get(
    "/batch/status",
    response_model=BatchLoginCheckStatusResponse,
    summary="批量检测进度",
)
async def check_batch_status(
    job_id: str | None = Query(default=None),
) -> BatchLoginCheckStatusResponse:
    job = login_batch.get_job(job_id)
    if job is None:
        return BatchLoginCheckStatusResponse(
            status="idle",
            message="尚未执行批量检测",
        )
    return _job_to_status(job)


@router.get("/login-page", summary="登录页二维码/选择器诊断")
async def login_page_diagnostic(
    db: DbSession,
    key: str | None = Query(default=None, description="可选卡密，用于复用其代理出口"),
) -> dict:
    state = None
    proxy_url = None
    if key:
        normalized = key.strip().upper()
        if not _KEY_RE.match(normalized):
            raise HTTPException(status_code=400, detail="卡密格式不合规")
        card = (
            await db.execute(select(CardKey).where(CardKey.key == normalized))
        ).scalars().first()
        if card is None:
            raise HTTPException(status_code=404, detail="卡密不存在")
        state = parse_storage_state(card.login_state)
        proxy_url = proxy_pool.proxy_for_card(card)

    client = TencentClient(state, proxy=proxy_url)
    try:
        await client.start()
        image = await client.capture_login_qr()
        selectors = await client.login_page_selectors()
        page_url = client.page.url if client.page is not None else None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"登录页诊断失败: {exc}",
        ) from exc
    finally:
        await client.close()

    return {
        "page_url": page_url,
        "qr_found": bool(image),
        "qr_image": image,
        "selectors": selectors,
    }
