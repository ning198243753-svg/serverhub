from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select

from app.api.deps import DbSession, require_admin
from app.models.operation_log import OperationLog
from app.schemas.admin import AdminLogItem, AdminLogListResponse

router = APIRouter(
    prefix="/admin/logs",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)


@router.get(
    "",
    response_model=AdminLogListResponse,
    summary="查询全局操作日志",
)
async def list_logs(
    db: DbSession,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    level: str | None = Query(default=None),
    category: str | None = Query(default=None),
    keyword: str | None = Query(default=None),
    key: str | None = Query(default=None, description="卡密编号"),
) -> AdminLogListResponse:
    conditions = []
    if level:
        conditions.append(OperationLog.level == level)
    if category:
        conditions.append(OperationLog.category == category)
    if key:
        conditions.append(OperationLog.card_key == key.strip().upper())
    if keyword:
        pattern = f"%{keyword.strip()}%"
        conditions.append(
            or_(
                OperationLog.message.ilike(pattern),
                OperationLog.action.ilike(pattern),
                OperationLog.detail.ilike(pattern),
            )
        )

    total = (
        await db.execute(
            select(func.count()).select_from(OperationLog).where(*conditions)
        )
    ).scalar_one()

    rows = (
        await db.execute(
            select(OperationLog)
            .where(*conditions)
            .order_by(OperationLog.created_at.desc(), OperationLog.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()

    return AdminLogListResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=[AdminLogItem.model_validate(row, from_attributes=True) for row in rows],
    )
