import logging

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.db.session import Base, SessionLocal, engine
from app.models.card_key import CardKey

# 显式导入 = 显式注册模型：create_all 只建「已导入模型」的表。
# 少这两行时，只跑 init_db() 的进程（迁移脚本 / 首次部署）会因为 models 包
# 还没被别处 import 而漏建 purchase_jobs、operation_logs，后续补列与建索引
# 全部落在不存在的表上。
from app.models.operation_log import OperationLog  # noqa: F401
from app.models.purchase_job import PurchaseJob  # noqa: F401

logger = logging.getLogger(__name__)

INITIAL_KEYS = [
    {
        "key": "KM-2025-SH01-8888",
        "key_status": "已使用",
        "login_status": 1,
        "session_time": "2025-05-20 10:00",
        "region": "上海",
        "order_status": "待完成",
        "qr_payload": "https://auth.server-hub.local/scan?key=KM-2025-SH01-8888&region=sh",
    },
    {
        "key": "KM-2025-BJ02-9999",
        "key_status": "已使用",
        "login_status": 1,
        "session_time": "2025-05-20 15:00",
        "region": "北京",
        "order_status": "待支付",
        "qr_payload": "https://auth.server-hub.local/scan?key=KM-2025-BJ02-9999&region=bj",
    },
    {
        "key": "KM-2025-GZ03-6666",
        "key_status": "已使用",
        "login_status": 0,
        "session_time": "2025-05-21 10:00",
        "region": "广州",
        "order_status": "失败",
        "qr_payload": "https://auth.server-hub.local/scan?key=KM-2025-GZ03-6666&region=gz",
    },
    {
        "key": "KM-2025-UN01-0001",
        "key_status": "未使用",
        "qr_payload": "https://auth.server-hub.local/activate?key=KM-2025-UN01-0001",
    },
    {
        "key": "KM-2025-UN01-0002",
        "key_status": "未使用",
        "qr_payload": "https://auth.server-hub.local/activate?key=KM-2025-UN01-0002",
    },
]

# 旧库增量迁移（SQLite）
SQLITE_MIGRATIONS = {
    "key_status": (
        "ALTER TABLE card_keys ADD COLUMN key_status VARCHAR(16) "
        "NOT NULL DEFAULT '未使用'"
    ),
    "qr_payload": "ALTER TABLE card_keys ADD COLUMN qr_payload VARCHAR(512)",
    "qr_image": "ALTER TABLE card_keys ADD COLUMN qr_image TEXT",
    "qr_updated_at": "ALTER TABLE card_keys ADD COLUMN qr_updated_at DATETIME",
    "login_state": "ALTER TABLE card_keys ADD COLUMN login_state TEXT",
    "login_csrf_token": (
        "ALTER TABLE card_keys ADD COLUMN login_csrf_token VARCHAR(128)"
    ),
    "login_state_updated_at": (
        "ALTER TABLE card_keys ADD COLUMN login_state_updated_at DATETIME"
    ),
    "login_state_expires_at": (
        "ALTER TABLE card_keys ADD COLUMN login_state_expires_at DATETIME"
    ),
    "login_checked_at": "ALTER TABLE card_keys ADD COLUMN login_checked_at DATETIME",
    "login_invalid_at": "ALTER TABLE card_keys ADD COLUMN login_invalid_at DATETIME",
    "login_check_count": (
        "ALTER TABLE card_keys ADD COLUMN login_check_count INTEGER "
        "NOT NULL DEFAULT 0"
    ),
    "login_valid_seconds": (
        "ALTER TABLE card_keys ADD COLUMN login_valid_seconds INTEGER"
    ),
    "proxy_node_id": "ALTER TABLE card_keys ADD COLUMN proxy_node_id INTEGER",
    "proxy_slot": "ALTER TABLE card_keys ADD COLUMN proxy_slot INTEGER",
    "proxy_port": "ALTER TABLE card_keys ADD COLUMN proxy_port INTEGER",
    "proxy_exit_ip": "ALTER TABLE card_keys ADD COLUMN proxy_exit_ip VARCHAR(64)",
    "proxy_assigned_at": (
        "ALTER TABLE card_keys ADD COLUMN proxy_assigned_at DATETIME"
    ),
    "purchase_started_at": (
        "ALTER TABLE card_keys ADD COLUMN purchase_started_at DATETIME"
    ),
    "order_no": "ALTER TABLE card_keys ADD COLUMN order_no VARCHAR(64)",
    "big_deal_no": "ALTER TABLE card_keys ADD COLUMN big_deal_no VARCHAR(64)",
    "order_created_at": (
        "ALTER TABLE card_keys ADD COLUMN order_created_at DATETIME"
    ),
    "order_paid_at": "ALTER TABLE card_keys ADD COLUMN order_paid_at DATETIME",
    "last_error": "ALTER TABLE card_keys ADD COLUMN last_error TEXT",
    "updated_at": (
        "ALTER TABLE card_keys ADD COLUMN updated_at DATETIME "
        "NOT NULL DEFAULT '2025-01-01 00:00:00'"
    ),
}


