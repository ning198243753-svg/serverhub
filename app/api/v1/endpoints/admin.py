import uuid

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import delete, func, select

from app.api.deps import DbSession, require_admin
from app.core.timeutil import now_local, to_local_iso
from app.models.card_key import CardKey, utcnow
from app.models.purchase_job import PurchaseJob as PurchaseJobRecord
from app.schemas.admin import (
    AdminKeyBatchCreate,
    AdminKeyCreate,
    AdminKeyItem,
    AdminKeyListResponse,
    AdminKeyLogsResponse,
    AdminKeyUpdate,
    AdminLoginCheckResponse,
    AdminQueueBatch,
    AdminQueueBatchesResponse,
    AdminQueueCard,
    AdminQueueSession,
    AdminSeckillConfigResponse,
    AdminSeckillConfigUpdate,
    AdminStatsResponse,
    BatchLoginCheckStartResponse,
    BatchLoginCheckStatusResponse,
)
from app.services import (
    activity,
    login_batch,
    login_checker,
    purchase_manager,
    purchase_queue,
    runtime_config,
)
from app.services.audit import log_event
from app.services.browser import USER_AGENT
from app.services.notify import notify_later
from app.services.proxy.pool import pool as proxy_pool
from app.services.tencent import (
    check_goods_available,
    parse_storage_state,
)

router = APIRouter(
    prefix="/admin/keys",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)

# 排队批次总览另起一个前缀：/admin/queue/batches。
# 不能挂在上面的 /admin/keys 下（那是卡密资源前缀，且会被 /{key_id} 吃掉）。
queue_router = APIRouter(
    prefix="/admin/queue",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)

# 抢购参数在线可调（增量）：/admin/seckill/config、/admin/seckill/reset。
# 说明：app/api/v1/router.py 里只 include 了 admin.router 与 admin.queue_router，
# 本次改动范围不包含 router.py，所以模块末尾把这三条路由**对象**直接并进
# admin.router.routes —— include_router 是按 route.path 原样复制的，
# 本 router 的 /admin 前缀已在 APIRouter(prefix=...) 阶段施加，不会被二次加前缀。
seckill_router = APIRouter(
    prefix="/admin/seckill",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)


def _new_key() -> str:
    suffix = uuid.uuid4().hex[:8].upper()
    return f"KM-2025-{suffix[:4]}-{suffix[4:]}"


def _qr_payload(key: str, key_status: str, region: str | None) -> str:
    if key_status == "未使用":
        return f"https://auth.server-hub.local/activate?key={key}"
    return f"https://auth.server-hub.local/scan?key={key}&region={region or ''}"


async def _get_or_404(db: DbSession, key_id: int) -> CardKey:
    card = await db.get(CardKey, key_id)
    if card is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="卡密记录不存在",
        )
    return card


async def _queue_meta(db: DbSession, keys: list[str]) -> dict[str, dict]:
    """批量取这批卡密的排队批次信息（一次查询，避免每行 N+1）。"""
    if not keys:
        return {}

    # 全队列顺序 → 位次：与 purchase_queue.queue_snapshot 的 queue_position 同源
    queued_keys = (
        await db.execute(
            select(PurchaseJobRecord.card_key)
            .where(PurchaseJobRecord.status == "queued")
            .order_by(
                PurchaseJobRecord.created_at.asc(),
                PurchaseJobRecord.id.asc(),
            )
        )
    ).scalars().all()
    positions = {card_key: idx for idx, card_key in enumerate(queued_keys, start=1)}

    rows = (
        await db.execute(
            select(PurchaseJobRecord)
            .where(
                PurchaseJobRecord.card_key.in_(keys),
                PurchaseJobRecord.status.in_(["queued", "running"]),
            )
            .order_by(PurchaseJobRecord.id.asc())
        )
    ).scalars().all()

    meta: dict[str, dict] = {}
    chosen: dict[str, str] = {}
    for job in rows:
        # 正常只有一条活动任务（active_key 唯一）；历史遗留多条时优先 queued
        if chosen.get(job.card_key) == "queued":
            continue
        chosen[job.card_key] = job.status
        meta[job.card_key] = {
            "batch_no": job.batch_no,
            "batch_session": job.batch_session,
            "heartbeat_at": to_local_iso(job.heartbeat_at),
            "queue_position": positions.get(job.card_key),
        }
    return meta


