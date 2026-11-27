from fastapi import APIRouter

from app.api.v1.endpoints import admin, checks, health, items, keys, logs, proxy

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(items.router)
api_router.include_router(keys.router)
api_router.include_router(admin.router)
api_router.include_router(admin.queue_router)
api_router.include_router(admin.seckill_router)
api_router.include_router(checks.router)
api_router.include_router(logs.router)
api_router.include_router(proxy.router)