async def _add_column(
    conn,
    table: str,
    column: str,
    ddl: str,
) -> None:
    """补列；多 worker 同时启动时容忍 duplicate column。"""
    try:
        await conn.exec_driver_sql(ddl)
    except OperationalError:
        logger.warning(
            "补列 %s.%s 已被其他进程执行，跳过", table, column, exc_info=True
        )


# 增量索引清单：(索引名, 表名, 列定义)。
#
# 全部用 `CREATE INDEX IF NOT EXISTS`，所以「每次启动都跑」是安全的：
# 已存在则零改动 —— 不重建、不锁表、不碰数据，多 worker 并发启动也不会互相打断。
#
# 命名注意：模型的列带 index=True 时，create_all 会建出 `ix_<table>_<column>`。
# 下面凡是单列且同名的条目（batch_session / heartbeat_at / session_time /
# order_status）与它们**同名同列**，IF NOT EXISTS 直接命中已有索引，不会出现
# 「两个名字指同一列」的重复索引；组合索引用的是独立名字，与它们不冲突，
# 也和 uq_purchase_jobs_active_key 这个唯一索引完全分开。
SQLITE_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("ix_purchase_jobs_batch_session", "purchase_jobs", "batch_session"),
    ("ix_purchase_jobs_heartbeat_at", "purchase_jobs", "heartbeat_at"),
    # 领取任务的热路径：status + not_before 过滤，created_at 排序取前 N
    (
        "ix_purchase_jobs_status_not_before_created",
        "purchase_jobs",
        "status, not_before, created_at",
    ),
    # 单卡密历史查询（任务详情 / 重试记录）
    (
        "ix_purchase_jobs_card_key_status_created",
        "purchase_jobs",
        "card_key, status, created_at",
    ),
    ("ix_card_keys_session_time", "card_keys", "session_time"),
    ("ix_card_keys_order_status", "card_keys", "order_status"),
    ("ix_operation_logs_category_created", "operation_logs", "category, created_at"),
    ("ix_operation_logs_card_key_created", "operation_logs", "card_key, created_at"),
)


async def _ensure_indexes(conn) -> None:
    """建增量索引（幂等）。

    表不存在时不阻断启动：老库里可能确实还没有某张表（已被别的迁移改名 /
    只导入了部分模型），此时 create_all 会负责建表，下一轮启动再补索引。
    """
    for name, table, columns in SQLITE_INDEXES:
        try:
            await conn.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({columns})"
            )
        except OperationalError as exc:
            logger.warning("建索引 %s 失败（表 %s 可能不存在），跳过: %s", name, table, exc)


