import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.api.v1.router import api_router
from app.core.config import settings
from app.core.logging_conf import setup_logging
from app.core.timeutil import check_timezone

# 必须最先初始化日志，后续模块的 logger 才能落到文件
setup_logging()

from app.db.init_db import init_db  # noqa: E402
from app.db.session import engine  # noqa: E402
from app.services import (  # noqa: E402
    login_batch,
    login_checker,
    login_manager,
    purchase_manager,
    purchase_queue,
)
from app.services.audit import log_event  # noqa: E402
from app.services.browser_pool import pool as browser_pool  # noqa: E402
from app.services.proxy.pool import pool as proxy_pool  # noqa: E402
from app.services.scheduler import scheduler  # noqa: E402
from app.services.secretbox import encryption_enabled  # noqa: E402
from app.services.tencent import (  # noqa: E402
    aclose_fanout_clients,
    aclose_shared_clients,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting %s (env=%s)", settings.app_name, settings.app_env)
    timezone_ok, offset = check_timezone()
    if not timezone_ok:
        logger.error(
            "服务器时区偏移 %+dh 与 APP_TIMEZONE=%s 不一致，场次时间可能整体错位",
            offset,
            settings.app_timezone,
        )
    if not encryption_enabled():
        logger.warning(
            "未配置 LOGIN_STATE_KEY，login_state（账号 Cookie）将以明文写入数据库"
        )
    # 配置之间的一致性：这些组合配错不会抛异常，只会让任务注定失败
    for problem in settings.runtime_warnings():
        logger.error("配置不一致：%s", problem)
    if not settings.admin_token:
        if settings.is_dev:
            logger.warning("未配置 ADMIN_TOKEN，管理后台接口当前无鉴权（dev 环境放行）")
        else:
            logger.error(
                "未配置 ADMIN_TOKEN，但 app_env=%s：管理接口将全部返回 503。"
                "请在 .env 里设置 ADMIN_TOKEN",
                settings.app_env,
            )
    await init_db()
    await log_event(
        "system",
        "app_start",
        f"{settings.app_name} 启动（env={settings.app_env}）",
    )
    await scheduler.start()
    await purchase_queue.worker.start()
    await login_checker.checker.start()
    if settings.proxy_enabled:
        # 启动即重建代理池：DB 里的槽位端口在容器重启后已失效，
        # 越早拉起 sing-box，客户第一次点击登录受阻的时间越短。
        proxy_pool.start_refresh()
        # sing-box 会自己挂掉（节点超时/进程退出）。没有守护时，
        # HTTP 通道和登录检测会一直「未能确认」，所以必须有看门狗。
        proxy_pool.start_watchdog()
    yield
    await proxy_pool.stop_watchdog()
    await login_checker.checker.stop()
    await login_batch.shutdown()
    await purchase_queue.worker.stop()
    await scheduler.stop()
    await login_manager.shutdown()
    await purchase_manager.shutdown()
    await browser_pool.shutdown()
    # 常驻 httpx 连接池（上游单发接口 / 齐射出口）不显式关闭会在事件循环结束时
    # 刷一堆「Unclosed client session」告警，也可能拖住 uvloop 的退出
    await aclose_shared_clients()
    await aclose_fanout_clients()
    await engine.dispose()
    logger.info("Shutdown complete")


def create_app() -> FastAPI:
    docs_enabled = settings.is_dev or settings.enable_docs
    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        debug=settings.debug,
        lifespan=lifespan,
        # 生产默认不暴露 OpenAPI：/docs 会把全部管理接口、参数结构、示例一次性公开，
        # 对公网暴露的服务等于顺手送了一份接口清单（含 proxy/key 管理的入参）
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(api_router, prefix=settings.api_v1_prefix)

    # 前端静态托管（单端口部署）：存在 dist 时由后端直接提供 UI 与 SPA 路由
    front_dist = Path(settings.front_dist_dir)
    if not front_dist.is_absolute():
        front_dist = Path(__file__).resolve().parents[1] / front_dist
    index_file = front_dist / "index.html"
    if index_file.is_file():
        app.mount(
            "/assets",
            StaticFiles(directory=front_dist / "assets"),
            name="assets",
        )

        @app.get("/{full_path:path}", include_in_schema=False)
        async def spa(full_path: str):
            """静态文件优先，其余交给 index.html 处理前端路由。"""
            candidate = (front_dist / full_path).resolve()
            if (
                full_path
                and candidate.is_file()
                and front_dist.resolve() in candidate.parents
            ):
                return FileResponse(candidate)
            return FileResponse(index_file)

        logger.info("前端静态托管已启用: %s", front_dist)
    else:
        @app.get("/", tags=["root"], summary="Root")
        async def root() -> dict[str, str]:
            return {
                "app": settings.app_name,
                "version": __version__,
                "docs": "/docs",
            }

    return app


app = create_app()
