"""两种抢购通道的「到点精度」实测对比（离线，不联网）。

比较对象：
  A. HTTP 通道当前的等待实现 `purchase_manager._wait_until_session_start`
     —— 粗等循环 `asyncio.sleep(min(remaining, 5.0))`，没有最后一段单调时钟精对齐。
  B. 浏览器通道的等待实现 `TencentClient.wait_for_session` 的核心
     —— 粗等之后用 monotonic 做 20ms 粒度的精对齐（本脚本用等价实现复刻，不启动浏览器）。
  C. 拟议的改进版：粗等留出 50ms 余量 + monotonic 2ms 粒度精对齐。

指标：`实际醒来时刻 - 目标发射时刻`（负=提前，正=迟到），单位 ms。
样本量每个实现 30 次，目标时刻取 `now + 1.2s`。

用法：PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/bench_channel_timing.py
"""

from __future__ import annotations

import asyncio
import os
import statistics
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="serverhub_bench_"))
os.environ.update(
    {
        "APP_ENV": "dev",
        "DATABASE_URL": f"sqlite+aiosqlite:///{(TMP / 'b.db').as_posix()}",
        "LOG_DIR": str(TMP / "logs"),
        "ADMIN_TOKEN": "x",
        "SCHEDULER_ENABLED": "false",
        "PURCHASE_WORKER_ENABLED": "false",
        "LOGIN_CHECK_ENABLED": "false",
        "PROXY_ENABLED": "false",
        "SEED_DEMO_KEYS": "false",
    }
)

SAMPLES = 30
LEAD_SECONDS = 1.2


async def wait_http_current(target_dt, offset_ms: int, advance_ms: int) -> None:
    """复刻 purchase_manager._wait_until_session_start 的当前实现。"""
    from app.core.timeutil import now_local

    advance = timedelta(milliseconds=max(0, advance_ms))
    start_at = target_dt - advance
    while True:
        now = now_local() + timedelta(milliseconds=offset_ms)
        remaining = (start_at - now).total_seconds()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, 5.0))


async def wait_browser_style(target_dt, offset_ms: int, advance_ms: int) -> None:
    """复刻 TencentClient.wait_for_session 的核心（20ms 粒度单调对齐）。"""
    import time

    from app.core.timeutil import now_local

    target = target_dt
    deadline_ms = max(0, advance_ms)
    while True:
        now = now_local() + timedelta(milliseconds=offset_ms)
        remaining = (target - now).total_seconds()
        if remaining <= deadline_ms / 1000.0:
            break
        await asyncio.sleep(min(1.0, max(0.02, remaining - deadline_ms / 1000.0)))

    server_now = now_local() + timedelta(milliseconds=offset_ms)
    fire_mono = (
        time.monotonic() + (target - server_now).total_seconds() - deadline_ms / 1000.0
    )
    while True:
        left = fire_mono - time.monotonic()
        if left <= 0:
            return
        await asyncio.sleep(min(left, 0.02))


async def wait_proposed(target_dt, offset_ms: int, advance_ms: int) -> None:
    """拟议改进：粗等留 50ms 余量 + 2ms 粒度单调精对齐。"""
    import time

    from app.core.timeutil import now_local

    fire_at = target_dt - timedelta(milliseconds=max(0, advance_ms))
    guard = 0.05
    while True:
        now = now_local() + timedelta(milliseconds=offset_ms)
        remaining = (fire_at - now).total_seconds()
        if remaining <= guard:
            break
        await asyncio.sleep(min(remaining - guard, 5.0))

    server_now = now_local() + timedelta(milliseconds=offset_ms)
    fire_mono = time.monotonic() + (fire_at - server_now).total_seconds()
    while True:
        left = fire_mono - time.monotonic()
        if left <= 0:
            return
        await asyncio.sleep(min(left, 0.002))


async def wait_real(target_dt, offset_ms: int, advance_ms: int) -> None:
    """直接调用生产代码里的真实实现（改完之后用于对比）。"""
    from app.services.purchase_manager import _wait_until_session_start

    await _wait_until_session_start(target_dt, offset_ms, None, advance_ms=advance_ms)


async def measure(fn, name: str) -> list[float]:
    import time

    from app.core.timeutil import now_local

    drifts: list[float] = []
    for _ in range(SAMPLES):
        target = now_local() + timedelta(seconds=LEAD_SECONDS)
        # 目标发射时刻 = target - advance
        fire_wall = target - timedelta(milliseconds=800)
        fire_mono = time.monotonic() + (fire_wall - now_local()).total_seconds()
        await fn(target, 0, 800)
        drifts.append((time.monotonic() - fire_mono) * 1000)
    return drifts


def describe(name: str, drifts: list[float]) -> None:
    drifts_sorted = sorted(drifts)
    p50 = statistics.median(drifts_sorted)
    p90 = drifts_sorted[int(len(drifts_sorted) * 0.9) - 1]
    worst = drifts_sorted[-1]
    best = drifts_sorted[0]
    print(
        f"{name:<22} n={len(drifts):<3} "
        f"平均={statistics.mean(drifts):+7.2f}ms  "
        f"p50={p50:+7.2f}ms  p90={p90:+7.2f}ms  "
        f"最好={best:+6.2f}ms  最差={worst:+7.2f}ms  "
        f"抖动(σ)={statistics.pstdev(drifts):6.2f}ms"
    )


async def main() -> None:
    print(f"平台={sys.platform}  python={sys.version.split()[0]}  样本={SAMPLES}\n")
    a = await measure(wait_http_current, "A")
    b = await measure(wait_browser_style, "B")
    c = await measure(wait_proposed, "C")
    d = await measure(wait_real, "D")
    describe("A HTTP 旧实现(复刻)", a)
    describe("B 浏览器式(20ms 单调)", b)
    describe("C 拟议改进(2ms 单调)", c)
    describe("D 生产代码(改进后)", d)
    print(
        "\n迟到 >50ms 的比例："
        f"A={sum(1 for x in a if x > 50) / len(a):.0%}  "
        f"B={sum(1 for x in b if x > 50) / len(b):.0%}  "
        f"C={sum(1 for x in c if x > 50) / len(c):.0%}"
    )
    print(
        "迟到 >200ms 的比例："
        f"A={sum(1 for x in a if x > 200) / len(a):.0%}  "
        f"B={sum(1 for x in b if x > 200) / len(b):.0%}  "
        f"C={sum(1 for x in c if x > 200) / len(c):.0%}"
    )


if __name__ == "__main__":
    import shutil

    try:
        asyncio.run(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
