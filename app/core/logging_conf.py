"""部署级日志配置：控制台 + 按天滚动文件。

- 控制台：跟随 uvicorn 输出，容器里 docker logs 直接看；
- 文件：logs/app.log 按天滚动、保留 LOG_RETENTION_DAYS 天，服务器上排查历史问题用；
- 第三方库（aiosqlite/sqlalchemy/httpx/playwright）压到 WARNING，避免淹没关键日志；
- job.log / log_event 的业务日志全部走这里，与数据库操作日志双轨互为备份。
"""

import logging
import logging.handlers
import sys
from pathlib import Path

from app.core.config import settings

logger = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"


def _log_dir() -> Path:
    path = Path(settings.log_dir)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    path.mkdir(parents=True, exist_ok=True)
    return path


def setup_logging() -> None:
    level = logging.DEBUG if settings.debug else logging.INFO

    root = logging.getLogger()
    root.setLevel(level)
    # 避免重复初始化（uvicorn --reload 会重复 import）
    if getattr(root, "_serverhub_configured", False):
        return
    root._serverhub_configured = True  # type: ignore[attr-defined]

    formatter = logging.Formatter(_LOG_FORMAT)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    console.setLevel(level)
    root.addHandler(console)

    log_file = _log_dir() / "app.log"
    file_handler = logging.handlers.TimedRotatingFileHandler(
        log_file,
        when="midnight",
        backupCount=settings.log_retention_days,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(level)
    root.addHandler(file_handler)

    # 压制第三方库噪音（尤其 DEBUG 模式下的 aiosqlite / sqlalchemy echo）
    for noisy in (
        "aiosqlite",
        "sqlalchemy.engine",
        "httpx",
        "httpcore",
        "asyncio",
        "websockets",
        "playwright",
        "urllib3",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    # uvicorn 的日志并入同一格式
    for uv_name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        uv_logger = logging.getLogger(uv_name)
        uv_logger.handlers.clear()
        uv_logger.propagate = True

    logger.info(
        "日志初始化完成: level=%s, file=%s (保留 %s 天)",
        logging.getLevelName(level),
        log_file,
        settings.log_retention_days,
    )
