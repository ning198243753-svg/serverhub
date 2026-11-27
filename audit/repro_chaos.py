"""repro_chaos.py — F 期「每场 5 张卡密 + 顺延」功能的混沌/健壮性验收。

覆盖（全部离线，本地临时 SQLite，不联网、不占端口、不真抢购）：

  A. 分批正确性          12 张排队 → 5/5/2 连续三场，not_before 递增且无 NULL
  B. 幂等                assign_batches() 连跑 3 次，后两次 updated == 0 且行值不变
  C. 并发安全            两个协程同时 assign_batches() → 不抛异常、不重复占用
  D. 错过场次自愈        过去场次 + queued → 顺延到未来场次，绝不判 failed
  E. 容量溢出            500 张：有批次的才有 not_before；名额不足给远期 not_before
  F. 双调度器            两个协程同时 _tick() → 同卡密不出现两条 active 任务
  G. 同场次名额          7 张同场卡密 → 只入队 5 张，其余顺延
  H. 领取-回收           claim 原子性 + release 还回队列
  I. protect_ids         recover_stale 不回收本进程在跑的任务
  J. 操作日志保留        operation_logs 按天清理一次，保留期内不动
  K. 管理端批次视图      GET /api/v1/admin/queue/batches + 卡密列表新增字段

用法：
  cd /e/project/serverhub-audit
  PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/repro_chaos.py
退出码 0 = 全绿；1 = 有 FAIL（末尾列出明细）。
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import time
import traceback
from datetime import UTC, datetime, timedelta

try:  # Windows 控制台 GBK 兜底
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

ROOT = pathlib.Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "_audit_chaos.db"
ADMIN_TOKEN = "chaos-admin-token-0123456789"

for _suffix in ("", "-wal", "-shm"):
    _p = pathlib.Path(f"{DB_PATH}{_suffix}")
    if _p.exists():
        _p.unlink()

# 必须在 import app.* 之前注入环境（settings 在模块导入时求值）
os.environ.update(
    {
        "APP_ENV": "dev",
        "DEBUG": "false",
        "DATABASE_URL": f"sqlite+aiosqlite:///{DB_PATH.as_posix()}",
        "APP_TIMEZONE": "Asia/Shanghai",
        "ADMIN_TOKEN": ADMIN_TOKEN,
        "SCHEDULER_ENABLED": "false",
        "PURCHASE_WORKER_ENABLED": "false",
        "LOGIN_CHECK_ENABLED": "false",
        "PROXY_ENABLED": "false",
        "SEED_DEMO_KEYS": "false",
        "LOG_DIR": str(ROOT / "logs" / "_audit_chaos"),
    }
)

sys.path.insert(0, str(ROOT))

import logging  # noqa: E402

from sqlalchemy import delete, func, select  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.timeutil import now_local  # noqa: E402
from app.db.session import Base, SessionLocal, engine  # noqa: E402
from app.models.card_key import CardKey, utcnow  # noqa: E402
from app.models.operation_log import OperationLog  # noqa: E402
from app.models.purchase_job import PurchaseJob  # noqa: E402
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
    print(line, flush=True)


# --------------------------------------------------------------------------- #
# 基础设施
# --------------------------------------------------------------------------- #
async def create_schema() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def wipe() -> None:
    async with SessionLocal() as db:
        await db.execute(delete(PurchaseJob))
        await db.execute(delete(CardKey))
        await db.execute(delete(OperationLog))
        await db.commit()


async def add_jobs(count: int, prefix: str = "KM-CH") -> list[int]:
    """按 created_at 严格递增造 count 条 queued 任务（决定分批顺序）。"""
    base = utcnow() - timedelta(minutes=count)
    ids: list[int] = []
    async with SessionLocal() as db:
        for i in range(count):
            row = PurchaseJob(
                card_key=f"{prefix}-{i:04d}",
                active_key=f"{prefix}-{i:04d}",
                status="queued",
                message="排队中",
                region="北京",
                created_at=base + timedelta(minutes=i),
            )
            db.add(row)
            await db.flush()
            ids.append(row.id)
        await db.commit()
    return ids


async def snapshot() -> dict[int, dict]:
    async with SessionLocal() as db:
        rows = (await db.execute(select(PurchaseJob))).scalars().all()
        return {
            r.id: {
                "batch_session": r.batch_session,
                "batch_no": r.batch_no,
                "not_before": r.not_before,
                "session_time": r.session_time,
                "status": r.status,
                "card_key": r.card_key,
                "message": r.message,
            }
            for r in rows
        }


def group_counts(snap: dict[int, dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in snap.values():
        if row["batch_session"]:
            out[row["batch_session"]] = out.get(row["batch_session"], 0) + 1
    return out


# --------------------------------------------------------------------------- #
# A. 分批正确性
# --------------------------------------------------------------------------- #
async def t_a_batching() -> None:
    await wipe()
    await add_jobs(12)
    now = now_local()
    sessions = q.upcoming_sessions(count=8, now=now)
    result = await q.assign_batches(now=now)
    snap = await snapshot()

    counts = group_counts(snap)
    ordered = [counts.get(s, 0) for s in sessions[:3]]
    check(
        "A1 12 张排队任务分成 5/5/2 三个连续场次",
        ordered == [5, 5, 2],
        f"实际 {ordered}（sessions={sessions[:3]}）",
    )
    check(
        "A2 分批覆盖全部 12 行（updated == queued）",
        result == {"queued": 12, "updated": 12, "sessions": 3},
        f"result={result}",
    )

    # not_before 按场次严格递增
    by_session: dict[str, list[datetime]] = {}
    for row in snap.values():
        if row["batch_session"]:
            by_session.setdefault(row["batch_session"], []).append(row["not_before"])
    mins = [min(by_session[s]) for s in sessions[:3]]
    check(
        "A3 not_before 逐个场次严格递增",
        mins[0] < mins[1] < mins[2],
        f"mins={mins}",
    )
    null_nb = [
        row["card_key"]
        for row in snap.values()
        if row["status"] == "queued" and row["not_before"] is None
    ]
    check("A4 没有 not_before IS NULL 的 queued 行", not null_nb, f"空值={null_nb}")
    mismatch = [
        row["card_key"]
        for row in snap.values()
        if row["batch_session"] and row["session_time"] != row["batch_session"]
    ]
    check("A5 分批后 session_time 与 batch_session 一致", not mismatch, f"不一致={mismatch}")
    batches = sorted({row["batch_no"] for row in snap.values() if row["batch_no"]})
    check("A6 batch_no 从 1 起编号", batches == [1], f"batch_no={batches}")


# --------------------------------------------------------------------------- #
# B. 幂等
# --------------------------------------------------------------------------- #
async def t_b_idempotent() -> None:
    await wipe()
    await add_jobs(12)
    now = now_local()
    runs = []
    for _ in range(3):
        runs.append(await q.assign_batches(now=now))
    first = await snapshot()
    check(
        "B1 第一次分配 updated == 12",
        runs[0]["updated"] == 12,
        f"runs={runs}",
    )
    check(
        "B2 第 2、3 次 updated == 0",
        runs[1]["updated"] == 0 and runs[2]["updated"] == 0,
        f"runs={runs}",
    )
    again = await q.assign_batches(now=now + timedelta(seconds=1))
    after = await snapshot()
    changed = [
        card_key
        for job_id, before in first.items()
        if after.get(job_id, {}).get("batch_session", "?") != before["batch_session"]
        or after.get(job_id, {}).get("batch_no", "?") != before["batch_no"]
        or after.get(job_id, {}).get("not_before", "?") != before["not_before"]
    ]
    check("B3 每行 (batch_session, batch_no, not_before) 完全不变", not changed, f"变化={changed}")
    check("B4 幂等调用仍返回 updated == 0", again["updated"] == 0, f"again={again}")


# --------------------------------------------------------------------------- #
# C. 并发安全
# --------------------------------------------------------------------------- #
async def t_c_concurrent_assign() -> None:
    await wipe()
    await add_jobs(12)
    now = now_local()
    errors: list[str] = []

    async def one() -> None:
        try:
            await q.assign_batches(now=now)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")

    await asyncio.gather(one(), one())
    check("C1 两个协程同时 assign_batches 不抛异常", not errors, f"异常={errors}")

    snap = await snapshot()
    counts = group_counts(snap)
    over = {s: c for s, c in counts.items() if c > q.batch_size()}
    check("C2 任何场次都不超过 batch_size", not over, f"超发={over}")

    keys = [row["card_key"] for row in snap.values()]
    dup = {k for k in keys if keys.count(k) > 1}
    check("C3 没有重复占用（每张卡密只有一条任务）", not dup and len(keys) == 12, f"重复={dup} n={len(keys)}")

    # 与串行结果一致（分批只由 created_at 决定，并发不得改变落点）
    sequential_rows = sorted(snap.values(), key=lambda r: r["card_key"])
    expected_session = q.upcoming_sessions(count=8, now=now)
    session_of = {s: idx for idx, s in enumerate(expected_session)}
    slots = [
        (session_of.get(r["batch_session"], -1), r["batch_no"] - 1 if r["batch_no"] else -1)
        for r in sequential_rows
    ]
    check(
        "C4 并发结果仍是「顺序填批次」（0..2 单调不减）",
        all(slots[i] <= slots[i + 1] for i in range(len(slots) - 1)),
        f"slots={slots}",
    )


# --------------------------------------------------------------------------- #
# D. 错过场次自愈
# --------------------------------------------------------------------------- #
async def t_d_missed_session_selfheal() -> None:
    await wipe()
    ids = await add_jobs(3)
    now = now_local()
    sessions = q.upcoming_sessions(count=8, now=now)
    await q.assign_batches(now=now)

    past = (now - timedelta(days=1)).strftime("%Y-%m-%d 10:00")
    async with SessionLocal() as db:
        row = (await db.execute(select(PurchaseJob).where(PurchaseJob.id == ids[0]))).scalars().one()
        row.batch_session = past
        row.session_time = past
        row.batch_no = 1
        row.not_before = utcnow() - timedelta(hours=2)
        await db.commit()
    check("D1 造出「已过期场次 + queued」的遗留任务", True, "")

    await q.recover_stale()
    snap = await snapshot()
    check(
        "D2 recover_stale 不会把有批次信息的过期任务判 failed",
        snap[ids[0]]["status"] == "queued",
        f"status={snap[ids[0]]['status']}",
    )

    await q.assign_batches(now=now_local())
    snap = await snapshot()
    row = snap[ids[0]]
    future = [s for s in sessions if s >= now.strftime("%Y-%m-%d %H:%M")]
    check(
        "D3 assign_batches 把过期任务顺延到未来场次",
        row["batch_session"] in future and row["batch_session"] != past,
        f"batch_session={row['batch_session']} future={future[:3]}",
    )
    check(
        "D4 顺延后 not_before 在未来（不会被立刻领走）",
        row["not_before"] is not None and row["not_before"] > utcnow() - timedelta(seconds=90),
        f"not_before={row['not_before']}",
    )
    failed = [r["card_key"] for r in snap.values() if r["status"] == "failed"]
    check("D5 自愈过程中没有任务被判 failed", not failed, f"failed={failed}")


# --------------------------------------------------------------------------- #
# E. 容量溢出
# --------------------------------------------------------------------------- #
async def t_e_overflow() -> None:
    await wipe()
    await add_jobs(500, prefix="KM-BIG")
    now = now_local()
    result = await q.assign_batches(now=now)
    snap = await snapshot()
    check("E0 500 张排队任务全部分配", result["queued"] == 500, f"result={result}")

    null_nb = [r["card_key"] for r in snap.values() if r["status"] == "queued" and r["not_before"] is None]
    check("E1 500 张全部有 not_before（无 NULL）", not null_nb, f"空值 {len(null_nb)} 条")
    now_utc = utcnow()
    stale = [r["card_key"] for r in snap.values() if r["not_before"] is not None and r["not_before"] <= now_utc]
    check("E2 所有 not_before 都在未来", not stale, f"过去 {len(stale)} 条")

    assigned = [r for r in snap.values() if r["batch_session"]]
    bad_ready = [
        r["card_key"]
        for r in assigned
        if r["not_before"] != q.batch_ready_at(r["batch_session"], r["batch_no"] or 1)
    ]
    check(
        "E3 有批次的 not_before == batch_ready_at(session, batch_no)",
        not bad_ready,
        f"不一致 {len(bad_ready)} 条（示例 {bad_ready[:3]}）",
    )
    per_session = group_counts(snap)
    over = {s: c for s, c in per_session.items() if c > q.batch_size()}
    check("E4 每个场次仍不超过 batch_size", not over, f"超发={list(over.items())[:3]}")

    # 名额不足分支：把「可抢场次」压到 2 个，500 张里必然有排不下的
    original = q.upcoming_sessions
    narrow = q.upcoming_sessions(count=8, now=now)[:2]
    try:
        q.upcoming_sessions = lambda count=8, now=None: list(narrow)  # type: ignore[assignment]
        await wipe()
        await add_jobs(500, prefix="KM-CAP")
        await q.assign_batches(now=now)
        snap = await snapshot()
    finally:
        q.upcoming_sessions = original  # type: ignore[assignment]

    unassigned = [r for r in snap.values() if r["status"] == "queued" and not r["batch_session"]]
    check("E5 名额不足时未分配行保持 queued", len(unassigned) > 0, f"unassigned={len(unassigned)}")
    bad = [
        r["card_key"]
        for r in unassigned
        if r["not_before"] is None or r["not_before"] <= utcnow() + timedelta(hours=1)
    ]
    check("E6 名额不足的 not_before 是远期（> now+1h），不得为 NULL", not bad, f"异常 {len(bad)} 条")
    msg_ok = all("等待后续场次" in (r["message"] or "") for r in unassigned)
    check("E7 名额不足的行有「等待后续场次」提示", msg_ok, f"示例={unassigned[0]['message'] if unassigned else '-'}")
    assigned_now = [r for r in snap.values() if r["batch_session"]]
    check(
        "E8 名额内（2 场 × 5 张）恰好分配 10 张",
        len(assigned_now) == 10,
        f"assigned={len(assigned_now)}",
    )


# --------------------------------------------------------------------------- #
# 调度器（F/G）准备：可被调度到的卡密
# --------------------------------------------------------------------------- #
def _schedulable_target() -> str:
    """构造一个必然落在「lead ~ late_grace」窗口内的场次串。"""
    return (now_local() + timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M")


async def add_cards(count: int, target: str, prefix: str = "KM-SCH") -> list[str]:
    keys: list[str] = []
    async with SessionLocal() as db:
        for i in range(count):
            key = f"{prefix}-{i:04d}"
            db.add(
                CardKey(
                    key=key,
                    key_status="已使用",
                    login_status=1,
                    login_state='{"cookies": [], "origins": []}',
                    session_time=target,
                    region="北京",
                    order_status="待完成",
                    qr_payload=None,
                    qr_image=None,
                    qr_updated_at=None,
                )
            )
            keys.append(key)
        await db.commit()
    return keys


def _fresh_scheduler():
    from app.services.scheduler import PurchaseScheduler

    sched = PurchaseScheduler()
    # 跳过时间同步（会联网）与一次性维护，只测调度/分批路径
    sched._last_sync = time.monotonic()
    sched._last_order_check = time.monotonic()
    sched._last_log_purge = time.monotonic()
    sched._offset_ms = 0
    return sched


# --------------------------------------------------------------------------- #
# F. 双调度器
# --------------------------------------------------------------------------- #
async def t_f_double_tick() -> None:
    await wipe()
    target = _schedulable_target()
    await add_cards(3, target)
    sched = _fresh_scheduler()
    errors: list[str] = []

    async def one() -> None:
        try:
            await sched._tick()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")

    await asyncio.gather(one(), one())
    check("F1 两个协程同时 _tick() 不抛异常", not errors, f"{errors[:1]}")

    async with SessionLocal() as db:
        rows = (await db.execute(select(PurchaseJob))).scalars().all()
    active = [r for r in rows if r.active_key]
    per_key: dict[str, int] = {}
    for row in active:
        per_key[row.active_key] = per_key.get(row.active_key, 0) + 1
    dup = {k: c for k, c in per_key.items() if c > 1}
    check("F2 同一卡密不出现两条 active 任务", not dup, f"重复={dup}")
    queued = [r for r in rows if r.status == "queued"]
    check(
        "F3 3 张卡密各入队一次（不重复入队）",
        len(queued) == 3 and len({r.card_key for r in queued}) == 3,
        f"queued={[(r.card_key, r.id) for r in queued]}",
    )
    no_batch = [r.card_key for r in queued if not r.batch_session]
    check(
        "F4 入队后立刻带上批次（tick 内第二次 assign_batches 生效）",
        not no_batch,
        f"未分批={no_batch}",
    )
    sessions = q.upcoming_sessions(count=8)
    bad = [r.card_key for r in queued if r.batch_session not in sessions]
    check("F5 批次场次落在真实可抢场次列表内", not bad, f"非法场次={bad}")


# --------------------------------------------------------------------------- #
# G. 同场次名额（每场 5 张）
# --------------------------------------------------------------------------- #
async def t_g_session_capacity() -> None:
    await wipe()
    target = _schedulable_target()
    await add_cards(7, target, prefix="KM-CAP7")
    sched = _fresh_scheduler()
    await sched._tick()

    async with SessionLocal() as db:
        jobs = (await db.execute(select(PurchaseJob))).scalars().all()
        cards = (await db.execute(select(CardKey))).scalars().all()
    queued = [j for j in jobs if j.status == "queued"]
    check(
        "G1 每场只入队 session_capacity() 张（7 张里只抢 5 张）",
        len(queued) == q.session_capacity() == 5,
        f"queued={len(queued)} capacity={q.session_capacity()}",
    )
    scheduled_keys = {j.card_key for j in queued}
    leftover = [c for c in cards if c.key not in scheduled_keys]
    check(
        "G2 未获名额的 2 张保持待完成并顺延（未入队、未判失败）",
        len(leftover) == 2 and all(c.order_status == "待完成" for c in leftover),
        f"leftover={[(c.key, c.order_status, c.session_time) for c in leftover]}",
    )
    counts = group_counts(
        {
            j.id: {"batch_session": j.batch_session}
            for j in queued
        }
    )
    over = {s: c for s, c in counts.items() if c > q.batch_size()}
    check("G3 分批后每个场次不超过 batch_size", not over, f"超发={over}")
    check(
        "G4 调度器按 min(执行并发, 每场容量) 排单",
        q.session_capacity() <= q.concurrent_capacity() or len(queued) <= q.concurrent_capacity(),
        f"session_capacity={q.session_capacity()} concurrent={q.concurrent_capacity()}",
    )


# --------------------------------------------------------------------------- #
# H. 领取-回收
# --------------------------------------------------------------------------- #
async def t_h_claim_release() -> None:
    await wipe()
    await add_jobs(4, prefix="KM-CLAIM")
    now = now_local()
    await q.assign_batches(now=now)
    async with SessionLocal() as db:
        await db.execute(
            PurchaseJob.__table__.update().values(not_before=utcnow() - timedelta(seconds=5))
        )
        await db.commit()

    picked: list[list[int]] = []

    async def take(worker: str) -> None:
        rows = await q.claim(worker, 2)
        picked.append([r.id for r in rows])

    await asyncio.gather(take("w-1"), take("w-2"))
    flat = [job_id for batch in picked for job_id in batch]
    check(
        "H1 两个 worker 并发 claim 不重复领取",
        len(flat) == len(set(flat)) == 4,
        f"picked={picked}",
    )

    async with SessionLocal() as db:
        rows = (await db.execute(select(PurchaseJob))).scalars().all()
    running = [r for r in rows if r.status == "running"]
    check(
        "H2 领取即打首次心跳（heartbeat_at 非空）",
        running and all(r.heartbeat_at is not None for r in running),
        f"running={[(r.id, r.heartbeat_at) for r in running]}",
    )

    target = running[0]
    ok = await q.release(target.id, target.lease_token)
    async with SessionLocal() as db:
        row = (await db.execute(select(PurchaseJob).where(PurchaseJob.id == target.id))).scalars().one()
    check(
        "H3 release 把 running 还回 queued 并清租约",
        ok and row.status == "queued" and row.lease_token is None and row.worker_id is None,
        f"ok={ok} status={row.status} token={row.lease_token}",
    )
    again = await q.claim("w-3", 1)
    check(
        "H4 回收后任务可以再次被领取",
        len(again) == 1 and again[0].id == target.id,
        f"again={[r.id for r in again]}",
    )


# --------------------------------------------------------------------------- #
# I. recover_stale(protect_ids=...)
# --------------------------------------------------------------------------- #
async def t_i_protect_ids() -> None:
    await wipe()
    ids = await add_jobs(1, prefix="KM-PROT")
    async with SessionLocal() as db:
        await db.execute(
            PurchaseJob.__table__.update()
            .where(PurchaseJob.id == ids[0])
            .values(
                status="running",
                active_key=f"KM-PROT-0000",
                worker_id="other-proc",
                lease_token="token-x",
                started_at=utcnow() - timedelta(days=1),
                heartbeat_at=utcnow() - timedelta(days=1),
            )
        )
        await db.commit()

    recovered = await q.recover_stale(protect_ids={ids[0]})
    snap = await snapshot()
    check(
        "I1 protect_ids 内的运行中任务不被回收（跨进程保护）",
        recovered == 0 and snap[ids[0]]["status"] == "running",
        f"recovered={recovered} status={snap[ids[0]]['status']}",
    )

    recovered = await q.recover_stale(protect_ids=set())
    snap = await snapshot()
    check(
        "I2 不在 protect_ids 里的僵死任务会被回收",
        recovered == 1 and snap[ids[0]]["status"] == "queued",
        f"recovered={recovered} status={snap[ids[0]]['status']}",
    )


# --------------------------------------------------------------------------- #
# J. 操作日志保留清理
# --------------------------------------------------------------------------- #
async def t_j_log_purge() -> None:
    await wipe()
    days = max(1, int(settings.operation_log_retention_days))
    async with SessionLocal() as db:
        db.add(
            OperationLog(
                level="info",
                category="system",
                action="old",
                message="过老日志",
                created_at=utcnow() - timedelta(days=days + 3),
            )
        )
        db.add(
            OperationLog(
                level="info",
                category="system",
                action="fresh",
                message="保留期内日志",
                created_at=utcnow() - timedelta(days=1),
            )
        )
        await db.commit()

    sched = _fresh_scheduler()
    sched._last_log_purge = 0.0
    purged = await sched._purge_operation_logs()
    async with SessionLocal() as db:
        rows = (await db.execute(select(OperationLog.action))).scalars().all()
    check("J1 超过保留天数的操作日志被删除", purged == 1 and "old" not in rows, f"purged={purged} rows={rows}")
    check("J2 保留期内的日志不动", "fresh" in rows, f"rows={rows}")

    purged2 = await sched._purge_operation_logs()
    check("J2b 同一天不会重复清理（第二次直接跳过）", purged2 == 0, f"purged2={purged2}")


# --------------------------------------------------------------------------- #
# K. 管理端批次视图（真实 ASGI，不联网）
# --------------------------------------------------------------------------- #
def t_k_admin_views() -> None:
    from fastapi.testclient import TestClient

    from app.main import app  # noqa: F401  (lifespan 内 scheduler/worker 已按环境关闭)

    session_a = (now_local() + timedelta(days=1)).strftime("%Y-%m-%d 10:00")
    session_b = (now_local() + timedelta(days=1)).strftime("%Y-%m-%d 15:00")

    async def seed() -> None:
        await wipe()
        base = utcnow() - timedelta(minutes=30)
        async with SessionLocal() as db:
            for i in range(7):
                key = f"KM-ADM-{i:04d}"
                db.add(
                    CardKey(
                        key=key,
                        key_status="已使用",
                        login_status=1,
                        login_state='{"cookies": [], "origins": []}',
                        session_time=session_a if i < 6 else None,
                        region="北京",
                        order_status="待完成",
                        qr_payload=None,
                        qr_image=None,
                        qr_updated_at=None,
                    )
                )
                job = PurchaseJob(
                    card_key=key,
                    active_key=key,
                    status="queued",
                    message="排队中",
                    region="北京" if i % 2 == 0 else "上海",
                    created_at=base + timedelta(minutes=i),
                )
                if i < 5:
                    job.batch_session = session_a
                    job.batch_no = 1
                    job.session_time = session_a
                elif i == 5:
                    job.batch_session = session_b
                    job.batch_no = 1
                    job.session_time = session_b
                # i == 6：无批次信息 → unassigned
                db.add(job)
            # 一条 running 任务（独立卡密），用于验证卡密列表的 heartbeat_at 字段。
            # 注意不能复用已有卡密：一张卡密同时只能有一条活动任务
            # （init_db 的一次性迁移会按 card_key 去重，把旧的判 failed）。
            db.add(
                CardKey(
                    key="KM-ADM-0007",
                    key_status="已使用",
                    login_status=1,
                    login_state='{"cookies": [], "origins": []}',
                    session_time=session_a,
                    region="广州",
                    order_status="待完成",
                    qr_payload=None,
                    qr_image=None,
                    qr_updated_at=None,
                )
            )
            db.add(
                PurchaseJob(
                    card_key="KM-ADM-0007",
                    active_key="KM-ADM-0007",
                    status="running",
                    message="执行中",
                    batch_session=session_a,
                    batch_no=1,
                    heartbeat_at=utcnow(),
                    created_at=base + timedelta(minutes=10),
                )
            )
            await db.commit()

    asyncio.run(seed())

    headers = {"X-Admin-Token": ADMIN_TOKEN}
    with TestClient(app) as client:
        r = client.get("/api/v1/admin/queue/batches")
        check("K1 无 token 访问批次总览 401", r.status_code == 401, f"{r.status_code}")

        r = client.get("/api/v1/admin/queue/batches", headers=headers)
        body = r.json() if r.status_code == 200 else {}
        check(
            "K2 GET /api/v1/admin/queue/batches 200 且 batch_size=5",
            r.status_code == 200 and body.get("batch_size") == 5,
            f"{r.status_code} {str(body)[:200]}",
        )
        check(
            "K3 capacity_per_session == batch_size × batches_per_session",
            body.get("capacity_per_session") == q.session_capacity(),
            f"got={body.get('capacity_per_session')} want={q.session_capacity()}",
        )
        sessions = body.get("sessions") or []
        first = sessions[0] if sessions else {}
        batches = first.get("batches") or []
        first_batch = batches[0] if batches else {}
        cards = first_batch.get("cards") or []
        check(
            "K4 第一场第一批判与卡密数量正确（5 张，按 created_at）",
            first.get("session") == session_a
            and first_batch.get("batch_no") == 1
            and first_batch.get("count") == 5
            and [c["key"] for c in cards]
            == [f"KM-ADM-{i:04d}" for i in range(5)],
            f"session={first.get('session')} batch={first_batch.get('batch_no')} cards={[c.get('key') for c in cards]}",
        )
        check(
            "K5 批次带 ready_at（本地时间）与 region/status",
            bool(first_batch.get("ready_at"))
            and cards
            and cards[0].get("region") == "北京"
            and cards[0].get("status") == "queued"
            and isinstance(cards[0].get("job_id"), int),
            f"ready_at={first_batch.get('ready_at')} card0={cards[0] if cards else None}",
        )
        second_sessions = [s.get("session") for s in sessions]
        check(
            "K6 第二场（session_b）单独成组",
            session_b in second_sessions,
            f"sessions={second_sessions}",
        )
        unassigned = body.get("unassigned") or []
        check(
            "K7 无批次信息的排队任务单列在 unassigned",
            [c["key"] for c in unassigned] == ["KM-ADM-0006"],
            f"unassigned={[c.get('key') for c in unassigned]}",
        )

        r = client.get("/api/v1/admin/keys?page_size=100", headers=headers)
        items = r.json().get("items", []) if r.status_code == 200 else []
        by_key = {item["key"]: item for item in items}
        adm0 = by_key.get("KM-ADM-0000", {})
        check(
            "K8 卡密列表新增字段存在（batch_no/batch_session/heartbeat_at/queue_position）",
            all(
                field in adm0
                for field in ("batch_no", "batch_session", "heartbeat_at", "queue_position")
            ),
            f"fields={sorted(adm0)[-6:]}",
        )
        check(
            "K9 排队中的卡密带批次号与本批位次",
            adm0.get("batch_no") == 1
            and adm0.get("batch_session") == session_a
            and adm0.get("queue_position") == 1,
            f"batch_no={adm0.get('batch_no')} session={adm0.get('batch_session')} pos={adm0.get('queue_position')}",
        )
        check(
            "K10 heartbeat_at 是本地时间 ISO 字符串",
            isinstance(by_key.get("KM-ADM-0007", {}).get("heartbeat_at"), str)
            and "+08:00" in (by_key["KM-ADM-0007"]["heartbeat_at"] or ""),
            f"heartbeat_at={by_key.get('KM-ADM-0007', {}).get('heartbeat_at')}",
        )
        adm6 = by_key.get("KM-ADM-0006", {})
        check(
            "K11 无批次卡密的批次字段为 None（旧前端忽略即可）",
            adm6.get("batch_no") is None
            and adm6.get("batch_session") is None
            and adm6.get("queue_position") is not None,
            f"adm6={ {k: adm6.get(k) for k in ('batch_no','batch_session','queue_position')} }",
        )
        r = client.get("/api/v1/admin/keys", headers=headers)
        check(
            "K12 既有卡密列表接口未回归（200 且分页字段齐）",
            r.status_code == 200
            and {"total", "page", "page_size", "items"} <= set(r.json()),
            f"{r.status_code}",
        )


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
async def run_async() -> None:
    await create_schema()
    sections = [
        ("A. 分批正确性", t_a_batching),
        ("B. 幂等", t_b_idempotent),
        ("C. 并发安全", t_c_concurrent_assign),
        ("D. 错过场次自愈", t_d_missed_session_selfheal),
        ("E. 容量溢出", t_e_overflow),
        ("F. 双调度器", t_f_double_tick),
        ("G. 同场次名额", t_g_session_capacity),
        ("H. 领取-回收", t_h_claim_release),
        ("I. 跨进程保护", t_i_protect_ids),
        ("J. 操作日志保留", t_j_log_purge),
    ]
    for title, fn in sections:
        print(f"\n--- {title} ---", flush=True)
        try:
            await fn()
        except Exception as exc:  # noqa: BLE001
            check(f"{title} 整段执行未抛异常", False, f"{type(exc).__name__}: {exc}")
            traceback.print_exc()
    await engine.dispose()


def main() -> int:
    asyncio.run(run_async())

    print("\n--- K. 管理端批次视图 ---", flush=True)
    try:
        t_k_admin_views()
    except Exception as exc:  # noqa: BLE001
        check("K. 管理端批次视图 整段执行未抛异常", False, f"{type(exc).__name__}: {exc}")
        traceback.print_exc()

    failed = [name for name, ok, _ in RESULTS if not ok]
    print("\n" + "=" * 66)
    print(f"总计 {len(RESULTS)} 项，PASS {len(RESULTS) - len(failed)}，FAIL {len(failed)}")
    if failed:
        print("失败项：")
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  - {name}   {detail}")
    return 0 if not failed else 1


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        # 临时库跑完即删（含 WAL/SHM）
        for _suffix in ("", "-wal", "-shm"):
            _p = pathlib.Path(f"{DB_PATH}{_suffix}")
            if _p.exists():
                try:
                    _p.unlink()
                except OSError:
                    pass
    raise SystemExit(code)
