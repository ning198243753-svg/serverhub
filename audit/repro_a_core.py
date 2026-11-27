"""API/核心层审计复现脚本（子代理 A：`api-core-audit`）。

两种模式，均在临时目录内跑，不写仓库 `data/`、不联网：

    # GREEN：修复后验收断言（25 项，退出码 0 = 全通过）
    ./.venv/Scripts/python.exe audit/repro_a_core.py

    # RED：回放修复前的旧实现，证明问题真实存在（每项都打印 RED ...）
    ./.venv/Scripts/python.exe audit/repro_a_core.py --red

覆盖：audit.log_event / core.ratelimit / api.deps.client_ip / db.init_db 迁移幂等 /
runtime_config 与 activity 的多进程缓存 / secretbox 轮换 / deps 非 ASCII 口令。
"""

import asyncio
import importlib
import json
import os
import pathlib
import sys
import tempfile
from datetime import datetime

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BASE = pathlib.Path(tempfile.mkdtemp(prefix="sh_repro_a_"))
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{(BASE / 't.db').as_posix()}"
os.environ["LOG_DIR"] = str(BASE / "logs")
os.environ["RUNTIME_CONFIG_PATH"] = str(BASE / "runtime.json")
os.environ["ACTIVITY_CONFIG_PATH"] = str(BASE / "activity.json")
os.environ["ADMIN_TOKEN"] = "secret-token"
os.environ["LOGIN_STATE_KEY"] = ""
os.environ["APP_ENV"] = "dev"
os.environ["SEED_DEMO_KEYS"] = "false"

FAILED: list[str] = []
RED_MODE = "--red" in sys.argv


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


def red(name: str, reproduced: bool, detail: str = "") -> None:
    tag = "RED 已复现" if reproduced else "RED 未复现"
    print(f"[{tag}] {name}" + (f" — {detail}" if detail else ""))
    if not reproduced:
        FAILED.append(f"RED:{name}")


# ---------------------------------------------------------------- RED：旧实现