@router.get(
    "",
    response_model=AdminKeyListResponse,
    summary="卡密列表（分页 / 搜索 / 筛选）",
)
async def list_keys(
    db: DbSession,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    keyword: str | None = Query(default=None, description="卡密关键字"),
    key_status: str | None = Query(default=None, description="卡密状态"),
    region: str | None = Query(default=None),
    order_status: str | None = Query(default=None),
    login_status: int | None = Query(default=None, ge=0, le=1),
) -> AdminKeyListResponse:
    conditions = []
    if keyword:
        conditions.append(CardKey.key.ilike(f"%{keyword.strip()}%"))
    if key_status:
        conditions.append(CardKey.key_status == key_status)
    if region:
        conditions.append(CardKey.region == region)
    if order_status:
        conditions.append(CardKey.order_status == order_status)
    if login_status is not None:
        conditions.append(CardKey.login_status == login_status)

    total = (
        await db.execute(select(func.count()).select_from(CardKey).where(*conditions))
    ).scalar_one()

    result = await db.execute(
        select(CardKey)
        .where(*conditions)
        .order_by(CardKey.created_at.desc(), CardKey.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    cards = result.scalars().all()

    # 行内增量：批次号 / 批次场次 / 心跳 / 队列位次（旧前端忽略即可）
    meta = await _queue_meta(db, [card.key for card in cards])
    items: list[AdminKeyItem] = []
    for card in cards:
        item = AdminKeyItem.model_validate(card, from_attributes=True)
        extra = meta.get(card.key)
        if extra:
            item = item.model_copy(update=extra)
        items.append(item)

    return AdminKeyListResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=items,
    )


@router.get(
    "/export-unused",
    response_class=PlainTextResponse,
    summary="导出未使用卡密（每行一个）",
)
async def export_unused_keys(db: DbSession) -> PlainTextResponse:
    keys = (
        await db.execute(
            select(CardKey.key)
            .where(CardKey.key_status == "未使用")
            .order_by(CardKey.created_at.asc(), CardKey.id.asc())
        )
    ).scalars().all()

    content = "".join(f"{key}\n" for key in keys)
    filename = f"unused-keys-{now_local():%Y%m%d-%H%M%S}.txt"
    return PlainTextResponse(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Unused-Count": str(len(keys)),
        },
    )


@router.post(
    "/check-pending",
    response_model=BatchLoginCheckStartResponse,
    summary="批量检测所有待完成卡密的登录态",
)
async def start_pending_login_check() -> BatchLoginCheckStartResponse:
    job = await login_batch.start_batch_check()
    return BatchLoginCheckStartResponse(
        job_id=job.job_id,
        status=job.status,
        total=job.total,
        message=job.message,
    )


@router.get(
    "/check-pending/status",
    response_model=BatchLoginCheckStatusResponse,
    summary="查询批量登录态检测进度",
)
async def pending_login_check_status(
    job_id: str | None = Query(default=None),
) -> BatchLoginCheckStatusResponse:
    job = login_batch.get_job(job_id)
    if job is None:
        return BatchLoginCheckStatusResponse(
            status="idle",
            message="尚未执行批量检测",
        )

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
    "/stats",
    response_model=AdminStatsResponse,
    summary="卡密统计概览",
)
async def key_stats(db: DbSession) -> AdminStatsResponse:
    total = (await db.execute(select(func.count()).select_from(CardKey))).scalar_one()

    async def _count(condition) -> int:
        return (
            await db.execute(select(func.count()).select_from(CardKey).where(condition))
        ).scalar_one()

    by_region_rows = (
        await db.execute(
            select(CardKey.region, func.count())
            .where(CardKey.region.is_not(None))
            .group_by(CardKey.region)
        )
    ).all()

    return AdminStatsResponse(
        total=total,
        key_unused=await _count(CardKey.key_status == "未使用"),
        key_used=await _count(CardKey.key_status == "已使用"),
        login_normal=await _count(CardKey.login_status == 1),
        login_abnormal=await _count(CardKey.login_status == 0),
        order_pending=await _count(CardKey.order_status == "待完成"),
        order_paying=await _count(CardKey.order_status == "待支付"),
        order_paid=await _count(CardKey.order_status == "已支付"),
        order_failed=await _count(CardKey.order_status == "失败"),
        by_region={region: count for region, count in by_region_rows},
    )


