"""单 IP 出口（无代理）的共享限流与头部一致性回归。

背景：用户当前没有多 IP 出口，5 张卡密共用手机/服务器的公网 IP。
408 是按出口 IP 判的硬惩罚，所以「5 个任务各自动放开并发」= 互相把对方打死。

覆盖：
  A1  无代理时也必须限流（旧实现 proxy=None 直接返回 None = 不限）
  A2  上限 = seckill_http_max_inflight_direct，实测并发不超过它
  A3  设为 0 表示不限（保留逃生阀）
  A4  不同事件循环不共享同一个信号量（避免绑死建在旧 loop 上的 Semaphore）
  A5  有代理时仍按 seckill_http_max_inflight_per_slot 分别限
  B1  请求头补齐 sec-ch-ua / accept-language / priority / accept
  B2  开关关闭时回到精简头（可回退）
  B3  下单与探测用同一套头（否则「探测过、开火被拒」无法解释）

用法：PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/repro_direct_egress.py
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

TMP = Path(tempfile.mkdtemp(prefix="serverhub_egress_"))
os.environ.update(
    {
        "APP_ENV": "dev",
        "DATABASE_URL": f"sqlite+aiosqlite:///{(TMP / 'e.db').as_posix()}",
        "LOG_DIR": str(TMP / "logs"),
        "ADMIN_TOKEN": "x",
        "SCHEDULER_ENABLED": "false",
        "PURCHASE_WORKER_ENABLED": "false",
        "LOGIN_CHECK_ENABLED": "false",
        "SEED_DEMO_KEYS": "false",
    }
)

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


async def measure_peak(limiter, n: int, hold: float = 0.05) -> int:
    """并发 n 个任务拿同一把闸，返回实测最大并发数。"""
    peak = 0
    current = 0
    lock = asyncio.Lock()

    async def worker() -> None:
        nonlocal peak, current
        if limiter is None:
            await asyncio.sleep(hold)
            return
        async with limiter:
            async with lock:
                current += 1
                peak = max(peak, current)
            await asyncio.sleep(hold)
            async with lock:
                current -= 1

    await asyncio.gather(*(worker() for _ in range(n)))
    return peak


async def main_async() -> None:
    from app.core.config import settings
    from app.services import tencent

    # ---- A1/A2：无代理必须限流，且上限生效 ----
    settings.seckill_http_max_inflight_direct = 3
    limiter = tencent._slot_inflight.acquire(None)  # noqa: SLF001
    check("A1 无代理时也返回信号量（旧实现返回 None=不限）", limiter is not None)
    peak = await measure_peak(limiter, 12)
    check("A2 单 IP 并发被压到上限内", peak <= 3, f"peak={peak} limit=3")

    # ---- A3：0 = 不限（逃生阀） ----
    settings.seckill_http_max_inflight_direct = 0
    tencent._slot_inflight._limits.clear()  # noqa: SLF001
    check(
        "A3 上限设 0 时退回不限（逃生阀）",
        tencent._slot_inflight.acquire(None) is None,  # noqa: SLF001
    )

    # ---- A4：闸以事件循环为键（不同 loop 不共享，避免拿到绑死旧 loop 的 Semaphore） ----
    settings.seckill_http_max_inflight_direct = 3
    tencent._slot_inflight._limits.clear()  # noqa: SLF001
    tencent._slot_inflight.acquire(None)  # noqa: SLF001
    keys = list(tencent._slot_inflight._limits)  # noqa: SLF001
    check(
        "A4 闸以 (事件循环 id, 出口) 为键",
        bool(keys)
        and all(
            isinstance(k, tuple)
            and len(k) == 2
            and k[0] == id(asyncio.get_running_loop())
            for k in keys
        ),
        f"keys={keys}",
    )

    # ---- A5：有代理时按 per_slot 限，且与 direct 互不影响 ----
    settings.seckill_http_max_inflight_per_slot = 2
    settings.seckill_http_max_inflight_direct = 5
    tencent._slot_inflight._limits.clear()  # noqa: SLF001
    sem_proxy = tencent._slot_inflight.acquire("http://127.0.0.1:21001")  # noqa: SLF001
    sem_direct = tencent._slot_inflight.acquire(None)  # noqa: SLF001
    check("A5 代理出口与直连使用不同的闸", sem_proxy is not sem_direct)
    peak_proxy = await measure_peak(sem_proxy, 8)
    check("A5b 代理出口按 per_slot 上限压制", peak_proxy <= 2, f"peak={peak_proxy}")

    # ---- B1/B2：请求头 ----
    from app.services.activity import current as current_activity

    settings.seckill_http_browser_headers = True
    act = current_activity()
    headers = tencent._http_purchase_headers("skey=1", "csrf", act)  # noqa: SLF001
    need = {"sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
            "accept-language", "priority", "accept"}
    missing = need - {k.lower() for k in headers}
    check("B1 补齐 Chrome 风格请求头", not missing, f"缺失={sorted(missing)}")
    check(
        "B1b 关键业务头未被破坏",
        all(
            k in headers
            for k in ("User-Agent", "Content-Type", "Origin", "Referer",
                      "Cookie", "x-csrf-token")
        ),
    )

    settings.seckill_http_browser_headers = False
    slim = tencent._http_purchase_headers("skey=1", "csrf", act)  # noqa: SLF001
    check("B2 开关关闭时回到精简头（可回退）", "sec-ch-ua" not in slim)

    # ---- B3：探测与下单共用同一套头 ----
    import inspect

    src = inspect.getsource(tencent.check_goods_available)
    check(
        "B3 check_goods_available 复用 _http_purchase_headers",
        "_http_purchase_headers(" in src,
    )


def main() -> int:
    asyncio.run(main_async())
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