async def red_all() -> None:
    from cryptography.fernet import Fernet, InvalidToken
    from starlette.requests import Request

    from app.api.deps import client_ip as new_client_ip

    # 1) audit.log_event 的 detail 序列化在 try 之外
    try:
        json.dumps({"expires": datetime(2026, 1, 1, 12, 0)})
    except TypeError as exc:
        red("R-01 旧 log_event 遇 datetime detail 抛异常", True, f"TypeError: {exc}")
    else:
        red("R-01 旧 log_event 遇 datetime detail 抛异常", False, "未抛异常")

    # 2) 旧限流：表满整表 clear → 计数归零
    import time
    from collections import deque

    buckets: dict[str, deque] = {}
    max_keys = 10_000

    def old_allow(key: str, limit: int, window: float) -> bool:
        now = time.monotonic()
        if len(buckets) > max_keys:
            buckets.clear()
        bucket = buckets.setdefault(key, deque())
        cutoff = now - window
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True

    for _ in range(5):
        old_allow("victim", 5, 60.0)
    blocked = not old_allow("victim", 5, 60.0)
    for i in range(max_keys + 1):
        old_allow(f"spoof-{i}", 5, 60.0)
    bypassed = old_allow("victim", 5, 60.0)
    red(
        "R-02 旧限流表满清空后受害者计数归零",
        blocked and bypassed,
        f"清空前被限={blocked} 灌键后放行={bypassed}",
    )

    # 3) 旧 client_ip：无条件信任 CF / XFF
    def old_client_ip(request: Request) -> str:
        cf = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf:
            return cf
        forwarded = (request.headers.get("x-forwarded-for") or "").strip()
        if forwarded:
            return forwarded.split(",")[0].strip() or "unknown"
        return request.client.host if request.client else "unknown"

    def make(peer: str, headers: list[tuple[bytes, bytes]]) -> Request:
        return Request(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/",
                "raw_path": b"/",
                "query_string": b"",
                "root_path": "",
                "headers": headers,
                "client": (peer, 12345),
                "server": ("testserver", 80),
            }
        )

    req = make("8.8.8.8", [(b"cf-connecting-ip", b"1.1.1.1")])
    old_value = old_client_ip(req)
    new_value = new_client_ip(req)
    red(
        "R-03 旧 client_ip 接受公网请求伪造的 CF 头",
        old_value == "1.1.1.1" and new_value == "8.8.8.8",
        f"旧={old_value} 新={new_value}",
    )

    # 4) 旧 init_db：每次启动都置空 active_key 再回填，与并发入队撞唯一索引
    from sqlalchemy import text

    from app.db.init_db import init_db
    from app.db.session import engine

    await init_db()  # 建表（首次迁移会把 uq_purchase_jobs_active_key 建出来）
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM purchase_jobs"))
        await conn.execute(
            text(
                "INSERT INTO purchase_jobs (card_key, status, active_key, message, created_at) "
                "VALUES ('KM-2025-TEST-0001', 'running', 'KM-2025-TEST-0001', 'x', CURRENT_TIMESTAMP)"
            )
        )
        await conn.execute(text("UPDATE purchase_jobs SET active_key = NULL"))
        await conn.execute(
            text(
                "INSERT INTO purchase_jobs (card_key, status, active_key, message, created_at) "
                "VALUES ('KM-2025-TEST-0001', 'queued', 'KM-2025-TEST-0001', 'x', CURRENT_TIMESTAMP)"
            )
        )
        try:
            await conn.execute(
                text(
                    "UPDATE purchase_jobs SET active_key = card_key "
                    "WHERE status IN ('queued', 'running')"
                )
            )
        except Exception as exc:  # noqa: BLE001
            red("R-04 旧迁移重建唯一索引撞 IntegrityError", True, type(exc).__name__)
        else:
            red("R-04 旧迁移重建唯一索引撞 IntegrityError", False, "未冲突")
        await conn.execute(text("DELETE FROM purchase_jobs"))

    # 5) 旧 secretbox：单个 Fernet，换 key 即解不开
    old_key = Fernet.generate_key().decode()
    new_key = Fernet.generate_key().decode()
    token = "enc:v1:" + Fernet(old_key.encode()).encrypt(b"cookie").decode()
    try:
        Fernet(new_key.encode()).decrypt(token[len("enc:v1:"):].encode())
    except InvalidToken:
        red("R-05 旧 secretbox 换 key 后历史登录态不可读", True, "InvalidToken")
    else:
        red("R-05 旧 secretbox 换 key 后历史登录态不可读", False, "意外解开了")


# ---------------------------------------------------------------- GREEN：修复后


async def case_audit() -> None:
    from sqlalchemy import select

    from app.db.init_db import init_db
    from app.db.session import SessionLocal
    from app.models.operation_log import OperationLog
    from app.services.audit import log_event

    await init_db()
    try:
        await log_event(
            "check",
            "check_single",
            "登录态检测",
            detail={"expires": datetime(2026, 1, 1, 12, 0), "csrf_token": "leak-me"},
        )
    except Exception as exc:  # noqa: BLE001
        check("A-01 log_event(datetime detail) 不再抛异常", False, f"{type(exc).__name__}: {exc}")
        return
    async with SessionLocal() as db:
        row = (
            await db.execute(
                select(OperationLog).where(OperationLog.action == "check_single")
            )
        ).scalars().first()
    detail = row.detail if row else ""
    check("A-01 log_event 接受 datetime 并落库", bool(row), repr(detail)[:120])
    check("A-01b detail 中敏感字段被打码", row is not None and "leak-me" not in detail and "***" in detail, repr(detail)[:160])
    check("A-01c datetime 被序列化为字符串", row is not None and "2026-01-01 12:00" in detail, repr(detail)[:160])