def _activity_dict(act) -> dict:  # noqa: ANN001
    return {
        "name": act.name,
        "act_id": act.act_id,
        "activity_id": act.activity_id,
        "type": act.type,
        "activity_url": act.activity_url,
        "login_url": act.login_url,
        "do_goods_url": act.do_goods_url,
        "check_available_url": act.check_available_url,
        "vip_info_url": act.vip_info_url,
        "order_url": act.order_url,
        "goods_param": act.goods_param,
        "source": act.source,
    }


@router.get("/activity", summary="查看当前活动与商品配置")
async def get_activity() -> dict:
    result = _activity_dict(activity.current())
    # 抢购通道（browser/http）一并返回，管理后台直接展示/切换
    result["purchase_mode"] = runtime_config.purchase_mode()
    # 当前允许多少个账号同时抢（HTTP 与浏览器模式上限不同）
    result["purchase_capacity"] = purchase_queue.concurrent_capacity()
    return result


@router.post("/activity/reload", summary="重载活动配置；可同时切换抢购通道")
async def reload_activity(payload: dict | None = None) -> dict:
    """
    body 可选：
        {"mode": "browser" | "http"}
    传入 mode 时先切换抢购通道，再重载活动配置，一次调用全生效。
    """
    mode_changed = None
    if isinstance(payload, dict) and payload.get("mode"):
        try:
            mode_changed = runtime_config.set_purchase_mode(
                str(payload["mode"])
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        await log_event(
            "admin",
            "purchase_mode_change",
            f"抢购通道切换为 {mode_changed}",
            detail={"mode": mode_changed},
        )
    act = activity.reload()
    if mode_changed:
        await log_event(
            "admin",
            "activity_reload",
            f"重载活动配置: {act.name}",
            detail={"act_id": act.act_id, "activity_id": act.activity_id},
        )
    result = _activity_dict(act)
    result["purchase_mode"] = runtime_config.purchase_mode()
    result["purchase_capacity"] = purchase_queue.concurrent_capacity()
    return result


@router.post("/{key_id}/proxy/optimize", summary="开抢前出口优选（实测延迟）")
async def optimize_card_proxy(key_id: int, db: DbSession) -> dict:
    """实测各槽位延迟，把卡密绑到最快且能出网的出口。"""
    card = await _get_or_404(db, key_id)
    url, info = await proxy_pool.prepare_card_proxy(card.key)
    await db.refresh(card)
    return {
        "key": card.key,
        "proxy_url": url,
        "slot": card.proxy_slot,
        "node_id": card.proxy_node_id,
        "exit_ip": card.proxy_exit_ip,
        **info,
    }


@router.post("/activity/check", summary="活动页/商品可用性探测")
async def check_activity(
    db: DbSession,
    card_key: str | None = Query(default=None),
) -> dict:
    act = activity.current()
    if card_key:
        key = card_key.strip().upper()
        card = (
            await db.execute(select(CardKey).where(CardKey.key == key))
        ).scalars().first()
        if card is None:
            raise HTTPException(status_code=404, detail="卡密不存在")
        result = await check_goods_available(
            parse_storage_state(card.login_state),
            card.login_csrf_token,
            proxy_pool.proxy_for_card(card),
        )
        return {"activity": _activity_dict(act), "result": result}

    try:
        async with httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=True,
            trust_env=False,
        ) as client:
            response = await client.get(
                act.activity_url,
                headers={"User-Agent": USER_AGENT},
            )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=503, detail=f"活动页不可达: {exc}"
        ) from exc
    return {
        "activity": _activity_dict(act),
        "http_status": response.status_code,
        "final_url": str(response.url),
    }


