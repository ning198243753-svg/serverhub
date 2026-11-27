"""子进程探针：非 dev 环境 + 空 ADMIN_TOKEN 时，管理接口必须 fail-closed。

由 audit/smoke_api.py 以子进程方式调用（避免污染主进程的 settings 缓存）。
期望输出最后一行 `RESULT 503`。
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("APP_ENV", "production")
os.environ.setdefault("ADMIN_TOKEN", "")
os.environ.setdefault("SCHEDULER_ENABLED", "false")
os.environ.setdefault("PURCHASE_WORKER_ENABLED", "false")
os.environ.setdefault("LOGIN_CHECK_ENABLED", "false")
os.environ.setdefault("PROXY_ENABLED", "false")
os.environ.setdefault("SEED_DEMO_KEYS", "false")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


def main() -> None:
    with TestClient(app) as client:
        response = client.get("/api/v1/admin/keys")
        print("RESULT", response.status_code)
        print("DETAIL", str(response.json().get("detail"))[:80])


if __name__ == "__main__":
    main()
