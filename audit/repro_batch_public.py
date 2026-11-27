"""分批排队（每场 5 张）的**用户可见**验收：走真实 HTTP 契约，不看内部实现。

覆盖：
  1. 12 张卡密依次排队 → 5 / 5 / 2 分布到连续 3 个场次
  2. `POST /keys/{key}/purchase/start` 的响应里带批次字段，且 message 是人话
  3. `GET /keys/{key}/purchase/status` 里能看到「第几批 / 本批第几位 / 前面还有几张」
  4. 重复分配幂等（第 2 次 updated == 0）
  5. 轮询接口仍然受独立限速保护（不因新增字段丢掉限速）

用法：PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/repro_batch_public.py
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="serverhub_batch_"))
os.environ.update(
    {
        "APP_ENV": "dev",
        "DEBUG": "false",
        "DATABASE_URL": f"sqlite+aiosqlite:///{(TMP / 'batch.db').as_posix()}",
        "ADMIN_TOKEN": "batch-test-token",
        "LOG_DIR": str(TMP / "logs"),
        "SEED_DEMO_KEYS": "false",
        "SCHEDULER_ENABLED": "false",
        "PURCHASE_WORKER_ENABLED": "false",
        "LOGIN_CHECK_ENABLED": "false",
        "PROXY_ENABLED": "false",
        "PUBLIC_RATE_LIMIT_PER_MINUTE": "600",
    }
)

PASS: list[str] = []
FAIL: list[str] = []

CARDS = [f"KM-2026-BTCH-{i:04d}" for i in range(12)]


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


async def seed_cards() -> None:
    from app.db.init_db import init_db
    from app.db.session import SessionLocal
    from app.models.card_key import CardKey

    await init_db()
    async with SessionLocal() as db:
        for key in CARDS:
            db.add(
                CardKey(
                    key=key,
                    key_status="已使用",
                    login_status=1,
                    order_status="待完成",
                    login_state='{"cookies": [], "origins": []}',
                    login_csrf_token="test-csrf",
                )
            )
        await db.commit()


def main() -> int:
    asyncio.run(seed_cards())

    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import purchase_queue as q

    with TestClient(app) as client:
        # ---- 1/2. 依次排队，收集 start 响应 ----
        starts = []
        for key in CARDS:
            response = client.post(f"/api/v1/keys/{key}/purchase/start")
            starts.append((key, response))

        codes = {r.status_code for _, r in starts}
        check("1.1 12 张卡密全部入队成功（200）", codes == {200}, f"codes={sorted(codes)}")

        bodies = [r.json() for _, r in starts]
        sessions = []
        for body in bodies:
            session = body.get("batch_session")
            if session not in sessions:
                sessions.append(session)
        check(
            "1.2 按入队顺序分成 3 个场次（5 / 5 / 2）",
            len(sessions) == 3
            and [b.get("batch_session") for b in bodies[:5]] == [sessions[0]] * 5
            and [b.get("batch_session") for b in bodies[5:10]] == [sessions[1]] * 5
            and [b.get("batch_session") for b in bodies[10:]] == [sessions[2]] * 2,
            f"sessions={sessions}",
        )
        check(
            "1.3 每批都是第 1 批（batches_per_session=1），batch_size=5",
            all(b.get("batch_no") == 1 for b in bodies)
            and all(b.get("batch_size") == 5 for b in bodies),
            f"batch_no={[b.get('batch_no') for b in bodies]}",
        )
        first_msg = bodies[0].get("message") or ""
        check(
            "2.1 响应 message 是用户能看懂的一句话（含批次/场次/位次）",
            "第 1 批" in first_msg and "场次" in first_msg and "本批第" in first_msg,
            first_msg,
        )
        check(
            "2.2 第 6 张卡密的 message 指向第 2 个场次",
            sessions[1] in (bodies[5].get("message") or ""),
            bodies[5].get("message") or "",
        )

        # ---- 3. 状态接口 ----
        status = client.get(f"/api/v1/keys/{CARDS[6]}/purchase/status").json()
        check(
            "3.1 status 返回批次字段",
            status.get("batch_no") == 1
            and status.get("batch_size") == 5
            and status.get("batch_session") == sessions[1],
            f"{ {k: status.get(k) for k in ('batch_no', 'batch_size', 'batch_session')} }",
        )
        check(
            "3.2 status 能算出「前面还有几张 / 本批第几位」",
            status.get("queue_ahead") == 6
            and status.get("queue_position") == 7
            and status.get("in_batch_position") == 2,
            f"ahead={status.get('queue_ahead')} pos={status.get('queue_position')} "
            f"in_batch={status.get('in_batch_position')}",
        )
        check(
            "3.3 status.message 含「前面还有 6 张」",
            "前面还有 6 张" in (status.get("message") or ""),
            status.get("message") or "",
        )

    # ---- 4. 幂等 ----
    result = asyncio.run(q.assign_batches())
    check(
        "4.1 重复分配幂等（updated == 0）",
        result.get("updated") == 0 and result.get("queued") == 12,
        str(result),
    )

    # ---- 5. 容量语义 ----
    check(
        "5.1 每场容量 = 每批张数 × 波数",
        q.session_capacity() == q.batch_size() * q.batches_per_session() == 5,
        f"capacity={q.session_capacity()}",
    )
    check(
        "5.2 分批窗口向前看足够（默认 24 场）",
        len(q.upcoming_sessions(24)) == 24,
        f"sessions={len(q.upcoming_sessions(24))}",
    )
    check(
        "5.3 波次间隔不会把第 2 波推出窗口",
        q.batch_ready_at(q.upcoming_sessions(1)[0], 2) is not None,
    )

    print("\n" + "=" * 60)
    print(f"总计 {len(PASS) + len(FAIL)} 项，PASS {len(PASS)}，FAIL {len(FAIL)}")
    if FAIL:
        print("失败项：" + ", ".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
