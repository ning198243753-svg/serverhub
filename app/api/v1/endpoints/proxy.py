from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from app.api.deps import DbSession, require_admin
from app.models.proxy_node import ProxyNode
from app.schemas.proxy import (
    ProxyNodeItem,
    ProxyRefreshResponse,
    ProxyStatusResponse,
)
from app.services.proxy.pool import pool

router = APIRouter(
    prefix="/admin/proxy",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)


@router.get("/status", response_model=ProxyStatusResponse)
async def proxy_status() -> ProxyStatusResponse:
    return ProxyStatusResponse(**await pool.status())


@router.post("/refresh", response_model=ProxyRefreshResponse)
async def refresh_proxy() -> ProxyRefreshResponse:
    if not pool.enabled:
        return ProxyRefreshResponse(
            started=False,
            message="代理池未启用，请先配置 PROXY_ENABLED 与订阅地址",
            status=ProxyStatusResponse(**await pool.status()),
        )
    # 手动刷新显式 force：管理员主动操作优先于「临近开抢不刷新」的守卫，
    # 但必须告知会短暂中断出口（sing-box 会重启）。
    started = pool.start_refresh(force=True)
    message = (
        "已开始刷新代理池（会短暂重启 sing-box，建议避开开抢前 3 分钟）"
        if started
        else "已有刷新任务在运行，本次请求已排队（结束后会自动补跑一轮）"
    )
    return ProxyRefreshResponse(
        started=True,
        message=message,
        status=ProxyStatusResponse(**await pool.status()),
    )


@router.post("/repair")
async def repair_proxy_slots() -> dict:
    """逐槽实测并自动换掉不通的出口（不重启 sing-box，不会断流）。

    比 refresh 轻得多：开抢前随时可以点，用来把可用出口从 3/10 拉到 10/10。
    """
    if not pool.enabled:
        return {"ok": False, "message": "代理池未启用"}
    result = await pool.repair_slots()
    if result.get("skipped") == "refreshing":
        return {"ok": False, "message": "代理池正在刷新，稍后再试", **result}
    return {"ok": True, "message": "槽位修复完成", **result}



@router.get("/nodes", response_model=list[ProxyNodeItem])
async def proxy_nodes(
    db: DbSession,
    healthy_only: bool = Query(default=False),
    limit: int = Query(default=200, ge=1, le=500),
) -> list[ProxyNodeItem]:
    query = select(ProxyNode).order_by(
        ProxyNode.healthy.desc(), ProxyNode.latency_ms.asc()
    ).limit(limit)
    if healthy_only:
        query = query.where(ProxyNode.healthy.is_(True))
    nodes = (await db.execute(query)).scalars().all()
    return [
        ProxyNodeItem(
            id=node.id,
            tag=node.tag,
            name=node.name,
            scheme=node.scheme,
            host=node.host,
            port=node.port,
            exit_ip=node.exit_ip,
            country=node.country,
            latency_ms=node.latency_ms,
            success_count=node.success_count,
            fail_count=node.fail_count,
            healthy=node.healthy,
            last_checked_at=node.last_checked_at,
            last_error=node.last_error,
        )
        for node in nodes
    ]