async def _migrate_sqlite(conn) -> None:
    rows = (await conn.exec_driver_sql("PRAGMA table_info(card_keys)")).fetchall()
    if rows:
        columns = {row[1] for row in rows}
        for column, ddl in SQLITE_MIGRATIONS.items():
            if column not in columns:
                logger.info("Adding column card_keys.%s", column)
                await _add_column(conn, "card_keys", column, ddl)

    proxy_rows = (
        await conn.exec_driver_sql("PRAGMA table_info(proxy_nodes)")
    ).fetchall()
    if proxy_rows:
        proxy_columns = {row[1] for row in proxy_rows}
        for column, ddl in {
            "slot_index": "ALTER TABLE proxy_nodes ADD COLUMN slot_index INTEGER",
            "slot_port": "ALTER TABLE proxy_nodes ADD COLUMN slot_port INTEGER",
        }.items():
            if column not in proxy_columns:
                logger.info("Adding column proxy_nodes.%s", column)
                await _add_column(conn, "proxy_nodes", column, ddl)

    job_rows = (
        await conn.exec_driver_sql("PRAGMA table_info(purchase_jobs)")
    ).fetchall()
    if job_rows:
        job_columns = {row[1] for row in job_rows}
        for column, ddl in {
            "not_before": (
                "ALTER TABLE purchase_jobs ADD COLUMN not_before DATETIME"
            ),
            "lease_token": (
                "ALTER TABLE purchase_jobs ADD COLUMN lease_token VARCHAR(64)"
            ),
            "active_key": (
                "ALTER TABLE purchase_jobs ADD COLUMN active_key VARCHAR(64)"
            ),
            # ---- 二期：分批 + 执行中心跳 ----
            # 只加列，不给默认值、不回填：老任务保持 NULL，语义等价于
            # 「没有分批信息 / 没有心跳」，由代码里的双路判定各自兜底。
            "batch_session": (
                "ALTER TABLE purchase_jobs ADD COLUMN batch_session VARCHAR(32)"
            ),
            "batch_no": "ALTER TABLE purchase_jobs ADD COLUMN batch_no INTEGER",
            "heartbeat_at": (
                "ALTER TABLE purchase_jobs ADD COLUMN heartbeat_at DATETIME"
            ),
        }.items():
            if column not in job_columns:
                logger.info("Adding column purchase_jobs.%s", column)
                await _add_column(conn, "purchase_jobs", column, ddl)
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_purchase_jobs_not_before "
            "ON purchase_jobs (not_before)"
        )

        # 下面几条语句会「把重复任务判 failed、把 active_key 全表置空再回填」，
        # 属于破坏性迁移，只在唯一索引还不存在时执行一次。
        # 每次启动都跑会在滚动重启时与正在入队的 worker 抢写，
        # 甚至让重建唯一索引撞 IntegrityError 直接启动失败。
        index_names = {
            row[1]
            for row in (
                await conn.exec_driver_sql("PRAGMA index_list(purchase_jobs)")
            ).fetchall()
        }
        if "uq_purchase_jobs_active_key" not in index_names:
            logger.info(
                "迁移 purchase_jobs：清理重复活动任务并建立唯一索引（仅本次）"
            )
            # Keep only the newest active record for each key before enforcing uniqueness.
            await conn.exec_driver_sql(
                "UPDATE purchase_jobs SET active_key = NULL "
                "WHERE active_key IS NOT NULL"
            )
            await conn.exec_driver_sql(
                "UPDATE purchase_jobs SET status = 'failed', "
                "message = '重复活动任务已清理', "
                "last_error = '重复活动任务已清理', finished_at = CURRENT_TIMESTAMP "
                "WHERE status IN ('queued', 'running') AND id NOT IN ("
                "SELECT MAX(id) FROM purchase_jobs WHERE status IN ('queued', 'running') "
                "GROUP BY card_key)"
            )
            await conn.exec_driver_sql(
                "UPDATE purchase_jobs SET active_key = card_key "
                "WHERE status IN ('queued', 'running')"
            )
            await conn.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_purchase_jobs_active_key "
                "ON purchase_jobs (active_key)"
            )

    # 最后统一补索引：必须在「补列」之后（否则组合索引引用的新列还不存在），
    # 并且放在 job_rows 判空之外 —— card_keys / operation_logs 的索引与
    # purchase_jobs 是否存在无关。全部 IF NOT EXISTS，重复启动零副作用。
    await _ensure_indexes(conn)


async def init_db() -> None:
    """建表、增量补列并预置演示数据"""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if engine.dialect.name == "sqlite":
            await _migrate_sqlite(conn)

    async with SessionLocal() as session:
        existing = (
            await session.execute(select(CardKey).limit(1))
        ).scalars().first()
        if not existing and settings.seed_demo_keys:
            logger.info("Seeding demo card keys...")
            session.add_all(CardKey(**item) for item in INITIAL_KEYS)
            await session.commit()
