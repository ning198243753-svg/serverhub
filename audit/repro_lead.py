"""Lead 范围回归：把 findings-LEAD.md 里「已改」的几条关键修复用可执行断言钉死。

覆盖：
  L-01 qr：缺 Pillow 时降级为 SVG Data URL，而不是抛 ModuleNotFoundError
  L-05 public_error_text：代理出口/凭据脱敏 + 截断
  L-06 login_manager：并发名额在「锁内构造失败」「close 抛异常」两种路径都会归还
  L-09 purchase_queue.scheduled_at(None) 为空 → 无场次入队会立刻被执行（说明为何要拦）

不联网、不占端口。用法：`./.venv/Scripts/python.exe audit/repro_lead.py`
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="serverhub_lead_"))
os.environ.update(
    {
        "APP_ENV": "dev",
        "DATABASE_URL": f"sqlite+aiosqlite:///{(TMP / 'lead.db').as_posix()}",
        "LOG_DIR": str(TMP / "logs"),
        "ADMIN_TOKEN": "x",
        "SEED_DEMO_KEYS": "false",
        "SCHEDULER_ENABLED": "false",
        "PURCHASE_WORKER_ENABLED": "false",
        "LOGIN_CHECK_ENABLED": "false",
        "PROXY_ENABLED": "false",
    }
)

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    # ---------------- L-01: 二维码降级 ----------------
    import qrcode
    import qrcode.image.svg

    from app.services import qr as qr_mod

    png = qr_mod.generate_qr_data_url("https://example.invalid/x")
    check("L-01a 有 Pillow 时输出 PNG Data URL", png.startswith("data:image/png;base64,"))

    # 模拟「运行环境没装 Pillow」：qrcode 的 pil factory 会 `from PIL import Image`
    real_make_image = qrcode.QRCode.make_image

    def boom(self, *args, **kwargs):  # noqa: ANN001, ANN002
        # 只让「PNG（PIL factory）」这条路失败，模拟运行环境没装 Pillow；
        # SVG factory 本身不依赖 Pillow，必须照常工作（否则测的是测试脚本而不是产品代码）
        factory = getattr(self, "image_factory", None)
        if factory is qrcode.image.svg.SvgPathImage:
            return real_make_image(self, *args, **kwargs)
        raise ImportError("No module named 'PIL'")

    qrcode.QRCode.make_image = boom  # type: ignore[method-assign]
    try:
        svg = qr_mod.generate_qr_data_url("https://example.invalid/x")
    finally:
        qrcode.QRCode.make_image = real_make_image  # type: ignore[method-assign]
        qr_mod._png_unavailable = False

    check(
        "L-01b 缺 Pillow 时降级为 SVG Data URL（不再抛 ModuleNotFoundError）",
        svg.startswith("data:image/svg+xml;base64,"),
        svg[:40],
    )

    # ---------------- L-05: 错误文案脱敏 ----------------
    from app.api.v1.endpoints.keys import public_error_text

    cleaned = public_error_text(
        "net::ERR_PROXY_CONNECTION_FAILED at socks5://u:p@10.0.0.9:1080 while "
        "http://user:tok@1.2.3.4:8080/path"
    )
    check(
        "L-05a 所有代理 URL 都被替换",
        cleaned is not None and "10.0.0.9" not in cleaned and "1.2.3.4" not in cleaned,
        repr(cleaned),
    )
    check("L-05b 截断到 200 字符", len(public_error_text("y" * 900) or "") <= 200)
    check("L-05c 空输入返回 None", public_error_text("") is None and public_error_text(None) is None)

    # ---------------- L-06: 登录并发名额不泄漏 ----------------
    from app.core.config import settings
    from app.services import login_manager

    async def scenario_ctor_failure() -> tuple[int, int]:
        settings.login_max_concurrency = 1
        settings.login_queue_timeout = 1.0
        login_manager._semaphore = asyncio.Semaphore(1)  # 重置为 1 个名额
        login_manager._sessions.clear()

        original_client = login_manager.TencentClient

        class Boom:
            def __init__(self, *args, **kwargs):  # noqa: ANN002, ANN003
                raise RuntimeError("constructor failure")

        login_manager.TencentClient = Boom  # type: ignore[assignment]
        try:
            raised = False
            try:
                await login_manager.start_login("KM-2025-AAAA-AAAA", None)
            except RuntimeError:
                raised = True
            after_fail = login_manager._get_semaphore()._value  # noqa: SLF001

            # 名额已归还 → 第二个请求还能立刻拿到名额（不会 1s 超时）
            login_manager.TencentClient = original_client  # type: ignore[assignment]
            login_manager.TencentClient = Boom  # type: ignore[assignment]
            second_ok = True
            try:
                await login_manager.start_login("KM-2025-BBBB-BBBB", None)
            except login_manager.LoginBusyError:
                second_ok = False
            except RuntimeError:
                pass
            return (after_fail, (1 if second_ok else 0), 1 if raised else 0)  # type: ignore[return-value]
        finally:
            login_manager.TencentClient = original_client  # type: ignore[assignment]

    after_fail, second_ok, raised = asyncio.run(scenario_ctor_failure())
    check(
        "L-06a 锁内构造失败后名额被归还",
        after_fail == 1 and raised == 1,
        f"semaphore={after_fail} raised={raised}",
    )
    check(
        "L-06b 失败一次后下一个登录请求仍能拿到名额（不再永久 429）",
        second_ok == 1,
        f"second_ok={second_ok}",
    )

    async def scenario_close_failure() -> int:
        """_poll_login 的 finally 里 close() 抛异常，也必须归还名额。"""
        settings.login_max_concurrency = 1
        login_manager._semaphore = asyncio.Semaphore(1)
        login_manager._sessions.clear()

        class FakeClient:
            page = None

            async def close(self):
                raise RuntimeError("browser already gone")

            async def probe_login_state(self):
                raise RuntimeError("dead")

        session = login_manager.LoginSession(
            key="KM-2025-CCCC-CCCC", client=FakeClient(), slot_acquired=True
        )
        await login_manager._get_semaphore().acquire()
        settings.login_qr_timeout = 0  # 立刻走到 finally
        await login_manager._poll_login(session)
        return login_manager._get_semaphore()._value  # noqa: SLF001

    value = asyncio.run(scenario_close_failure())
    check("L-06c close() 抛异常时名额仍被归还", value == 1, f"semaphore={value}")

    # ---------------- L-09: 无场次 → not_before 为空（会立刻执行） ----------------
    from app.services.purchase_queue import scheduled_at

    check(
        "L-09a session_time=None → not_before=None（worker 会立刻领取，故必须拦在入队前）",
        scheduled_at(None) is None,
    )

    print("\n" + "=" * 60)
    print(f"总计 {len(PASS) + len(FAIL)} 项，PASS {len(PASS)}，FAIL {len(FAIL)}")
    if FAIL:
        print("失败项：" + ", ".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    import shutil

    try:
        raise SystemExit(main())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