def case_ratelimit() -> None:
    import app.core.ratelimit as rl

    for _ in range(5):
        rl.allow("t", "victim-ip", 5, 60.0)
    blocked_before = not rl.allow("t", "victim-ip", 5, 60.0)
    denied_flood = 0
    for i in range(rl.MAX_KEYS_PER_SCOPE + 1):
        if not rl.allow("t", f"spoof-{i}", 5, 60.0):
            denied_flood += 1
    still_blocked = not rl.allow("t", "victim-ip", 5, 60.0)
    check("A-02 灌满假键后受害者仍被限流（不再整表清空）", blocked_before and still_blocked,
          f"灌键前被限={blocked_before} 灌键后仍被限={still_blocked} 表大小≈{len(rl._buckets)}")
    check("A-02b 内存表规模受 MAX_KEYS_PER_SCOPE 约束", len(rl._buckets) <= rl.MAX_KEYS_PER_SCOPE, str(len(rl._buckets)))
    check("A-02c 表满后新键被拒绝（失败关闭而非重置）", denied_flood > 0, f"被拒 {denied_flood} 次")
    rl.allow("t-longkey", "x" * 5000, 5, 60.0)
    lens = [len(k[1]) for k in rl._buckets if k[0] == "t-longkey"]
    check("A-02d 超长限流键被截断", lens == [rl.MAX_KEY_LEN], f"实际长度={lens}")


def case_client_ip() -> None:
    from starlette.requests import Request

    from app.api.deps import client_ip

    def make(peer: str, headers: list[tuple[bytes, bytes]]) -> str:
        return client_ip(
            Request(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": "/",
                    "raw_path": b"/",
                    "query_string": b"",
                    "root_path": "",
                    "headers": headers,
                    "client": (peer, 12345),
                    "server": ("testserver", 80),
                }
            )
        )

    check("A-03 公网对端伪造 CF 头被忽略", make("8.8.8.8", [(b"cf-connecting-ip", b"1.1.1.1")]) == "8.8.8.8")
    check("A-03b 公网对端伪造 XFF 被忽略", make("8.8.8.8", [(b"x-forwarded-for", b"<script>, 10.0.0.1")]) == "8.8.8.8")
    check("A-03c 内网对端（容器网桥等）不默认可信", make("172.17.0.1", [(b"cf-connecting-ip", b"1.1.1.1")]) == "172.17.0.1")
    check("A-03d 回环对端（隧道）信任 CF-Connecting-IP", make("127.0.0.1", [(b"cf-connecting-ip", b"1.1.1.1")]) == "1.1.1.1")
    check("A-03e 回环对端信任 XFF 首跳", make("127.0.0.1", [(b"x-forwarded-for", b"9.9.9.9, 127.0.0.1")]) == "9.9.9.9")
    check("A-03f IPv4-mapped 回环地址同样可信", make("::ffff:127.0.0.1", [(b"cf-connecting-ip", b"1.1.1.1")]) == "1.1.1.1")


async def case_init_db() -> None:
    from sqlalchemy import text

    from app.db.init_db import init_db
    from app.db.session import engine

    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM purchase_jobs"))
        await conn.execute(
            text(
                "INSERT INTO purchase_jobs (card_key, status, active_key, message, created_at) "
                "VALUES ('KM-2025-TEST-0001', 'running', 'KM-2025-TEST-0001', 'running', CURRENT_TIMESTAMP)"
            )
        )
    await init_db()  # 第二次启动：唯一索引已存在 → 破坏性迁移整段跳过
    async with engine.begin() as conn:
        rows = (
            await conn.execute(
                text("SELECT status, active_key FROM purchase_jobs WHERE card_key='KM-2025-TEST-0001'")
            )
        ).fetchall()
        indexes = {
            row[1] for row in (await conn.execute(text("PRAGMA index_list(purchase_jobs)"))).fetchall()
        }
    check("A-04 重启不再重置运行中任务的 active_key/status", rows == [("running", "KM-2025-TEST-0001")], str(rows))
    check("A-04b 唯一索引存在", "uq_purchase_jobs_active_key" in indexes, str(sorted(indexes)))


