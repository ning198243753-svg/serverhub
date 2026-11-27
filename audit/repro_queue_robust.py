"""repro_queue_robust.py — 二期加固离线回归（不联网、不占端口）。

覆盖本轮三件事：
  E-1 init_db 增量迁移：老库补 batch_session / batch_no / heartbeat_at 三列，
      建 8 条增量索引，重复启动幂等且不丢数据；首启新库（create_all）同样安全。
  E-2 purchase_manager 执行中心跳：running 任务持续刷新 heartbeat_at，
      不会被 recover_stale 当僵尸回收；心跳停掉后才被回收；写库失败不打断任务。
  E-3 recover_stale 的判定边界：protect_ids 保护本进程任务、分批任务不按过期
      场次判失败（交给 assign_batches 顺延）、无分批信息的历史任务保留原行为。

用法：
  cd /e/project/serverhub-audit
  .venv/Scripts/python.exe audit/repro_queue_robust.py
退出码 0 = 全绿；1 = 有 FAIL（列出明细）。
跑完会删除 data/_audit_robust.db 与 data/_audit_robust_fresh.db。
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import sys
from datetime import timedelta

try:  # 控制台中文
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "_audit_robust.db"
FRESH_DB_PATH = DATA_DIR / "_audit_robust_fresh.db"


def _purge(path: pathlib.Path) -> None:
    """删库，连 WAL/SHM 一起删，避免上一轮残留影响断言。"""
    for suffix in ("", "-wal", "-shm"):
        candidate = pathlib.Path(f"{path}{suffix}")
        if candidate.exists():
            candidate.unlink()


for _path in (DB_PATH, FRESH_DB_PATH):
    _purge(_path)

# 必须在 import app.* 之前：config / session 都在模块导入时读环境变量
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB_PATH.as_posix()}"
os.environ["APP_TIMEZONE"] = "Asia/Shanghai"
os.environ["PURCHASE_WORKER_ENABLED"] = "false"
os.environ["PROXY_ENABLED"] = "false"
os.environ["SEED_DEMO_KEYS"] = "false"

sys.path.insert(0, str(ROOT))

import logging  # noqa: E402

from sqlalchemy import delete, select  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.db import init_db as idb  # noqa: E402
from app.db.session import Base, SessionLocal, engine  # noqa: E402
from app.models.card_key import CardKey, utcnow  # noqa: E402
from app.models.purchase_job import PurchaseJob  # noqa: E402
from app.services import purchase_manager as pm  # noqa: E402
from app.services import purchase_queue as q  # noqa: E402

logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
logging.basicConfig(level=logging.CRITICAL)

RESULTS: list[tuple[str, bool, str]] = []

# 老库（二期之前）应当缺失的列
LEGACY_MISSING_COLUMNS = {
    "not_before": "DATETIME",
    "lease_token": "VARCHAR(64)",
    "active_key": "VARCHAR(64)",
    "batch_session": "VARCHAR(32)",
    "batch_no": "INTEGER",
    "heartbeat_at": "DATETIME",
}

# 二期新增的三列（任务显式要求断言的部分）
NEW_COLUMNS = {
    "batch_session": "VARCHAR(32)",
    "batch_no": "INTEGER",
    "heartbeat_at": "DATETIME",
}

# 二期要求的 8 条增量索引（名字 -> 期望列顺序）
EXPECTED_INDEXES = {
    "ix_purchase_jobs_batch_session": ("batch_session",),
    "ix_purchase_jobs_heartbeat_at": ("heartbeat_at",),
    "ix_purchase_jobs_status_not_before_created": (
        "status",
        "not_before",
        "created_at",
    ),
    "ix_purchase_jobs_card_key_status_created": ("card_key", "status", "created_at"),
    "ix_card_keys_session_time": ("session_time",),
    "ix_card_keys_order_status": ("order_status",),
    "ix_operation_logs_category_created": ("category", "created_at"),
    "ix_operation_logs_card_key_created": ("card_key", "created_at"),
}

# 二期之前的老 purchase_jobs：没有 not_before / lease_token / active_key / 分批 / 心跳
LEGACY_JOBS_DDL = """
CREATE TABLE purchase_jobs (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    card_key VARCHAR(64) NOT NULL,
    status VARCHAR(16) NOT NULL,
    worker_id VARCHAR(64),
    session_time VARCHAR(32),
    region VARCHAR(32),
    proxy_url VARCHAR(255),
    message TEXT NOT NULL,
    order_status VARCHAR(32),
    order_no VARCHAR(64),
    big_deal_no VARCHAR(64),
    last_error TEXT,
    created_at DATETIME NOT NULL,
    started_at DATETIME,
    finished_at DATETIME
)
"""


def check(name: str, cond: object, detail: str = "") -> None:
    ok = bool(cond)
    RESULTS.append((name, ok, detail))
    line = f"[{'PASS' if ok else 'FAIL'}] {name}"
    if detail and not ok:
        line += f"   -> {detail}"
    print(line)


# --------------------------- PRAGMA 读取工具 ---------------------------


async def table_info(conn, table: str) -> dict[str, str]:
    """列名 -> 声明类型（大写）；表不存在时返回空 dict。"""
    rows = (await conn.exec_driver_sql(f"PRAGMA table_info({table})")).fetchall()
    return {row[1]: (row[2] or "").upper() for row in rows}


async def index_map(conn, table: str) -> dict[str, tuple[str, ...]]:
    """索引名 -> 列顺序（按 seqno 排）；含 SQLite 自动索引。"""
    rows = (await conn.exec_driver_sql(f"PRAGMA index_list({table})")).fetchall()
    out: dict[str, tuple[str, ...]] = {}
    for row in rows:
        name = row[1]
        info = (
            await conn.exec_driver_sql(f"PRAGMA index_info({name})")
        ).fetchall()
        out[name] = tuple(item[2] for item in sorted(info, key=lambda r: r[0]))
    return out


async def index_map_all(conn) -> dict[str, tuple[str, ...]]:
    """三张表的索引合并成一张表：索引名 -> 列顺序。"""
    merged: dict[str, tuple[str, ...]] = {}
    for table in ("purchase_jobs", "card_keys", "operation_logs"):
        merged.update(await index_map(conn, table))
    return merged


# --------------------------- DB 小工具 ---------------------------


async def wipe_jobs() -> None:
    async with SessionLocal() as db:
        await db.execute(delete(PurchaseJob))
        await db.commit()  # 少这一行 DELETE 会在 session 关闭时回滚，行会累积到后续用例


async def add_job(**kwargs) -> int:
    async with SessionLocal() as db:
        row = PurchaseJob(**kwargs)
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return row.id


async def fetch_job(job_id: int) -> PurchaseJob | None:
    async with SessionLocal() as db:
        return (
            await db.execute(select(PurchaseJob).where(PurchaseJob.id == job_id))
        ).scalars().first()


async def legacy_rows() -> list[tuple]:
    async with engine.connect() as conn:
        result = await conn.exec_driver_sql(
            "SELECT id, card_key, status, message, created_at FROM purchase_jobs "
            "ORDER BY id"
        )
        return [tuple(r) for r in result.fetchall()]


# --------------------------- E-1 迁移 ---------------------------


async def seed_legacy_db() -> None:
    """手搓一张「没有二期新列」的老表，并塞两条历史任务。"""
    async with engine.begin() as conn:
        await conn.exec_driver_sql(LEGACY_JOBS_DDL)
        await conn.exec_driver_sql(
            "INSERT INTO purchase_jobs "
            "(id, card_key, status, message, created_at, session_time) "
            "VALUES (1, 'K-OLD-A', 'queued', '排队中', '2025-01-01 00:00:00', NULL)"
        )
        await conn.exec_driver_sql(
            "INSERT INTO purchase_jobs "
            "(id, card_key, status, message, created_at, order_no) "
            "VALUES (2, 'K-OLD-B', 'success', '下单成功', "
            "'2025-01-01 00:00:01', 'ORDER-OLD-1')"
        )


async def test_migration_legacy_and_idempotent() -> None:
    await seed_legacy_db()
    async with engine.connect() as conn:
        before_columns = await table_info(conn, "purchase_jobs")
        before_indexes = await index_map_all(conn)
    check(
        "E-1 老库前置：新列确实不存在（否则本用例不算检验迁移）",
        not (set(NEW_COLUMNS) & set(before_columns)),
        f"columns={sorted(before_columns)}",
    )
    check(
        "E-1 老库前置：没有二期索引",
        not (set(EXPECTED_INDEXES) & set(before_indexes)),
        f"indexes={sorted(before_indexes)}",
    )
    rows_before = await legacy_rows()

    # 第一次启动（老库）
    await idb.init_db()

    async with engine.connect() as conn:
        columns = await table_info(conn, "purchase_jobs")
        indexes = await index_map_all(conn)
    rows_after = await legacy_rows()

    check(
        "E-1 首次启动补齐三列且类型正确",
        all(columns.get(col) == typ for col, typ in NEW_COLUMNS.items()),
        f"got={ {c: columns.get(c) for c in NEW_COLUMNS} }",
    )
    check(
        "E-1 首次启动补齐全部 6 条历史缺列",
        all(columns.get(col) == typ for col, typ in LEGACY_MISSING_COLUMNS.items()),
        f"got={ {c: columns.get(c) for c in LEGACY_MISSING_COLUMNS} }",
    )
    check(
        "E-1 老库数据不丢：行数/状态/文案/created_at 全部保留",
        rows_after == rows_before,
        f"before={rows_before} after={rows_after}",
    )
    check(
        "E-1 首次启动建出全部 8 条增量索引",
        set(EXPECTED_INDEXES) <= set(indexes),
        f"missing={sorted(set(EXPECTED_INDEXES) - set(indexes))}",
    )
    check(
        "E-1 组合索引列顺序正确",
        all(indexes.get(name) == cols for name, cols in EXPECTED_INDEXES.items()),
        f"got={ {n: indexes.get(n) for n in EXPECTED_INDEXES} }",
    )

    # 单列索引不得出现「同列两个名字」的重复索引
    duplicates = {
        col: [name for name, cols in indexes.items() if cols == (col,)]
        for col in ("batch_session", "heartbeat_at")
    }
    check(
        "E-1 单列索引无重复（batch_session / heartbeat_at 各只有 1 条）",
        all(len(names) == 1 for names in duplicates.values()),
        f"got={duplicates}",
    )

    # 第二次启动（重复启动必须安全、且不改结构）
    await idb.init_db()

    async with engine.connect() as conn:
        columns2 = await table_info(conn, "purchase_jobs")
        indexes2 = await index_map_all(conn)
    rows_again = await legacy_rows()

    check(
        "E-1 重复启动不报错、结构完全不变（幂等）",
        columns2 == columns and indexes2 == indexes,
        f"columns_diff={columns2 == columns} indexes_diff={indexes2 == indexes}",
    )
    check(
        "E-1 重复启动不动数据",
        rows_again == rows_before,
        f"before={rows_before} after={rows_again}",
    )
    check(
        "E-1 唯一索引与分批/心跳索引互不干扰（uq 只描述 active_key）",
        indexes2.get("uq_purchase_jobs_active_key") == ("active_key",),
        f"got={indexes2.get('uq_purchase_jobs_active_key')}",
    )


async def test_migration_fresh_db() -> None:
    """首启新库：create_all 建表即带三列与索引，随后迁移应为空转。"""
    fresh_engine = create_async_engine(
        f"sqlite+aiosqlite:///{FRESH_DB_PATH.as_posix()}", future=True
    )
    try:
        async with fresh_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            columns = await table_info(conn, "purchase_jobs")
            check(
                "E-1 首启新库 create_all 即含三列",
                all(columns.get(col) == typ for col, typ in NEW_COLUMNS.items()),
                f"got={ {c: columns.get(c) for c in NEW_COLUMNS} }",
            )
            # 第一次迁移（新库上是空转 + 创建 uq 唯一索引）
            await idb._migrate_sqlite(conn)
            indexes1 = await index_map_all(conn)
            columns1 = await table_info(conn, "purchase_jobs")
            check(
                "E-1 首启新库迁移后索引齐全",
                set(EXPECTED_INDEXES) <= set(indexes1),
                f"missing={sorted(set(EXPECTED_INDEXES) - set(indexes1))}",
            )
            # 第二次迁移必须完全不动结构
            await idb._migrate_sqlite(conn)
            indexes2 = await index_map_all(conn)
            columns2 = await table_info(conn, "purchase_jobs")
            check(
                "E-1 首启新库重复迁移幂等",
                indexes2 == indexes1 and columns2 == columns1,
                f"indexes_equal={indexes2 == indexes1} columns_equal={columns2 == columns1}",
            )
            dups = [
                name
                for name, cols in indexes2.items()
                if cols == ("batch_session",) or cols == ("heartbeat_at",)
            ]
            check(
                "E-1 首启新库不产生重复单列索引（create_all 已建过）",
                len(dups) == 2 and len(set(dups)) == 2,
                f"got={dups}",
            )
    finally:
        await fresh_engine.dispose()


# --------------------------- E-2 心跳 ---------------------------


async def test_heartbeat_keeps_job_alive() -> None:
    await wipe_jobs()
    interval = 1.0
    settings.purchase_heartbeat_interval_seconds = interval
    settings.purchase_heartbeat_stale_factor = 2  # stale = 2s，测试才跑得动
    stale = q.heartbeat_stale_seconds()
    check(
        "E-2 心跳失效窗口 = interval × factor",
        stale == 2,
        f"stale={stale} interval={settings.purchase_heartbeat_interval_seconds}",
    )

    claimed_at = utcnow()
    job_id = await add_job(
        card_key="K-HB-ALIVE",
        status="running",
        lease_token="tok-alive",
        worker_id="w-test",
        started_at=claimed_at,
        heartbeat_at=claimed_at,  # claim() 写下的第一次心跳
        message="执行中",
    )

    task = pm._start_heartbeat(job_id, "tok-alive")
    check("E-2 心跳协程已启动", task is not None and not task.done())
    try:
        # 跑满 1.6 个 stale 窗口：只靠 claim 那一次心跳的话早就该被判死了
        await asyncio.sleep(stale * 1.6)
        recovered = await q.recover_stale()
        row = await fetch_job(job_id)
        check(
            "E-2 有心跳的任务超过 stale 窗口仍不被回收",
            recovered == 0 and row is not None and row.status == "running",
            f"recovered={recovered} status={getattr(row, 'status', None)}",
        )
        check(
            "E-2 heartbeat_at 确实在推进（不是一直靠 claim 那一次）",
            row is not None
            and row.heartbeat_at is not None
            and row.heartbeat_at > claimed_at,
            f"claimed_at={claimed_at} heartbeat_at={getattr(row, 'heartbeat_at', None)}",
        )
    finally:
        await pm._stop_heartbeat(task)

    check("E-2 停止心跳后协程已结束（未泄漏）", task is not None and task.done())
    leaked = [
        t.get_name()
        for t in asyncio.all_tasks()
        if t.get_name().startswith("purchase-heartbeat-")
    ]
    check("E-2 事件循环里没有残留的心跳协程", leaked == [], f"leaked={leaked}")

    # 心跳停掉之后必须能被回收：证明前面那次「没被回收」是心跳的功劳
    await asyncio.sleep(stale * 1.2)
    recovered = await q.recover_stale()
    row = await fetch_job(job_id)
    check(
        "E-2 心跳停止超过 stale 窗口后被回收成 queued 且清空 heartbeat_at",
        recovered == 1
        and row is not None
        and row.status == "queued"
        and row.heartbeat_at is None,
        f"recovered={recovered} status={getattr(row, 'status', None)} "
        f"heartbeat_at={getattr(row, 'heartbeat_at', None)}",
    )


async def test_heartbeat_stale_recovered() -> None:
    await wipe_jobs()
    old = utcnow() - timedelta(minutes=20)
    job_id = await add_job(
        card_key="K-HB-DEAD",
        status="running",
        lease_token="tok-dead",
        worker_id="w-dead",
        started_at=old,
        heartbeat_at=old,  # 20 分钟没刷新：判定为进程已死
        message="执行中",
    )
    recovered = await q.recover_stale()
    row = await fetch_job(job_id)
    check(
        "E-2 心跳停在 20 分钟前的任务被回收（queued + heartbeat_at 清空）",
        recovered == 1
        and row is not None
        and row.status == "queued"
        and row.heartbeat_at is None
        and row.lease_token is None,
        f"recovered={recovered} status={getattr(row, 'status', None)} "
        f"heartbeat_at={getattr(row, 'heartbeat_at', None)} "
        f"lease={getattr(row, 'lease_token', None)}",
    )


async def test_heartbeat_lease_guard() -> None:
    await wipe_jobs()
    hb = utcnow() - timedelta(seconds=5)
    job_id = await add_job(
        card_key="K-HB-GUARD",
        status="running",
        lease_token="tok-mine",
        worker_id="w-guard",
        started_at=hb,
        heartbeat_at=hb,
        message="执行中",
    )

    wrote_other = await pm._write_heartbeat(job_id, "tok-someone-else")
    row = await fetch_job(job_id)
    check(
        "E-2 别人的 lease_token 写不进心跳（不会把僵尸刷活）",
        wrote_other is False and row is not None and row.heartbeat_at == hb,
        f"wrote={wrote_other} heartbeat_at={getattr(row, 'heartbeat_at', None)}",
    )
    check(
        "E-2 自己的 lease_token 写入成功",
        await pm._write_heartbeat(job_id, "tok-mine") is True,
    )

    # 用错 token 起协程：第一轮发现行不归自己就该退出，不会无限刷库
    task = pm._start_heartbeat(job_id, "tok-someone-else")
    await asyncio.sleep(1.3)
    check(
        "E-2 心跳协程发现行已不归自己后自行退出",
        task is not None and task.done(),
        f"done={getattr(task, 'done', lambda: None)()}",
    )
    await pm._stop_heartbeat(task)


async def test_heartbeat_write_failure_not_fatal() -> None:
    """心跳写库失败只降级记录：任务本身继续跑，不抛给调用方。"""
    await wipe_jobs()
    job_id = await add_job(
        card_key="K-HB-FAIL", status="running", heartbeat_at=None, message="执行中"
    )
    original = pm.SessionLocal

    class _BrokenSession:
        """模拟 SQLITE_BUSY：进入 session 就抛。"""

        async def __aenter__(self):
            raise RuntimeError("database is locked (simulated)")

        async def __aexit__(self, *_exc):
            return False

    # 1) 单次写入把异常交给调用方 —— 由循环层统一兜住，而不是在写库处静默吞掉
    pm.SessionLocal = lambda: _BrokenSession()  # type: ignore[assignment]
    raised: str | None = None
    try:
        await pm._write_heartbeat(job_id, None)
    except Exception as exc:  # noqa: BLE001
        raised = type(exc).__name__
    finally:
        pm.SessionLocal = original  # type: ignore[assignment]
    check(
        "E-2 单次心跳写库失败会抛给循环层（不是静默写坏数据）",
        raised == "RuntimeError",
        f"raised={raised!r}",
    )

    # 2) 循环层必须吞掉异常并继续下一轮：抢购协程不能被心跳带崩
    pm.SessionLocal = lambda: _BrokenSession()  # type: ignore[assignment]
    task = pm._start_heartbeat(job_id, None)
    try:
        await asyncio.sleep(1.3)  # 至少经历一次失败的心跳
        check(
            "E-2 心跳持续写库失败时协程仍存活（不会把抢购任务带崩）",
            task is not None and not task.done(),
            f"done={task.done() if task is not None else None}",
        )
    finally:
        await pm._stop_heartbeat(task)
        pm.SessionLocal = original  # type: ignore[assignment]
    check("E-2 恢复真实 SessionLocal", pm.SessionLocal is original)
    check(
        "E-2 库恢复后心跳写入立即恢复成功",
        await pm._write_heartbeat(job_id, None) is True,
    )


async def test_execute_db_job_wires_heartbeat() -> None:
    """端到端：execute_db_job 真的起了心跳（只在 _execute 上打桩，不联网）。

    E-2 前面几条测的是心跳机制本身；这条测的是「它确实挂在执行入口上」，
    否则心跳就是一段没人调用、永远不会跑的好代码。
    """
    await wipe_jobs()
    settings.purchase_heartbeat_interval_seconds = 1.0
    settings.purchase_heartbeat_stale_factor = 2

    async with SessionLocal() as db:
        db.add(
            CardKey(
                key="K-WIRE",
                key_status="已使用",
                login_state='{"cookies": [], "origins": []}',
            )
        )
        await db.commit()

    claimed_at = utcnow()
    job_id = await add_job(
        card_key="K-WIRE",
        status="running",
        lease_token="tok-wire",
        worker_id="w-wire",
        started_at=claimed_at,
        heartbeat_at=claimed_at,
        message="执行中",
    )
    async with SessionLocal() as db:
        record = (
            await db.execute(select(PurchaseJob).where(PurchaseJob.id == job_id))
        ).scalars().first()

    stubbed: dict[str, object] = {}

    async def fake_execute(
        job,
        storage_state,  # noqa: ANN001
        session_time,  # noqa: ANN001
        region,  # noqa: ANN001
        proxy_url=None,  # noqa: ANN001
        csrf_token=None,  # noqa: ANN001
    ) -> None:
        # 模拟「等开抢 + 抢购」的长时间执行，跨越两个 stale 窗口
        await asyncio.sleep(2.2)
        stubbed["called"] = True
        job.status = "success"
        job.message = "打桩成功"

    original_execute = pm._execute
    pm._execute = fake_execute  # type: ignore[assignment]
    try:
        await pm.execute_db_job(record)
    finally:
        pm._execute = original_execute  # type: ignore[assignment]

    row = await fetch_job(job_id)
    check("E-2 execute_db_job 内部真的调用 _execute（打桩生效）", stubbed.get("called") is True)
    check(
        "E-2 执行期间心跳被写入（heartbeat_at 晚于领取时刻）",
        row is not None
        and row.heartbeat_at is not None
        and row.heartbeat_at > claimed_at,
        f"claimed_at={claimed_at} heartbeat_at={getattr(row, 'heartbeat_at', None)}",
    )
    check(
        "E-2 执行结束仍照常落终态（finish 未被心跳干扰）",
        row is not None and row.status == "success" and row.lease_token is None,
        f"status={getattr(row, 'status', None)} lease={getattr(row, 'lease_token', None)}",
    )
    leaked = [
        t.get_name()
        for t in asyncio.all_tasks()
        if t.get_name().startswith("purchase-heartbeat-")
    ]
    check("E-2 任务结束后心跳协程已回收（无泄漏）", leaked == [], f"leaked={leaked}")


# --------------------------- E-3 回收判定 ---------------------------


async def test_protect_ids() -> None:
    await wipe_jobs()
    old = utcnow() - timedelta(seconds=q.stale_threshold_seconds() + 60)
    job_id = await add_job(
        card_key="K-PROTECT",
        status="running",
        lease_token="tok-protect",
        worker_id="w-protect",
        started_at=old,
        heartbeat_at=None,  # 升级前的老任务：只能靠 started_at 判定
        message="执行中",
    )
    recovered = await q.recover_stale(protect_ids={job_id})
    row = await fetch_job(job_id)
    check(
        "E-3 protect_ids 里的任务即使超时也不回收（本进程还在跑）",
        recovered == 0 and row is not None and row.status == "running",
        f"recovered={recovered} status={getattr(row, 'status', None)}",
    )
    recovered = await q.recover_stale()
    row = await fetch_job(job_id)
    check(
        "E-3 不在 protect_ids 时同一条任务被回收（对照组）",
        recovered == 1 and row is not None and row.status == "queued",
        f"recovered={recovered} status={getattr(row, 'status', None)}",
    )


async def test_batch_jobs_not_killed() -> None:
    await wipe_jobs()
    past = "2020-01-01 10:00"
    batched = await add_job(
        card_key="K-BATCH-OK",
        status="queued",
        session_time=past,
        batch_session=past,
        batch_no=1,
        message="排队中",
    )
    legacy = await add_job(
        card_key="K-BATCH-LEGACY",
        status="queued",
        session_time=past,
        batch_session=None,
        message="排队中",
    )
    await q.recover_stale()
    row_batched = await fetch_job(batched)
    row_legacy = await fetch_job(legacy)
    check(
        "E-3 分批任务（batch_session 非空）遇过期场次保持 queued，交给 assign_batches 顺延",
        row_batched is not None and row_batched.status == "queued",
        f"status={getattr(row_batched, 'status', None)} "
        f"msg={getattr(row_batched, 'message', None)}",
    )
    check(
        "E-3 无分批信息的历史任务遇过期场次仍判 failed（保留原行为）",
        row_legacy is not None
        and row_legacy.status == "failed"
        and row_legacy.message == "场次已结束，任务未执行",
        f"status={getattr(row_legacy, 'status', None)} "
        f"msg={getattr(row_legacy, 'message', None)}",
    )


# --------------------------- main ---------------------------


async def main() -> int:
    try:
        await test_migration_legacy_and_idempotent()
        print("-" * 60)
        await test_migration_fresh_db()
        print("-" * 60)
        await test_heartbeat_keeps_job_alive()
        print("-" * 60)
        await test_heartbeat_stale_recovered()
        print("-" * 60)
        await test_heartbeat_lease_guard()
        print("-" * 60)
        await test_heartbeat_write_failure_not_fatal()
        print("-" * 60)
        await test_execute_db_job_wires_heartbeat()
        print("-" * 60)
        await test_protect_ids()
        print("-" * 60)
        await test_batch_jobs_not_killed()
    except Exception as exc:  # noqa: BLE001
        check(f"未捕获异常 {type(exc).__name__}", False, str(exc))
        import traceback

        traceback.print_exc()
    finally:
        await engine.dispose()
        for _path in (DB_PATH, FRESH_DB_PATH):
            _purge(_path)

    failed = [r for r in RESULTS if not r[1]]
    print(
        f"总计 {len(RESULTS)} 项，PASS {len(RESULTS) - len(failed)}，FAIL {len(failed)}"
    )
    for name, _ok, detail in failed:
        print(f"  FAIL: {name}  {detail}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