@router.post(
    "/{key_id}/order/paid",
    response_model=AdminKeyItem,
    summary="确认订单已支付",
)
async def mark_order_paid(key_id: int, db: DbSession) -> AdminKeyItem:
    card = await _get_or_404(db, key_id)
    if card.order_status not in {"待支付", "已支付"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="当前订单不是待支付状态",
        )
    card.order_status = "已支付"
    card.order_paid_at = utcnow()
    card.last_error = None
    card.updated_at = utcnow()
    await db.commit()
    await db.refresh(card)
    await log_event(
        "purchase",
        "order_paid",
        f"确认订单已支付：{card.order_no or '-'}",
        key=card.key,
        detail={"order_no": card.order_no, "paid_at": str(card.order_paid_at)},
    )
    notify_later(
        "order_paid",
        f"订单已支付 {card.key}",
        f"订单号 {card.order_no or '?'}",
    )
    return AdminKeyItem.model_validate(card, from_attributes=True)


@router.post(
    "",
    response_model=AdminKeyItem,
    status_code=status.HTTP_201_CREATED,
    summary="新增卡密",
)
async def create_key(payload: AdminKeyCreate, db: DbSession) -> AdminKeyItem:
    key = (payload.key or "").strip().upper() or _new_key()

    exists = (
        await db.execute(select(CardKey.id).where(CardKey.key == key))
    ).scalar_one_or_none()
    if exists is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"卡密 {key} 已存在",
        )

    card = CardKey(
        key=key,
        key_status=payload.key_status,
        login_status=payload.login_status,
        session_time=payload.session_time,
        region=payload.region,
        order_status=payload.order_status,
        qr_payload=_qr_payload(key, payload.key_status, payload.region),
        qr_image=None,
        qr_updated_at=None,
    )
    db.add(card)
    await db.commit()
    await db.refresh(card)
    await log_event(
        "admin",
        "card_create",
        f"新增卡密 {card.key}",
        key=card.key,
        detail={"region": card.region, "order_status": card.order_status},
    )
    return AdminKeyItem.model_validate(card, from_attributes=True)


@router.post(
    "/batch",
    response_model=list[AdminKeyItem],
    status_code=status.HTTP_201_CREATED,
    summary="批量生成未使用卡密",
)
async def batch_create_keys(
    payload: AdminKeyBatchCreate,
    db: DbSession,
) -> list[AdminKeyItem]:
    cards: list[CardKey] = []
    existing = {
        row
        for row in (await db.execute(select(CardKey.key))).scalars().all()
    }

    for _ in range(payload.count):
        key = _new_key()
        while key in existing:
            key = _new_key()
        existing.add(key)

        cards.append(
            CardKey(
                key=key,
                key_status="未使用",
                login_status=payload.login_status,
                session_time=payload.session_time,
                region=payload.region,
                order_status=payload.order_status,
                qr_payload=_qr_payload(key, "未使用", payload.region),
                qr_image=None,
                qr_updated_at=None,
            )
        )

    db.add_all(cards)
    await db.commit()
    for card in cards:
        await db.refresh(card)

    await log_event(
        "admin",
        "card_batch_create",
        f"批量生成 {len(cards)} 张未使用卡密",
        detail={"count": len(cards), "region": payload.region},
    )
    return [AdminKeyItem.model_validate(card, from_attributes=True) for card in cards]