def case_runtime_config() -> None:
    from app.services import runtime_config

    path = pathlib.Path(os.environ["RUNTIME_CONFIG_PATH"])
    first = runtime_config.purchase_mode()
    path.write_text('{"purchase_mode": "http"}', encoding="utf-8")
    second = runtime_config.purchase_mode()
    check("A-05 别的进程改 runtime.json 后本进程自动生效", first == "browser" and second == "http", f"改前={first} 改后={second}")
    runtime_config.set_purchase_mode("browser")
    check("A-05b set_purchase_mode 落盘并可读回", json.loads(path.read_text(encoding="utf-8"))["purchase_mode"] == "browser")
    leftovers = [p.name for p in path.parent.glob("*.tmp")]
    check("A-05c 写盘不残留临时文件", not leftovers, str(leftovers))


def case_activity() -> None:
    from app.services import activity

    path = pathlib.Path(os.environ["ACTIVITY_CONFIG_PATH"])
    path.unlink(missing_ok=True)
    activity.reload()
    first = activity.current().name
    path.write_text(json.dumps({"name": "新活动"}, ensure_ascii=False), encoding="utf-8")
    second = activity.current().name
    check("A-06 activity.json 改动后热加载生效", second == "新活动", f"改前={first[:12]}... 改后={second}")
    check("A-06b 未配置字段仍沿用默认值", activity.current().act_id == 1897632168296710, str(activity.current().act_id))


def case_secretbox() -> None:
    from cryptography.fernet import Fernet

    import app.core.config as cfg
    import app.services.secretbox as sb

    old_key = Fernet.generate_key().decode()
    os.environ["LOGIN_STATE_KEY"] = old_key
    cfg.get_settings.cache_clear()
    cfg.settings = cfg.get_settings()
    sb = importlib.reload(sb)
    token = sb.encrypt_text('{"cookies": []}')
    check("A-07 单 key 加密可用", bool(token and token.startswith(sb.PREFIX)), str(token)[:20])

    new_key = Fernet.generate_key().decode()
    os.environ["LOGIN_STATE_KEY"] = f"{new_key},{old_key}"
    cfg.get_settings.cache_clear()
    cfg.settings = cfg.get_settings()
    sb = importlib.reload(sb)
    check("A-07b 轮换（新 key,旧 key）仍能解密历史数据", sb.decrypt_text(token) == '{"cookies": []}', repr(sb.decrypt_text(token)))

    token2 = sb.encrypt_text("x")
    os.environ["LOGIN_STATE_KEY"] = new_key
    cfg.get_settings.cache_clear()
    cfg.settings = cfg.get_settings()
    sb = importlib.reload(sb)
    check("A-07c 轮换后新写入用新 key（旧 key 也解）", sb.decrypt_text(token2) == "x", str(token2)[:16])

    os.environ["LOGIN_STATE_KEY"] = "not-a-fernet-key"
    cfg.get_settings.cache_clear()
    cfg.settings = cfg.get_settings()
    sb = importlib.reload(sb)
    check("A-07d 非法 key 不抛异常、降级明文", sb.encrypt_text("plain") == "plain", repr(sb.encrypt_text("plain")))


def case_compare_digest() -> None:
    from fastapi import HTTPException
    from starlette.requests import Request

    from app.api.deps import require_admin

    request = Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
        }
    )
    try:
        asyncio.run(require_admin(request, x_admin_token="口令-中文"))
    except HTTPException as exc:
        check("A-08 非 ASCII 口令不再抛 TypeError（401）", exc.status_code == 401, f"{exc.status_code}: {exc.detail}")
    except Exception as exc:  # noqa: BLE001
        check("A-08 非 ASCII 口令不再抛 TypeError（401）", False, f"{type(exc).__name__}: {exc}")
    else:
        check("A-08 非 ASCII 口令不再抛 TypeError（401）", False, "放行")


def main() -> int:
    if RED_MODE:
        asyncio.run(red_all())
    else:
        asyncio.run(case_audit())
        case_ratelimit()
        case_client_ip()
        asyncio.run(case_init_db())
        case_runtime_config()
        case_activity()
        case_secretbox()
        case_compare_digest()

    print("\n" + "=" * 60)
    if FAILED:
        print(f"失败 {len(FAILED)} 项：" + ", ".join(FAILED))
    else:
        print("全部通过" if not RED_MODE else "RED 全部复现")
    return 1 if FAILED else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        import shutil

        shutil.rmtree(BASE, ignore_errors=True)
