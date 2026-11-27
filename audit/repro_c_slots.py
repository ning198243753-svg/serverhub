"""repro_c_slots.py — 槽位分配/探测合并/端口权威/订阅拉取上限（离线，不联网）。

用 in-memory SQLite + httpx.MockTransport，不碰真实 sing-box、不占端口。
运行：cd /e/project/serverhub-audit && ./.venv/Scripts/python.exe audit/repro_c_slots.py
"""

import asyncio
import inspect
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.db.session import Base  # noqa: E402
from app.models.card_key import CardKey  # noqa: E402
from app.models.proxy_node import ProxyNode  # noqa: E402
from app.services.proxy import pool as pool_mod  # noqa: E402
from app.services.proxy.manager import ProxySlot, manager  # noqa: E402

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name}  {detail}")
        FAILED.append(name)


# ---------- 1. 订阅 URL 脱敏 / scheme 过滤 ----------
safe = pool_mod._safe_url("https://sub.example.com/api/v1/client/subscribe?token=SECRET123")
check("订阅 URL 脱敏去 token", "SECRET123" not in safe and "sub.example.com" in safe, safe)
check("userinfo 也被脱敏", "user:pw@" not in pool_mod._safe_url("https://user:pw@h.com/x"))

from app.core.config import settings  # noqa: E402

old_sub = settings.proxy_subscription_url
try:
    settings.proxy_subscription_url = (
        "file:///etc/passwd\nhttps://ok.example.com/sub?token=t\nhttp:///nohost\nftp://x/y"
    )
    urls = pool_mod.pool._subscription_urls()
    check("只保留合法 http(s) 订阅", urls == ["https://ok.example.com/sub?token=t"], str(urls))
finally:
    settings.proxy_subscription_url = old_sub

cleaned = pool_mod._safe_text("a\n\x00" * 10, 10)
check(
    "异常文本清洗：去控制字符 + 截断",
    len(cleaned) <= 10 and not any(ord(c) < 32 for c in cleaned),
    repr(cleaned),
)


# ---------- 2. 订阅体大小上限 ----------
async def fetch_cap():
    old_cap = pool_mod._MAX_SUBSCRIPTION_BYTES
    pool_mod._MAX_SUBSCRIPTION_BYTES = 1024
    try:
        def handler(request):
            return httpx.Response(200, content=b"x" * 4096)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        try:
            pool_mod.pool._fetch_one(client, "https://x/y")
            return False, "未抛异常"
        except ValueError as exc:
            return "上限" in str(exc), str(exc)
        finally:
            client.close()
    finally:
        pool_mod._MAX_SUBSCRIPTION_BYTES = old_cap


async def fetch_ok():
    def handler(request):
        return httpx.Response(200, content=b"anytls://pw@h.example.com:443#n\n")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        body = pool_mod.pool._fetch_one(client, "https://x/y")
        return body.startswith(b"anytls://")
    finally:
        client.close()


# ---------- 3. 探测 single-flight / 失败不缓存 ----------
async def measure_single_flight():
    calls = {"n": 0}
    original = manager.slot_latency

    async def fake_slot_latency(index, timeout=None):
        calls["n"] += 1
        await asyncio.sleep(0.05)
        return True, 120

    manager.slot_latency = fake_slot_latency
    try:
        pool_mod._latency_cache.clear()
        pool_mod._inflight_measure.clear()
        values = await asyncio.gather(*(pool_mod.pool._measure_slot(0) for _ in range(6)))
        first = calls["n"]
        # 缓存命中：再测一次不应新增探针
        again = await pool_mod.pool._measure_slot(0)
        return first, calls["n"], values, again
    finally:
        manager.slot_latency = original
        pool_mod._latency_cache.clear()
        pool_mod._inflight_measure.clear()


async def measure_failure_not_cached():
    calls = {"n": 0}
    original = manager.slot_latency

    async def fake_fail(index, timeout=None):
        calls["n"] += 1
        return False, None

    manager.slot_latency = fake_fail
    try:
        pool_mod._latency_cache.clear()
        pool_mod._inflight_measure.clear()
        assert await pool_mod.pool._measure_slot(1) is None
        assert await pool_mod.pool._measure_slot(1) is None
        return calls["n"]
    finally:
        manager.slot_latency = original
        pool_mod._latency_cache.clear()
        pool_mod._inflight_measure.clear()