@router.patch(
    "/{key_id}",
    response_model=AdminKeyItem,
    summary="更新卡密",
)
async def update_key(
    key_id: int,
    payload: AdminKeyUpdate,
    db: DbSession,
) -> AdminKeyItem:
    card = await _get_or_404(db, key_id)

    data = payload.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(card, field, value)

    if "region" in data or "key_status" in data:
        card.qr_payload = _qr_payload(card.key, card.key_status, card.region)
        card.qr_image = None
        card.qr_updated_at = None

    if "session_time" in data or "order_status" in data or "region" in data:
        card.purchase_started_at = None

    if data.get("order_status") == "已支付":
        card.order_paid_at = card.order_paid_at or utcnow()
    elif data.get("order_status") in {"待完成", "失败"}:
        card.order_paid_at = None

    card.updated_at = utcnow()
    await db.commit()
    await db.refresh(card)
    if {"session_time", "region"} & data.keys():
        if (
            card.key_status == "已使用"
            and card.login_status == 1
            and card.login_state
            and card.order_status == "待完成"
        ):
            await purchase_queue.refresh_queued(
                card.key,
                card.session_time,
                card.region,
                proxy_pool.proxy_for_card(card),
            )
        else:
            await purchase_queue.cancel_queued(
                card.key,
                "卡密业务状态已更新，排队任务取消",
            )
    elif (
        {"key_status", "login_status", "order_status"} & data.keys()
        and (
            card.key_status != "已使用"
            or card.login_status != 1
            or card.order_status != "待完成"
            or not card.login_state
        )
    ):
        await purchase_queue.cancel_queued(
            card.key,
            "卡密业务状态已更新，排队任务取消",
        )
    await log_event(
        "admin",
        "card_update",
        f"更新卡密 {card.key}",
        key=card.key,
        detail={field: str(value) for field, value in data.items()},
    )
    return AdminKeyItem.model_validate(card, from_attributes=True)


@router.get(
    "/{key_id}/logs",
    response_model=AdminKeyLogsResponse,
    summary="查看卡密抢购日志",
)
async def key_logs(key_id: int, db: DbSession) -> AdminKeyLogsResponse:
    card = await _get_or_404(db, key_id)
    job = purchase_manager.get_job(card.key)

    return AdminKeyLogsResponse(
        key=card.key,
        status=job.status if job else "idle",
        message=job.message if job else "尚未启动抢购",
        logs=job.logs[-100:] if job else [],
        order_status=card.order_status,
        order_no=card.order_no,
        big_deal_no=card.big_deal_no,
        order_created_at=card.order_created_at,
        order_paid_at=card.order_paid_at,
        last_error=card.last_error,
        login_state_expires_at=card.login_state_expires_at,
        login_checked_at=card.login_checked_at,
        login_invalid_at=card.login_invalid_at,
        login_check_count=card.login_check_count,
        login_valid_seconds=card.login_valid_seconds,
        purchase_started_at=card.purchase_started_at,
    )


@router.post(
    "/{key_id}/login/check",
    response_model=AdminLoginCheckResponse,
    summary="立即检测卡密登录态",
)
async def check_login_state(
    key_id: int,
    db: DbSession,
) -> AdminLoginCheckResponse:
    card = await _get_or_404(db, key_id)
    if not card.login_state:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该卡密尚未保存登录态，请先扫码登录",
        )

    result = await login_checker.check_card(card.id)
    return AdminLoginCheckResponse(**result)


@router.delete(
    "/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除卡密",
)
async def delete_key(key_id: int, db: DbSession) -> None:
    card = await _get_or_404(db, key_id)
    key = card.key
    await db.execute(delete(CardKey).where(CardKey.id == card.id))
    await db.commit()
    await log_event("admin", "card_delete", f"删除卡密 {key}", key=key)


