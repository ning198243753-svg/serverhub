"""repro_b_queue.py — 本地 SQLite 复现 / 回归脚本（不联网）。

覆盖本次审计修复的关键点：
  1. B-H1  并发 claim 的原子性（不得重复领取、不得抛 database is locked）
  2. B-C1  recover_stale 不得回收「本进程仍在执行」的任务，但必须回收真死的任务
  3. B-M1  PurchaseWorker.start() 幂等（重复调用不得起第二个轮询、不得留孤儿 task）
  4. 回归：过期 lease_token 的写回必须被忽略；有效 token 写回必须成功并清 active_key
  5. 回归：cancel_queued / finish 的状态与字段
  6. 回归：not_before 的 UTC 语义（本地场次时间 - lead → naive UTC）
  7. B-M5  window < late_grace 时不得把仍在容忍窗口内的排队任务判「场次已结束」

用法：
  cd /e/project/serverhub-audit
  .venv/Scripts/python.exe audit/repro_b_queue.py
退出码 0 = 全绿；1 = 有 FAIL（列出明细）。
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import sys
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

try:  # 控制台中文
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

ROOT = pathlib.Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "_audit_test.db"
if DB_PATH.exists():
    DB_PATH.unlink()

# 必须在 import app.* 之前设置：config 在模块导入时读取环境变量
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB_PATH.as_posix()}"
os.environ["APP_TIMEZONE"] = "Asia/Shanghai"
os.environ["PURCHASE_WORKER_ENABLED"] = "true"
os.environ["PROXY_ENABLED"] = "false"

sys.path.insert(0, str(ROOT))

import logging  # noqa: E402

from sqlalchemy import delete, select  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.timeutil import local_tz  # noqa: E402
from app.db.session import Base, SessionLocal, engine  # noqa: E402
from app.models.card_key import CardKey, utcnow  # noqa: E402,WPS433
from app.models.purchase_job import PurchaseJob  # noqa: E402
from app.models.worker_lease import WorkerLease  # noqa: E402
from app.services import purchase_queue as q  # noqa: E402

logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
logging.basicConfig(level=logging.CRITICAL)

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, cond: object, detail: str = "") -> None:
    ok = bool(cond)
    RESULTS.append((name, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"[{mark}] {name}"
    if detail and not ok:
        line += f"   -> {detail}"
    print(line)


async def create_schema() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def wipe() -> None:
    async with SessionLocal() as db:
        await db.execute(delete(PurchaseJob))
        await db.execute(delete(CardKey))
        await db.commit()


async def add_job(**kw) -> PurchaseJob:
    async with SessionLocal() as db:
        row = PurchaseJob(
            card_key=kw.pop("card_key", f"KM-T-{utcnow().timestamp()}"),
            status=kw.pop("status", "queued"),
            message=kw.pop("message", "排队中"),
            **kw,
        )
        row.active_key = row.active_key if "active_key" in kw else (
            row.card_key if row.status in {"queued", "running"} else None
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return row


async def get_job(job_id: int) -> PurchaseJob | None:
    async with SessionLocal() as db:
        return (
            await db.execute(select(PurchaseJob).where(PurchaseJob.id == job_id))
        ).scalars().first()


# --------------------------------------------------------------------------- #
# 1) 并发 claim 原子性
# --------------------------------------------------------------------------- #
async def test_claim_atomic() -> None:
    await wipe()
    for i in range(3):
        await add_job(card_key=f"KM-A{i}")

    errors: list[str] = []

    async def one(worker: str):
        try:
            return await q.claim(worker, 5)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{worker}: {type(exc).__name__}: {exc}")
            return []

    w1, w2 = await asyncio.gather(one("w1"), one("w2"))
    ids = [r.id for batch in (w1, w2) for r in batch]
    check(
        "B-H1 两个 worker 并发 claim 不抛异常",
        not errors,
        "; ".join(errors),
    )
    check(
        "B-H1 同一任务只被一个 worker 领取（无重复）",
        len(ids) == len(set(ids)) and len(ids) == 3,
        f"claimed={ids}",
    )
    check(
        "B-H1 claim 返回的 lease_token 非空",
        all(r.lease_token for batch in (w1, w2) for r in batch),
        f"tokens={[r.lease_token for batch in (w1, w2) for r in batch]}",
    )
    # finish 用的 token 必须和库里一致，否则终态永远写不回去
    tok_ok = True
    for batch in (w1, w2):
        for rec in batch:
            db_row = await get_job(rec.id)
            if db_row is None or db_row.lease_token != rec.lease_token:
                tok_ok = False
    check("B-H1 claim 返回的 token 与库内一致（finish 可写回）", tok_ok)


async def test_claim_limit_and_order() -> None:
    await wipe()
    first = None
    for i in range(4):
        row = await add_job(card_key=f"KM-ORD{i}")
        if first is None:
            first = row
    got = await q.claim("w-order", 2)
    check("claim 遵守 limit", len(got) == 2, f"got={len(got)}")
    check(
        "claim 按 created_at/ID 先后领取",
        bool(got) and got[0].id == first.id,
        f"got={[r.id for r in got]} first={first.id}",
    )
    got2 = await q.claim("w-order", 1)
    check("重复 claim 不会重复领取已领取任务", all(r.id != first.id for r in got2))


async def test_claim_statement_count() -> None:
    """领取 N 个任务的 SQL 条数：旧实现 1 次 SELECT + 每行 2 条（UPDATE/SELECT token）。"""
    await wipe()
    for i in range(3):
        await add_job(card_key=f"KM-S{i}")

    from sqlalchemy import event

    counter = {"n": 0}

    def _count(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        counter["n"] += 1

    event.listen(engine.sync_engine, "before_cursor_execute", _count)
    try:
        got = await q.claim("w-stmt", 3)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _count)
    check(
        "B-M9 领取 3 个任务 <= 2 条 SQL（旧实现为 7 条：1 SELECT + 每行 2 条）",
        counter["n"] <= 2 and len(got) == 3,
        f"statements={counter['n']} claimed={len(got)}",
    )


async def test_claim_is_single_update() -> None:
    """领取必须由一条 UPDATE 完成：旧实现逐行 UPDATE，存在「领一半」的窗口。"""
    await wipe()
    for i in range(4):
        await add_job(card_key=f"KM-P{i}")

    from sqlalchemy import event

    statements: list[str] = []

    def _cap(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(" ".join(statement.split())[:80].upper())

    event.listen(engine.sync_engine, "before_cursor_execute", _cap)
    try:
        got = await q.claim("w-single", 4)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _cap)

    updates = [s for s in statements if s.startswith("UPDATE PURCHASE_JOBS")]
    check(
        "B-H1 一次领取只发一条 UPDATE（不再逐行 UPDATE，无半领取窗口）",
        len(updates) == 1 and len(got) == 4,
        f"updates={len(updates)} claimed={len(got)}",
    )


# --------------------------------------------------------------------------- #
# 2) recover_stale：真死的回收，本进程在跑的不回收
# --------------------------------------------------------------------------- #
async def test_recover_stale() -> None:
    await wipe()
    dead = await add_job(
        card_key="KM-DEAD",
        status="running",
        started_at=utcnow() - timedelta(seconds=3600),
        worker_id="w-dead",
        lease_token="tok-dead",
        message="执行中",
    )
    await q.recover_stale()
    row = await get_job(dead.id)
    check(
        "B-C1 真正卡死的 running 任务会被回收为 queued",
        row is not None and row.status == "queued" and row.lease_token is None,
        f"status={getattr(row, 'status', None)} token={getattr(row, 'lease_token', None)}",
    )

    live = await add_job(
        card_key="KM-LIVE",
        status="running",
        started_at=utcnow() - timedelta(seconds=3600),
        worker_id="w-live",
        lease_token="tok-live",
        message="执行中",
    )
    try:
        await q.recover_stale(protect_ids={live.id})
    except TypeError as exc:
        check("B-C1 recover_stale 支持保护本进程在跑的任务", False, str(exc))
        return
    row = await get_job(live.id)
    check(
        "B-C1 本进程仍在执行的 running 任务不被回收（防重复执行）",
        row is not None and row.status == "running" and row.lease_token == "tok-live",
        f"status={getattr(row, 'status', None)}",
    )


async def test_recover_session_expiry_window() -> None:
    """window < late_grace 时，仍在迟到容忍内的排队任务不得被判「场次已结束」。"""
    await wipe()
    old_window, old_grace = settings.purchase_window_seconds, settings.purchase_late_start_grace_seconds
    settings.purchase_window_seconds = 10
    settings.purchase_late_start_grace_seconds = 120
    try:
        # 场次刚开始 60s：按 grace(120) 仍在补抢窗口内；按 window(10) 却已「结束」
        session = (datetime.now(timezone.utc).astimezone(local_tz()) - timedelta(seconds=60)).strftime(
            "%Y-%m-%d %H:%M"
        )
        job = await add_job(
            card_key="KM-WIN",
            status="queued",
            session_time=session,
            not_before=utcnow() + timedelta(seconds=1),
        )
        await q.recover_stale()
        row = await get_job(job.id)
        check(
            "B-M5 仍在迟到容忍窗口内的排队任务不被误判「场次已结束」",
            row is not None and row.status == "queued",
            f"status={getattr(row, 'status', None)} msg={getattr(row, 'message', '')}",
        )
    finally:
        settings.purchase_window_seconds = old_window
        settings.purchase_late_start_grace_seconds = old_grace


# --------------------------------------------------------------------------- #
# 3) PurchaseWorker.start() 幂等 + 不留孤儿 task
# --------------------------------------------------------------------------- #
async def test_worker_start_idempotent() -> None:
    started: list[int] = []

    async def fake_run(self) -> None:
        started.append(1)
        await asyncio.sleep(3600)

    original = q.PurchaseWorker._run
    q.PurchaseWorker._run = fake_run  # type: ignore[method-assign]
    worker = q.PurchaseWorker()
    try:
        await worker.start()
        await worker.start()
        for _ in range(3):
            await asyncio.sleep(0)
        check(
            "B-M1 重复 start() 只起一个轮询协程",
            len(started) == 1,
            f"pollers={len(started)}",
        )
        first_task = worker._task
        await worker.stop()
        for _ in range(3):
            await asyncio.sleep(0)
        orphan = [
            t
            for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and not t.done() and t.get_coro().__name__ == "fake_run"
        ]
        check("B-M1 stop() 后没有残留轮询协程（无 task 泄漏）", not orphan, f"orphan={len(orphan)}")
        check(
            "B-M1 stop() 幂等（二次调用不抛异常）",
            await _call_twice(worker),
        )
        _ = first_task
    finally:
        q.PurchaseWorker._run = original  # type: ignore[method-assign]


async def _call_twice(worker) -> bool:
    try:
        await worker.stop()
        await worker.stop()
        return True
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- #
# 4) lease token 守卫 + 终态字段
# --------------------------------------------------------------------------- #
async def test_finish_token_guard() -> None:
    await wipe()
    job = await add_job(
        card_key="KM-FIN",
        status="running",
        started_at=utcnow(),
        worker_id="w1",
        lease_token="tok-A",
        message="执行中",
    )
    await q.finish(job.id, "success", "下单成功", order_no="ORDER-1", lease_token="tok-B")
    row = await get_job(job.id)
    check(
        "过期 lease_token 的写回被忽略（不会覆盖他人结果）",
        row is not None and row.status == "running" and row.order_no is None,
        f"status={getattr(row, 'status', None)} order_no={getattr(row, 'order_no', None)}",
    )
    await q.finish(
        job.id, "success", "下单成功", order_status="待支付", order_no="ORDER-1", lease_token="tok-A"
    )
    row = await get_job(job.id)
    check(
        "有效 token 写回成功并清空 active_key/lease_token、写 finished_at",
        row is not None
        and row.status == "success"
        and row.active_key is None
        and row.lease_token is None
        and row.finished_at is not None
        and row.order_no == "ORDER-1",
        f"status={getattr(row,'status',None)} active_key={getattr(row,'active_key',None)}",
    )


async def test_cancel_queued() -> None:
    await wipe()
    job = await add_job(card_key="KM-CQ", status="queued")
    await q.cancel_queued("KM-CQ", "任务已取消")
    row = await get_job(job.id)
    check(
        "cancel_queued 置 failed 并释放 active_key",
        row is not None
        and row.status == "failed"
        and row.active_key is None
        and row.finished_at is not None
        and row.message == "任务已取消",
        f"status={getattr(row,'status',None)} msg={getattr(row,'message',None)}",
    )


# --------------------------------------------------------------------------- #
# 5) not_before 时区语义
# --------------------------------------------------------------------------- #
async def test_not_before_timezone() -> None:
    local_session = "2099-01-01 10:00"
    nb = q.scheduled_at(local_session)
    expected = (
        datetime(2099, 1, 1, 10, 0, tzinfo=local_tz())
        - timedelta(seconds=settings.purchase_start_lead_seconds)
    ).astimezone(UTC).replace(tzinfo=None)
    check(
        "not_before 由本地场次时间换算为 naive UTC（-lead）",
        nb == expected,
        f"got={nb} expected={expected}",
    )
    text = q.scheduled_at_text(nb)
    check(
        "scheduled_at_text 反向换回本地展示时间",
        text == (
            expected.replace(tzinfo=UTC)
            .astimezone(local_tz())
            .strftime("%Y-%m-%d %H:%M:%S")
        ),
        f"got={text}",
    )


async def test_enqueue_dedupe() -> None:
    await wipe()
    a = await q.enqueue("KM-E1", "2099-01-01 10:00", "上海", None)
    b = await q.enqueue("KM-E1", "2099-01-01 15:00", "北京", None)
    check("同卡密重复入队收敛到同一条任务", a.id == b.id, f"a={a.id} b={b.id}")
    row = await get_job(a.id)
    check(
        "重复入队会刷新排队中任务的场次/地域",
        row is not None
        and row.session_time == "2099-01-01 15:00"
        and row.region == "北京"
        and row.status == "queued",
        f"session={getattr(row,'session_time',None)} region={getattr(row,'region',None)}",
    )


# --------------------------------------------------------------------------- #
# 6) scheduler：租约续约判定 + 并发上限与执行侧同源
# --------------------------------------------------------------------------- #
async def test_scheduler_renew_lease() -> None:
    from app.services.lease import worker_id
    from app.services.scheduler import PurchaseScheduler

    await wipe()
    async with SessionLocal() as db:
        await db.execute(delete(WorkerLease))
        await db.commit()

    sched = PurchaseScheduler()
    # 自己是唯一 holder：续约成功
    async with SessionLocal() as db:
        db.add(
            WorkerLease(
                name="scheduler",
                worker_id=worker_id(),
                expires_at=utcnow() + timedelta(seconds=30),
            )
        )
        await db.commit()
    check("B-H5 持租者自己续约成功", await sched._renew_lease() is True)

    # 别的 worker 持有未过期租约：本进程必须判定自己已非 leader
    async with SessionLocal() as db:
        await db.execute(delete(WorkerLease))
        db.add(
            WorkerLease(
                name="scheduler",
                worker_id="other-worker-999",
                expires_at=utcnow() + timedelta(seconds=30),
            )
        )
        await db.commit()
    check("B-H5 租约被他人持有时续约返回 False（不再调度）", await sched._renew_lease() is False)


async def test_worker_forget_keeps_newer_task() -> None:
    """旧任务结束时不得删掉同卡密「新任务」的映射（否则 cancel_key 失效）。"""
    worker = q.PurchaseWorker()
    t_old = asyncio.create_task(asyncio.sleep(3600))
    t_new = asyncio.create_task(asyncio.sleep(3600))
    worker._running.update({t_old, t_new})
    worker._active_job_ids.update({1, 2})
    worker._running_by_key["KM-X"] = (t_new, None)  # type: ignore[assignment]
    try:
        worker._forget("KM-X", 1, t_old)
        entry = worker._running_by_key.get("KM-X")
        check(
            "B-H6 旧任务结束不删同卡密新任务的映射（cancel_key 仍能取消新任务）",
            entry is not None and entry[0] is t_new,
            f"entry={None if entry is None else 'new' if entry[0] is t_new else 'other'}",
        )
    finally:
        for t in (t_old, t_new):
            t.cancel()
        await asyncio.gather(t_old, t_new, return_exceptions=True)


async def test_browser_gate_per_loop() -> None:
    """浏览器闸不能按 id(loop) 复用：id 会被 GC 后的新 loop 复用。"""
    from app.services import purchase_manager as pm

    pm._browser_gates.clear()
    gate_first = pm._browser_gate()
    stale_loop = asyncio.new_event_loop()
    try:
        # 模拟「旧 loop 被 GC，id 被新 loop 复用」：缓存里换成另一个 loop 对象
        pm._browser_gates[id(asyncio.get_running_loop())] = (stale_loop, gate_first)
        gate_second = pm._browser_gate()
        check(
            "B-H3 loop 不同但 id 相同时重建闸（不复用绑定旧 loop 的 Semaphore）",
            gate_second is not gate_first,
            f"same={gate_second is gate_first}",
        )
    finally:
        stale_loop.close()
        pm._browser_gates.clear()


async def test_cancel_key_keeps_success() -> None:
    """取消瞬间任务其实已经下单成功：不得把它覆盖成失败（否则丢单）。"""
    await wipe()
    job = await add_job(
        card_key="KM-CAN",
        status="running",
        started_at=utcnow(),
        worker_id="w1",
        lease_token="tok-can",
        message="执行中",
    )

    async def fake_exec() -> None:
        try:
            await asyncio.sleep(3600)
        finally:
            # 模拟「取消到达时订单已经落库」：任务自己的收尾写 success
            await q.finish(
                job.id,
                "success",
                "下单成功",
                order_status="待支付",
                order_no="ORDER-CAN",
                lease_token="tok-can",
            )

    worker = q.PurchaseWorker()
    task = asyncio.create_task(fake_exec())
    await asyncio.sleep(0)  # 让协程真正进入运行（否则 cancel 时 finally 不会执行）
    worker._running_by_key[job.card_key] = (task, job)
    worker._running.add(task)
    worker._active_job_ids.add(job.id)
    try:
        await worker.cancel_key(job.card_key, "客户取消")
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    row = await get_job(job.id)
    check(
        "B-C2 取消不会把已经成功下单的任务改成失败（不丢单）",
        row is not None and row.status == "success" and row.order_no == "ORDER-CAN",
        f"status={getattr(row,'status',None)} order_no={getattr(row,'order_no',None)} msg={getattr(row,'message',None)}",
    )
    check(
        "B-C2 成功后 active_key 已释放（可继续下一场）",
        row is not None and row.active_key is None,
        f"active_key={getattr(row,'active_key',None)}",
    )


async def test_worker_stop_releases_unstarted() -> None:
    """stop() 取消一个还没跑起来的任务时，库里的 running 必须立刻还回队列。"""
    await wipe()
    job = await add_job(
        card_key="KM-STOP",
        status="running",
        started_at=utcnow(),
        worker_id="w1",
        lease_token="tok-stop",
        message="执行中",
    )
    worker = q.PurchaseWorker()

    async def never_runs() -> None:
        await asyncio.sleep(3600)

    task = asyncio.create_task(never_runs())
    worker._running.add(task)
    worker._active_job_ids.add(job.id)
    worker._running_by_key[job.card_key] = (task, job)
    # 不给事件循环机会：模拟「领取后立刻关停」，协程未进入 → finally 不会执行
    await worker.stop()
    row = await get_job(job.id)
    check(
        "B-M3 stop() 把未执行完的任务还回队列（不必等 recover_stale 900s）",
        row is not None and row.status == "queued" and row.lease_token is None,
        f"status={getattr(row,'status',None)} token={getattr(row,'lease_token',None)}",
    )


async def test_cancel_key_queued() -> None:
    """没有在跑的任务时，cancel_key 负责取消排队中的任务。"""
    await wipe()
    job = await add_job(card_key="KM-CQ2", status="queued")
    worker = q.PurchaseWorker()
    reason = "登录态已重置，执行任务取消"
    await worker.cancel_key("KM-CQ2", reason)
    row = await get_job(job.id)
    check(
        "cancel_key 无在跑任务时取消排队任务并保留调用方文案",
        row is not None
        and row.status == "failed"
        and row.message == reason
        and row.active_key is None
        and row.finished_at is not None,
        f"status={getattr(row,'status',None)} msg={getattr(row,'message',None)}",
    )


async def test_scheduler_capacity_matches_queue() -> None:
    from app.services.scheduler import PurchaseScheduler

    await wipe()
    old_http, old_max, old_browser = (
        settings.purchase_http_first,
        settings.purchase_max_concurrency,
        settings.purchase_browser_max_concurrency,
    )
    settings.purchase_max_concurrency = 10
    settings.purchase_browser_max_concurrency = 1
    from app.services import runtime_config

    # 直接打桩运行时开关，避免测试写 data/runtime.json 污染仓库
    original_mode = runtime_config.purchase_http_first
    runtime_config.purchase_http_first = lambda: False  # type: ignore[assignment]
    try:
        now = datetime.now(local_tz()).replace(tzinfo=None)
        session = (now + timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M")
        async with SessionLocal() as db:
            for i in range(2):
                db.add(
                    CardKey(
                        key=f"KM-SCH{i}",
                        key_status="已使用",
                        login_status=1,
                        login_state='{"cookies": []}',
                        session_time=session,
                        region="上海",
                        order_status="待完成",
                        purchase_started_at=None,
                    )
                )
            await db.commit()

        sched = PurchaseScheduler()
        async with SessionLocal() as db:
            ok = await sched._schedule_cards(db, now)
        check("调度 tick 正常返回", ok is True, f"ok={ok}")

        check(
            "B-M3 执行侧真实并发(1) 低于 purchase_max_concurrency(10)：旧公式必然超发",
            q.concurrent_capacity() == 1 and settings.purchase_max_concurrency == 10,
            f"capacity={q.concurrent_capacity()} max={settings.purchase_max_concurrency}",
        )

        async with SessionLocal() as db:
            queued = (
                await db.execute(
                    select(PurchaseJob).where(PurchaseJob.status == "queued")
                )
            ).scalars().all()
            cards = (
                await db.execute(select(CardKey).order_by(CardKey.key))
            ).scalars().all()
        check(
            "B-M3 同场次入队数不超过执行侧真实并发（purchase_queue.concurrent_capacity）",
            len(queued) == 1,
            f"queued={len(queued)} capacity={q.concurrent_capacity()}",
        )
        check(
            "名额满的卡密保持「待完成」并顺延到下一场",
            any(c.session_time != session for c in cards),
            f"sessions={[c.session_time for c in cards]}",
        )
    finally:
        settings.purchase_max_concurrency = old_max
        settings.purchase_browser_max_concurrency = old_browser
        runtime_config.purchase_http_first = original_mode  # type: ignore[assignment]


async def main() -> int:
    await create_schema()
    for fn in (
        test_claim_atomic,
        test_claim_limit_and_order,
        test_claim_statement_count,
        test_claim_is_single_update,
        test_recover_stale,
        test_recover_session_expiry_window,
        test_worker_start_idempotent,
        test_finish_token_guard,
        test_cancel_queued,
        test_not_before_timezone,
        test_enqueue_dedupe,
        test_worker_forget_keeps_newer_task,
        test_browser_gate_per_loop,
        test_cancel_key_keeps_success,
        test_worker_stop_releases_unstarted,
        test_cancel_key_queued,
        test_scheduler_renew_lease,
        test_scheduler_capacity_matches_queue,
    ):
        try:
            await fn()
        except Exception as exc:  # noqa: BLE001
            check(fn.__name__, False, f"{type(exc).__name__}: {exc}")
        print("-" * 60)
    await engine.dispose()

    failed = [r for r in RESULTS if not r[1]]
    print(f"总计 {len(RESULTS)} 项，PASS {len(RESULTS) - len(failed)}，FAIL {len(failed)}")
    for name, _ok, detail in failed:
        print(f"  FAIL: {name}  {detail}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
