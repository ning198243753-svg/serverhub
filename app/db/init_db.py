import logging

from sqlalchemy import select

from app.core.config import settings
from app.db.session import Base, SessionLocal, engine
from app.models.card_key import CardKey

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


async def _migrate_sqlite(conn) -> None:
    rows = (await conn.exec_driver_sql("PRAGMA table_info(card_keys)")).fetchall()
    if rows:
        columns = {row[1] for row in rows}
        for column, ddl in SQLITE_MIGRATIONS.items():
            if column not in columns:
                logger.info("Adding column card_keys.%s", column)
                await conn.exec_driver_sql(ddl)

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
                await conn.exec_driver_sql(ddl)

    job_rows = (
        await conn.exec_driver_sql("PRAGMA table_info(purchase_jobs)")
    ).fetchall()
    if job_rows:
        job_columns = {row[1] for row in job_rows}
        if "not_before" not in job_columns:
            logger.info("Adding column purchase_jobs.not_before")
            await conn.exec_driver_sql(
                "ALTER TABLE purchase_jobs ADD COLUMN not_before DATETIME"
            )
        if "lease_token" not in job_columns:
            await conn.exec_driver_sql(
                "ALTER TABLE purchase_jobs ADD COLUMN lease_token VARCHAR(64)"
            )
        if "active_key" not in job_columns:
            await conn.exec_driver_sql(
                "ALTER TABLE purchase_jobs ADD COLUMN active_key VARCHAR(64)"
            )
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_purchase_jobs_not_before "
            "ON purchase_jobs (not_before)"
        )
        # Keep only the newest active record for each key before enforcing uniqueness.
        await conn.exec_driver_sql("UPDATE purchase_jobs SET active_key = NULL")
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
