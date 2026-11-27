"""接口级回归：用 TestClient 跑真实 ASGI 应用，验证审计改动没有破坏契约。

覆盖：
  1. 健康检查
  2. 卡密查询的格式校验 / 不存在 / 正常返回
  3. 管理接口鉴权（无 token 401、正确 token 200、非 dev + 空 ADMIN_TOKEN 503 fail-closed）
  4. /keys/{key}/login/status 的独立限速（第 N+1 次 429）
  5. 单端口 SPA 托管与路径穿越防护
  6. 真实错误文案脱敏（代理出口凭据不外泄）

用法：
    ./.venv/Scripts/python.exe audit/smoke_api.py
退出码 0 表示全部通过。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP_DIR = Path(tempfile.mkdtemp(prefix="serverhub_smoke_"))
DB_FILE = TMP_DIR / "smoke.db"
ADMIN_TOKEN = "smoke-admin-token-0123456789"

# 必须在 import app.* 之前注入环境
os.environ.update(
    {
        "APP_ENV": "dev",
        "DEBUG": "false",
        "DATABASE_URL": f"sqlite+aiosqlite:///{DB_FILE.as_posix()}",
        "ADMIN_TOKEN": ADMIN_TOKEN,
        "LOG_DIR": str(TMP_DIR / "logs"),
        "SEED_DEMO_KEYS": "true",
        "SCHEDULER_ENABLED": "false",
        "PURCHASE_WORKER_ENABLED": "false",
        "LOGIN_CHECK_ENABLED": "false",
        "PROXY_ENABLED": "false",
        "PUBLIC_RATE_LIMIT_PER_MINUTE": "120",
        "CORS_ORIGINS": '["http://localhost:8080"]',
    }
)

PASS, FAIL = [], []


def check(name: str, condition: bool, detail: str = "") -> None:
    (PASS if condition else FAIL).append(name)
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        # 1. 健康检查
        r = client.get("/api/v1/health")
        check("1.1 /health 200 且 status=ok", r.status_code == 200 and r.json().get("status") == "ok", str(r.json()))

        # 2. 卡密查询
        r = client.post("/api/v1/keys/query", json={"key": "not-a-key"})
        check("2.1 非法格式 400", r.status_code == 400, f"{r.status_code}")
        r = client.post("/api/v1/keys/query", json={"key": "KM-2025-ZZ99-0000"})
        check("2.2 不存在 404", r.status_code == 404, f"{r.status_code}")
        r = client.post("/api/v1/keys/query", json={"key": "KM-2025-UN01-0001"})
        body = r.json()
        check(
            "2.3 演示卡密查询 200 且二维码是 data URL",
            r.status_code == 200 and str(body.get("qr_code_image", "")).startswith("data:image"),
            f"{r.status_code}",
        )
        # 关键契约字段必须还在
        keys = set(body)
        need = {"key", "qr_code_image", "key_status", "login_status", "session_time",
                "region", "order_status", "pay_url", "fail_reason"}
        check("2.4 响应字段契约未变", need <= keys, f"缺失={sorted(need - keys)}")

        # 3. 管理接口鉴权
        r = client.get("/api/v1/admin/keys")
        check("3.1 无 token 访问管理接口 401", r.status_code == 401, f"{r.status_code}")
        r = client.get("/api/v1/admin/keys", headers={"X-Admin-Token": "wrong"})
        check("3.2 错误 token 401", r.status_code == 401, f"{r.status_code}")
        r = client.get("/api/v1/admin/keys", headers={"X-Admin-Token": ADMIN_TOKEN})
        check("3.3 正确 token 200", r.status_code == 200, f"{r.status_code}")

        # 4. 状态轮询限速：临时把「每分钟基础额度」压到 1、倍数压到 2，
        #    等价于状态接口 2/min，无需打 700 多次请求
        from app.api.v1 import endpoints as _ep  # noqa: F401
        from app.api.v1.endpoints import keys as keys_mod

        base_before = keys_mod.settings.public_rate_limit_per_minute
        mult_before = getattr(keys_mod, "_STATUS_POLL_MULTIPLIER", 6)
        keys_mod.settings.public_rate_limit_per_minute = 1
        keys_mod._STATUS_POLL_MULTIPLIER = 2
        try:
            codes = []
            for _ in range(6):
                codes.append(
                    client.get(
                        "/api/v1/keys/KM-2025-ZZ99-0000/login/status"
                    ).status_code
                )
        finally:
            keys_mod.settings.public_rate_limit_per_minute = base_before
            keys_mod._STATUS_POLL_MULTIPLIER = mult_before
        check(
            "4.1 状态轮询被限速（前 2 次放行，之后 429）",
            codes[:2] == [404, 404] and codes[-1] == 429,
            f"codes={codes}",
        )

        # 5. SPA 与路径穿越
        r = client.get("/")
        check(
            "5.1 根路径返回 SPA HTML",
            r.status_code == 200 and "text/html" in r.headers.get("content-type", ""),
            f"{r.status_code}",
        )
        r = client.get("/assets/../../../../etc/passwd")
        body_text = r.text
        check(
            "5.2 路径穿越不返回系统文件",
            "root:x:" not in body_text,
            f"{r.status_code}",
        )

    # 6. 脱敏函数
    from app.api.v1.endpoints.keys import public_error_text

    raw = "连接被重置 socks5://user:pass@1.2.3.4:1080 里"
    cleaned = public_error_text(raw)
    check(
        "6.1 错误文案里的代理凭据被脱敏",
        cleaned is not None and "user:pass" not in cleaned and "<代理出口>" in cleaned,
        repr(cleaned),
    )
    check("6.2 超长文案被截断", len(public_error_text("x" * 500) or "") <= 200,
          str(len(public_error_text("x" * 500) or "")))

    # 7. 非 dev + 空 ADMIN_TOKEN → 管理接口 fail-closed（独立子进程，避免污染当前 settings 缓存）
    probe = TMP_DIR / "probe_failclosed.py"
    probe.write_text(
        "import os, sys\n"
        f"sys.path.insert(0, r'{ROOT}')\n"
        "from fastapi.testclient import TestClient\n"
        "from app.main import app\n"
        "with TestClient(app) as c:\n"
        "    r = c.get('/api/v1/admin/keys')\n"
        "    print('RESULT', r.status_code)\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env.update(
        {
            "APP_ENV": "production",
            "ADMIN_TOKEN": "",
            "DATABASE_URL": f"sqlite+aiosqlite:///{(TMP_DIR / 'prod.db').as_posix()}",
            "LOG_DIR": str(TMP_DIR / "logs2"),
        }
    )
    proc = subprocess.run(
        [sys.executable, str(probe)],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(ROOT),
        # 显式指定编码：子进程输出是 UTF-8，本机默认 GBK 会解码成 None，
        # 导致「RESULT 503」永远匹配不到（误报 FAIL）
        encoding="utf-8",
        errors="replace",
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    check(
        "7.1 非 dev 环境空 ADMIN_TOKEN → 管理接口 503（fail-closed）",
        "RESULT 503" in out,
        out.strip().splitlines()[-1] if out.strip() else "no output",
    )

    print("\n" + "=" * 60)
    print(f"总计 {len(PASS) + len(FAIL)} 项，PASS {len(PASS)}，FAIL {len(FAIL)}")
    if FAIL:
        print("失败项：" + ", ".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(TMP_DIR, ignore_errors=True)
    raise SystemExit(code)