# ---------- 4. DB：_pick_slot 不击穿上限 / _db_slots 端口以 manager 为准 ----------
async def db_checks():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    results = {}
    async with Session() as db:
        n1 = ProxyNode(tag="n0000000001", name="A", scheme="anytls", host="a", port=443,
                       config_json="{}", healthy=True, slot_index=0, slot_port=21001)
        n2 = ProxyNode(tag="n0000000002", name="B", scheme="anytls", host="b", port=443,
                       config_json="{}", healthy=True, slot_index=1, slot_port=21002)
        n3 = ProxyNode(tag="n0000000003", name="C", scheme="anytls", host="c", port=443,
                       config_json="{}", healthy=True, slot_index=9, slot_port=21010)
        db.add_all([n1, n2, n3])
        await db.commit()

        # n1 已有 2 个待完成卡密（= cap），n2 有 0 个 → 必须选 n2
        db.add_all([
            CardKey(key="K1", proxy_node_id=n1.id, order_status="待完成"),
            CardKey(key="K2", proxy_node_id=n1.id, order_status="待完成"),
        ])
        await db.commit()

        slots = [
            pool_mod.SlotRef(index=0, port=21001, node_id=n1.id, node_tag=n1.tag, node_name="A"),
            pool_mod.SlotRef(index=1, port=21002, node_id=n2.id, node_tag=n2.tag, node_name="B"),
        ]
        picked = await pool_mod.pool._pick_slot(db, slots)
        results["pick"] = picked.node_id == n2.id

        # _db_slots：manager 只在 index 0 上有槽位（端口 21999），DB 记的是 21001；
        # index 9 的绑定在当前 sing-box 里不存在，必须被跳过
        original_slots = manager._slots
        original_process = manager._process
        manager._process = SimpleNamespace(returncode=None)
        manager._slots = {0: ProxySlot(index=0, port=21999, selector="slot-0-out",
                                       node_id=n1.id, node_tag=n1.tag, node_name="A")}
        try:
            db_slots = await pool_mod.pool._db_slots(db)
            results["ports"] = [(s.index, s.port) for s in db_slots]
        finally:
            manager._slots = original_slots
            manager._process = original_process

    await engine.dispose()
    return results


async def main():
    cap_ok, cap_detail = await fetch_cap()
    check("订阅体超限被拒绝", cap_ok, cap_detail)
    check("正常订阅体可读取", await fetch_ok())

    first, after_cache, values, again = await measure_single_flight()
    check("并发探测合并为一次探针", first == 1, f"probes={first}")
    check("结果一致", set(values) == {120} and again == 120, f"{values}/{again}")
    check("缓存命中不再探针", after_cache == 1, f"probes={after_cache}")

    failures = await measure_failure_not_cached()
    check("失败结果不写入缓存（会重测）", failures == 2, f"probes={failures}")

    db_results = await db_checks()
    check("_pick_slot 优先选未占满的槽位", db_results["pick"])
    check(
        "_db_slots 端口以 manager 为准且跳过不存在的槽位",
        db_results["ports"] == [(0, 21999)],
        str(db_results["ports"]),
    )

    check(
        "_probe_timeout 不超过全局体检超时",
        pool_mod.pool._probe_timeout() <= settings.proxy_check_timeout,
        str(pool_mod.pool._probe_timeout()),
    )

    src_ensure = inspect.getsource(pool_mod.ProxyPool.ensure_card_proxy)
    src_prepare = inspect.getsource(pool_mod.ProxyPool.prepare_card_proxy)
    check(
        "ensure_card_proxy 与 prepare_card_proxy 共用同一把分配锁",
        "async with self._optimize_lock" in src_ensure
        and "async with self._optimize_lock" in src_prepare,
    )
    src_repair = inspect.getsource(pool_mod.ProxyPool.repair_slots)
    check("repair_slots 全程持修复锁", "async with self._repair_lock" in src_repair)

    print()
    if FAILED:
        print(f"RESULT: FAILED {len(FAILED)} -> {FAILED}")
        return 1
    print("RESULT: ALL PASS")
    return 0


sys.exit(asyncio.run(main()))