@queue_router.get(
    "/batches",
    response_model=AdminQueueBatchesResponse,
    summary="排队批次总览（场次 → 批次 → 卡密）",
)
async def queue_batches(db: DbSession) -> AdminQueueBatchesResponse:
    """运维视角：本场 5 张是谁、下一场是谁。

    数据来源只有 `purchase_jobs.status='queued'`：running/终态任务不再占位，
    把它算进批次会让「本场还剩几个名额」失真。没有批次信息的排队任务
    （升级前老任务、名额不足等后续场次的）单列在 `unassigned`。
    """
    rows = (
        await db.execute(
            select(PurchaseJobRecord)
            .where(PurchaseJobRecord.status == "queued")
            .order_by(
                PurchaseJobRecord.batch_session.asc(),
                PurchaseJobRecord.batch_no.asc(),
                PurchaseJobRecord.created_at.asc(),
                PurchaseJobRecord.id.asc(),
            )
        )
    ).scalars().all()

    grouped: dict[str, dict[int, list[AdminQueueCard]]] = {}
    unassigned: list[AdminQueueCard] = []
    for job in rows:
        card = AdminQueueCard(
            key=job.card_key,
            job_id=job.id,
            region=job.region,
            status=job.status,
        )
        if not job.batch_session:
            unassigned.append(card)
            continue
        grouped.setdefault(job.batch_session, {}).setdefault(
            int(job.batch_no or 1), []
        ).append(card)

    sessions = [
        AdminQueueSession(
            session=session,
            batches=[
                AdminQueueBatch(
                    batch_no=batch_no,
                    count=len(cards),
                    cards=cards,
                    ready_at=purchase_queue.scheduled_at_text(
                        purchase_queue.batch_ready_at(session, batch_no)
                    ),
                )
                for batch_no, cards in sorted(batches.items())
            ],
        )
        for session, batches in sorted(grouped.items())
    ]
    return AdminQueueBatchesResponse(
        batch_size=purchase_queue.batch_size(),
        capacity_per_session=purchase_queue.session_capacity(),
        sessions=sessions,
        unassigned=unassigned,
    )


# ---------------------------------------------------------------------------
# G 期增量：抢购参数在线可调（立即生效，不用改 .env、不用重启）
# 白名单 / 校验 / 持久化 / 热应用全部在 app/services/runtime_config.py，
# 这里只做 HTTP 适配：非法值 → 400（整批拒绝，半批不生效）。
# ---------------------------------------------------------------------------
@seckill_router.get(
    "/config",
    response_model=AdminSeckillConfigResponse,
    summary="查看抢购可调参数（当前生效值 / 默认值 / 白名单 / 来源）",
)
async def get_seckill_config() -> AdminSeckillConfigResponse:
    """`values` 是当前**生效值**：有运行时覆盖用覆盖值，否则用 env/默认值。"""
    return AdminSeckillConfigResponse(**runtime_config.describe())


@seckill_router.patch(
    "/config",
    response_model=AdminSeckillConfigResponse,
    summary="在线调整抢购参数（校验 → 原子落盘 → 立即生效）",
)
async def patch_seckill_config(
    payload: AdminSeckillConfigUpdate,
) -> AdminSeckillConfigResponse:
    """一组键值一起提交：任何一个键类型/范围不合法 → 整批 400，谁都不生效。

    合法则写入 `data/runtime.json` 的 `"seckill"` 子对象，并把新值
    `setattr(settings, ...)` —— 抢购代码是调用时读 `settings.*`，下一次调用即生效。
    """
    try:
        runtime_config.update_values(payload.values)
    except runtime_config.ConfigValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": str(exc), "problems": exc.problems},
        ) from exc

    await log_event(
        "admin",
        "seckill_config_update",
        "在线调整抢购参数：" + ", ".join(sorted(payload.values)),
        detail={str(key): str(value) for key, value in payload.values.items()},
    )
    return AdminSeckillConfigResponse(**runtime_config.describe())


@seckill_router.post(
    "/reset",
    response_model=AdminSeckillConfigResponse,
    summary="恢复默认（清空运行时覆盖，回到 env/默认值）",
)
async def reset_seckill_config(
    include_purchase_mode: bool = Query(
        default=True,
        description="是否连 purchase_mode（抢购通道）一起恢复默认",
    ),
) -> AdminSeckillConfigResponse:
    runtime_config.reset(include_purchase_mode=include_purchase_mode)
    await log_event(
        "purchase_mode" if include_purchase_mode else "admin",
        "seckill_config_reset",
        "抢购参数恢复默认"
        + ("（含抢购通道）" if include_purchase_mode else "（保留抢购通道）"),
    )
    return AdminSeckillConfigResponse(**runtime_config.describe())


# /admin/seckill/* 由 app/api/v1/router.py 显式 include_router(admin.seckill_router)
# 挂载（与 admin.queue_router 同样的方式），这里不再手工 extend routes。
