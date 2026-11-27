"""repro_c_guard.py — 刷新守卫（临近开抢）与单节点体检异常隔离（离线）。

验证 findings-C.md H-08 / H-04 的修复：
1. 守卫取 max(proxy_refresh_guard_seconds, proxy_refresh_start_guard_seconds)：
   距开抢 300s 时必须判为「临近」（旧逻辑 180s 会放行刷新 → 断流）。
2. 体检循环里 manager.test_node 抛异常时，refresh 不会整轮失败：
   用 in-memory SQLite + 假 manager 跑一遍 refresh 的核心循环。

运行：cd /e/project/serverhub-audit && ./.venv/Scripts/python.exe audit/repro_c_guard.py
"""

import asyncio
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import settings  # noqa: E402
from app.db.session import Base  # noqa: E402
from app.models.card_key import utcnow  # noqa: E402
from app.models.proxy_node import ProxyNode  # noqa: E402
from app.models.purchase_job import PurchaseJob  # noqa: E402
from app.services.proxy import pool as pool_mod  # noqa: E402

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name}  {detail}")
        FAILED.append(name)


async def main():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # 把 pool 模块里的 SessionLocal 指到内存库（不触碰真实 data/app.db）
    original_session = pool_mod.SessionLocal
    original_enabled = settings.proxy_enabled
    pool_mod.SessionLocal = Session
    settings.proxy_enabled = True
    pool = pool_mod.pool
    try:
        # ---------- 1. 守卫窗口 ----------
        async with Session() as db:
            db.add(PurchaseJob(card_key="K1", status="queued",
                               not_before=utcnow() + timedelta(seconds=300)))
            await db.commit()

        print(
            f"      guard_seconds={settings.proxy_refresh_guard_seconds} "
            f"start_guard={settings.proxy_refresh_start_guard_seconds}"
        )
        check("距开抢 300s 判为临近（取两个守卫的最大值）", await pool._session_imminent())

        async with Session() as db:
            await db.execute(PurchaseJob.__table__.update().values(
                not_before=utcnow() + timedelta(seconds=5000)))
            await db.commit()
        check("距开抢 5000s 不判临近", not await pool._session_imminent())

        # ---------- 2. 体检循环隔离 ----------
        async with Session() as db:
            for i in range(3):
                db.add(ProxyNode(
                    tag=f"n{i:010d}", name=f"N{i}", scheme="anytls", host=f"h{i}",
                    port=443, config_json='{"type":"anytls","server":"h","server_port":443}',
                ))
            await db.commit()

        calls = {"tested": 0}

        class FakeManager:
            running = True
            binary = Path("sing-box")
            available = True

            async def start(self, nodes):
                return None

            async def test_node(self, tag, timeout=None):
                calls["tested"] += 1
                if calls["tested"] == 1:
                    raise RuntimeError("clash api 500")
                return {"ok": True, "latency_ms": 100 + calls["tested"], "error": None}

            async def switch_slot(self, index, node):
                return True

            async def exit_info(self, index):
                return {}

            def slots(self):
                return [{"index": i, "port": 21001 + i} for i in range(3)]

            async def slot_alive(self, index, timeout=None):
                return True

            def status(self):
                return {}

        fake = FakeManager()
        original_manager = pool_mod.manager
        pool_mod.manager = fake
        original_fetch = pool._fetch_nodes
        original_upsert = pool._upsert_nodes
        original_repair = pool.repair_slots
        original_lease = pool_mod.lease.acquire
        original_log = pool_mod.log_event

        async def fake_fetch():
            async with Session() as db:
                from app.services.proxy.parser import ParsedNode

                nodes = []
                for row in (await db.execute(
                        ProxyNode.__table__.select())).all():
                    nodes.append(ParsedNode(
                        tag=row.tag, name=row.name, scheme=row.scheme, host=row.host,
                        port=row.port, outbound={"type": "anytls", "server": row.host,
                                                 "server_port": row.port, "tag": row.tag}))
                return nodes

        async def fake_upsert(parsed):
            return []

        async def fake_repair(from_refresh=False):
            return {"total": 3, "alive": 3, "repaired": 0}

        async def fake_lease(name, ttl_seconds=None):
            return True

        async def fake_log_event(*a, **k):
            return None

        pool._fetch_nodes = fake_fetch
        pool._upsert_nodes = fake_upsert
        pool.repair_slots = fake_repair
        pool_mod.lease.acquire = fake_lease
        pool_mod.log_event = fake_log_event
        try:
            await pool.refresh(force=True)
        finally:
            pool_mod.manager = original_manager
            pool._fetch_nodes = original_fetch
            pool._upsert_nodes = original_upsert
            pool.repair_slots = original_repair
            pool_mod.lease.acquire = original_lease
            pool_mod.log_event = original_log

        check("单节点 test_node 异常不中断 refresh", calls["tested"] == 3, str(calls))
        check("refresh 未记录失败", not (pool.last_error or "").strip(), pool.last_error)

        async with Session() as db:
            rows = (await db.execute(ProxyNode.__table__.select())).all()
        healthy = [r.tag for r in rows if r.healthy]
        bound = [(r.tag, r.slot_index, r.slot_port) for r in rows if r.slot_port is not None]
        check("异常节点被标为不健康、其余健康", len(healthy) == 2, str(healthy))
        check("槽位只绑定到健康节点", len(bound) == 2, str(bound))
        check(
            "槽位端口来自 manager 槽位表",
            sorted(p for _, _, p in bound) == [21001, 21002],
            str(bound),
        )
    finally:
        pool_mod.SessionLocal = original_session
        settings.proxy_enabled = original_enabled
        await engine.dispose()

    print()
    if FAILED:
        print(f"RESULT: FAILED {len(FAILED)} -> {FAILED}")
        return 1
    print("RESULT: ALL PASS")
    return 0


sys.exit(asyncio.run(main()))
