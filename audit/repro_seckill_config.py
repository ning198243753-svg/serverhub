"""repro_seckill_config.py — G 期「抢购参数在线可调」回归（离线、临时目录、不联网）。

被测对象：
  app/services/runtime_config.py   白名单 + 校验 + 原子持久化 + 热应用
  app/api/v1/endpoints/admin.py    GET / PATCH /api/v1/admin/seckill/config,
                                   POST /api/v1/admin/seckill/reset

覆盖：
  1. 白名单外键拒绝（seckill_advance_ms_x / admin_token / database_url …）
  2. 越界整批拒绝且没有部分生效（settings 与文件都不变）
  3. 类型严格性（"5" / 3.5 / true → int；1 → bool；越界比例）
  4. 合法写入 → runtime.json 正确 + settings 立即生效 + GET values 一致
  5. 重启语义（清模块缓存后重新从文件加载仍生效）
  6. 外部直接改 runtime.json → 指纹失效、下一次读取自动应用
  7. 并发写不同键 → 文件始终是合法 JSON、不出现半截
  8. purchase_mode 旧行为不回归（browser/http、只有 purchase_mode 的老文件）
  9. POST reset 后全部回到 env/默认值
 10. 端点契约（路径 / 鉴权 / schema 字段 / 非法值 400）

用法：
  cd /e/project/serverhub-audit
  PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/repro_seckill_config.py
退出码 0 = 全绿；1 = 有 FAIL。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:  # Windows 控制台 GBK 兜底
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

TMP_DIR = Path(tempfile.mkdtemp(prefix="serverhub_seckill_cfg_"))
DB_FILE = TMP_DIR / "seckill_cfg.db"
RUNTIME_FILE = TMP_DIR / "runtime.json"
ADMIN_TOKEN = "seckill-admin-token-0123456789"

# 必须在 import app.* 之前注入环境（settings 在模块导入时求值）
os.environ.update(
    {
        "APP_ENV": "dev",
        "DEBUG": "false",
        "DATABASE_URL": f"sqlite+aiosqlite:///{DB_FILE.as_posix()}",
        "ADMIN_TOKEN": ADMIN_TOKEN,
        # 关键：把运行时配置文件指到临时目录，绝不碰仓库里的 data/runtime.json
        "RUNTIME_CONFIG_PATH": str(RUNTIME_FILE),
        "LOG_DIR": str(TMP_DIR / "logs"),
        "SEED_DEMO_KEYS": "false",
        "SCHEDULER_ENABLED": "false",
        "PURCHASE_WORKER_ENABLED": "false",
        "LOGIN_CHECK_ENABLED": "false",
        "PROXY_ENABLED": "false",
        "PURCHASE_HTTP_FIRST": "false",
    }
)

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> bool:
    (PASS if condition else FAIL).append(name)
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    return bool(condition)


def raw_file() -> bytes | None:
    return RUNTIME_FILE.read_bytes() if RUNTIME_FILE.exists() else None


def stored_json() -> dict:
    if not RUNTIME_FILE.exists():
        return {}
    return json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))


def bump_mtime() -> None:
    """Windows 上 mtime 分辨率可能不够，显式推一下，保证指纹真的变了。"""
    if RUNTIME_FILE.exists():
        st = RUNTIME_FILE.stat()
        os.utime(RUNTIME_FILE, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))


def main() -> int:  # noqa: C901 - 回归脚本，线性列出更有可读性
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.main import app
    from app.services import runtime_config as rc

    # 基线（env/默认值）必须在任何写入之前记录
    base = rc.defaults()
    admin_headers = {"X-Admin-Token": ADMIN_TOKEN}

    with TestClient(app) as client:
        print("\n--- 1. 白名单：只有列出来的键能改 ---")
        for bad in (
            "seckill_advance_ms_x",
            "admin_token",
            "database_url",
            "tencent_do_goods_url",
            "login_state_key",
            "purchase_mode_x",
        ):
            try:
                rc.update_values({bad: 1})
                ok, detail = False, "被接受了"
            except rc.ConfigValidationError as exc:
                ok, detail = bad in str(exc), str(exc)[:120]
            check(f"1.{bad} 白名单外键被拒绝", ok, detail)
        check(
            "1.7 拒绝时 settings 未被污染（admin_token / database_url）",
            settings.admin_token == ADMIN_TOKEN
            and "seckill_cfg.db" in settings.database_url
            and RUNTIME_FILE.exists() is False,
            f"admin_token_ok={settings.admin_token == ADMIN_TOKEN} file={RUNTIME_FILE.exists()}",
        )
        r = client.patch(
            "/api/v1/admin/seckill/config",
            json={"values": {"admin_token": "pwned"}},
            headers=admin_headers,
        )
        check(
            "1.8 HTTP PATCH admin_token → 400 且口令未变",
            r.status_code == 400 and settings.admin_token == ADMIN_TOKEN,
            f"{r.status_code} {str(r.json())[:120]}",
        )

        print("\n--- 2. 越界：整批拒绝，不允许半批生效 ---")
        before_settings = (
            settings.seckill_http_concurrency,
            settings.seckill_fanout_enabled,
            settings.seckill_advance_ms,
        )
        before_file = raw_file()
        try:
            rc.update_values(
                {
                    "seckill_http_concurrency": 4,  # 合法
                    "seckill_fanout_enabled": False,  # 合法
                    "seckill_advance_ms": 999_999,  # 越界（上限 10000）
                }
            )
            ok, detail = False, "被接受了"
        except rc.ConfigValidationError as exc:
            ok = "seckill_advance_ms" in exc.problems and len(exc.problems) == 1
            detail = str(exc)[:120]
        check("2.1 越界值被拒绝且错误指向具体键", ok, detail)
        check(
            "2.2 同批合法键没有生效（settings 三项不变）",
            (
                settings.seckill_http_concurrency,
                settings.seckill_fanout_enabled,
                settings.seckill_advance_ms,
            )
            == before_settings,
            f"{before_settings} vs "
            f"{(settings.seckill_http_concurrency, settings.seckill_fanout_enabled, settings.seckill_advance_ms)}",
        )
        check("2.3 文件完全没被写过", raw_file() == before_file, f"file={raw_file()}")
        r = client.patch(
            "/api/v1/admin/seckill/config",
            json={
                "values": {
                    "seckill_http_concurrency": 5,
                    "seckill_advance_ms": -1,
                }
            },
            headers=admin_headers,
        )
        check(
            "2.4 HTTP 越界 → 400 且整批不生效",
            r.status_code == 400 and settings.seckill_http_concurrency != 5,
            f"{r.status_code} concurrency={settings.seckill_http_concurrency}",
        )

        print("\n--- 3. 类型严格性 ---")
        type_cases = [
            ("seckill_http_concurrency", "5", "字符串给 int"),
            ("seckill_http_concurrency", 3.5, "小数给 int"),
            ("seckill_http_concurrency", True, "布尔给 int"),
            ("seckill_abort_on_success", 1, "整数给 bool"),
            ("seckill_fanout_enabled", "true", "字符串给 bool"),
            ("seckill_fanout_one_way_ratio", 0.9, "比例越上界"),
            ("seckill_fanout_one_way_ratio", 0.1, "比例越下界"),
            ("purchase_mode", "ftp", "枚举外的通道"),
        ]
        for idx, (key, value, why) in enumerate(type_cases, start=1):
            try:
                rc.update_values({key: value})
                ok, detail = False, "被接受了"
            except rc.ConfigValidationError as exc:
                ok, detail = key in exc.problems, str(exc)[:110]
            check(f"3.{idx} 拒绝 {why}（{key}={value!r}）", ok, detail)
        got = rc.update_values({"seckill_fanout_one_way_ratio": 0.5})
        check(
            "3.9 比例 0.5 合法且落盘为 float",
            got["seckill_fanout_one_way_ratio"] == 0.5
            and isinstance(stored_json()["seckill"]["seckill_fanout_one_way_ratio"], float),
            str(stored_json().get("seckill")),
        )

        print("\n--- 4. 合法写入：文件 / settings / GET 三处一致 ---")
        new_values = {
            "seckill_http_concurrency": 4,
            "seckill_abort_on_success": False,
            "seckill_fanout_one_way_ratio": 0.42,
            "seckill_fanout_late_step_ms": 30,
        }
        out = rc.update_values(new_values)
        check(
            "4.1 update_values 返回的 values 等于新值",
            all(out[k] == v for k, v in new_values.items()),
            str({k: out[k] for k in new_values}),
        )
        check(
            "4.2 runtime.json 写在独立 seckill 子对象里",
            all(stored_json().get("seckill", {}).get(k) == v for k, v in new_values.items()),
            json.dumps(stored_json(), ensure_ascii=False)[:200],
        )
        check(
            "4.3 settings 立即等于新值（无需重启）",
            settings.seckill_http_concurrency == 4
            and settings.seckill_abort_on_success is False
            and abs(settings.seckill_fanout_one_way_ratio - 0.42) < 1e-9
            and settings.seckill_fanout_late_step_ms == 30,
            f"{settings.seckill_http_concurrency}/{settings.seckill_abort_on_success}/"
            f"{settings.seckill_fanout_one_way_ratio}/{settings.seckill_fanout_late_step_ms}",
        )
        body = client.get("/api/v1/admin/seckill/config", headers=admin_headers).json()
        check(
            "4.4 GET /api/v1/admin/seckill/config 的 values 等于新值",
            all(body["values"][k] == v for k, v in new_values.items()),
            str({k: body["values"].get(k) for k in new_values}),
        )
        check(
            "4.5 source 标注 runtime，其它键标注 env",
            body["source"]["seckill_http_concurrency"] == "runtime"
            and body["source"]["seckill_advance_ms"] == "env",
            f"runtime={body['source']['seckill_http_concurrency']} "
            f"env={body['source']['seckill_advance_ms']}",
        )
        check(
            "4.6 defaults 是 env/默认值（未被覆盖污染）",
            body["defaults"]["seckill_http_concurrency"] == base["seckill_http_concurrency"]
            and body["defaults"]["seckill_http_concurrency"] != 4,
            f"{body['defaults']['seckill_http_concurrency']} vs base {base['seckill_http_concurrency']}",
        )
        check(
            "4.7 path 指向实际生效的 runtime.json",
            Path(body["path"]).resolve() == RUNTIME_FILE.resolve(),
            body["path"],
        )

        print("\n--- 5. 重启语义：清缓存后重新加载仍生效 ---")
        settings.seckill_http_concurrency = base["seckill_http_concurrency"]
        settings.seckill_abort_on_success = base["seckill_abort_on_success"]
        rc.reload()  # 等价于「新进程第一次读」
        check(
            "5.1 清模块缓存 + reload 后 settings 重新被覆盖值填回",
            settings.seckill_http_concurrency == 4
            and settings.seckill_abort_on_success is False,
            f"{settings.seckill_http_concurrency}/{settings.seckill_abort_on_success}",
        )
        check(
            "5.2 reload 后 values 仍等于文件里的值",
            rc.values()["seckill_http_concurrency"] == 4,
            str(rc.values()["seckill_http_concurrency"]),
        )
        # 真正的多 worker：另一个进程写文件，本进程下一次读取自动应用
        child_env = dict(os.environ)
        child_env["RUNTIME_CONFIG_PATH"] = str(RUNTIME_FILE)
        child_env["PYTHONIOENCODING"] = "utf-8"
        child_code = (
            "from app.services import runtime_config as rc;"
            "rc.update_values({'seckill_round_interval_ms': 25});"
            "print('CHILD_OK', rc.values()['seckill_round_interval_ms'])"
        )
        proc = subprocess.run(
            [sys.executable, "-c", child_code],
            cwd=str(ROOT),
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        child_out = (proc.stdout or "") + (proc.stderr or "")
        check(
            "5.3 另一个进程（模拟 worker-2）写入成功",
            "CHILD_OK 25" in child_out,
            child_out.strip().splitlines()[-1][:160] if child_out.strip() else "no output",
        )
        check(
            "5.4 本进程下一次读取即应用（文件指纹失效，无需重启）",
            rc.values()["seckill_round_interval_ms"] == 25
            and settings.seckill_round_interval_ms == 25,
            f"values={rc.values()['seckill_round_interval_ms']} "
            f"settings={settings.seckill_round_interval_ms}",
        )

        print("\n--- 6. 外部直接改文件 → 指纹失效、自动应用 ---")
        data = stored_json()
        data.setdefault("seckill", {})["seckill_http_concurrency"] = 7
        RUNTIME_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        bump_mtime()
        check(
            "6.1 外部改 runtime.json 后下一次读取自动应用",
            rc.values()["seckill_http_concurrency"] == 7
            and settings.seckill_http_concurrency == 7,
            f"values={rc.values()['seckill_http_concurrency']} settings={settings.seckill_http_concurrency}",
        )
        data["seckill"]["seckill_http_concurrency"] = "坏值"
        RUNTIME_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        bump_mtime()
        check(
            "6.2 文件被塞进非法值时回退到默认值（不崩、不崩到业务）",
            rc.values()["seckill_http_concurrency"] == base["seckill_http_concurrency"]
            and settings.seckill_http_concurrency == base["seckill_http_concurrency"],
            f"{rc.values()['seckill_http_concurrency']}",
        )

        print("\n--- 7. 并发写：文件始终是合法 JSON ---")
        keys = [
            ("seckill_http_concurrency", 6),
            ("seckill_http_burst_concurrency", 12),
            ("seckill_fanout_per_slot", 4),
            ("seckill_fanout_wave_gap_ms", 140),
            ("seckill_throttle_backoff_ms", 320),
            ("seckill_http_max_backoff_ms", 2100),
            ("seckill_fanout_rtt_samples", 4),
            ("seckill_http_interval_ms", 130),
        ]
        bad_reads: list[str] = []
        stop = threading.Event()

        def reader() -> None:
            while not stop.is_set():
                if not RUNTIME_FILE.exists():
                    continue
                try:
                    text = RUNTIME_FILE.read_text(encoding="utf-8")
                except OSError:
                    # Windows 上并发 replace 会短暂占用目标文件，重试即可；
                    # 这里关心的是「读到的内容是否完整」，不是能否打开
                    continue
                try:
                    json.loads(text)
                except Exception as exc:  # noqa: BLE001
                    bad_reads.append(repr(exc))

        reader_thread = threading.Thread(target=reader, daemon=True)
        reader_thread.start()
        try:
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda kv: rc.update_values({kv[0]: kv[1]}), keys))
        finally:
            stop.set()
            reader_thread.join(timeout=5)
        final = stored_json()
        check("7.1 并发写期间读者从未读到半截 JSON", not bad_reads, f"{bad_reads[:3]}")
        check(
            "7.2 并发写的 8 个键全部生效（无丢失更新）",
            all(final.get("seckill", {}).get(k) == v for k, v in keys),
            json.dumps(final.get("seckill", {}), ensure_ascii=False)[:220],
        )

        print("\n--- 8. purchase_mode 旧行为不回归 ---")
        check(
            "8.1 set_purchase_mode('http') 后 purchase_mode/purchase_http_first 一致",
            rc.set_purchase_mode("http") == "http"
            and rc.purchase_mode() == "http"
            and rc.purchase_http_first() is True,
            f"{rc.purchase_mode()}/{rc.purchase_http_first()}",
        )
        check(
            "8.2 顶层 purchase_mode 仍在 runtime.json 老位置",
            stored_json().get("purchase_mode") == "http",
            json.dumps(stored_json(), ensure_ascii=False)[:160],
        )
        try:
            rc.set_purchase_mode("browser2")
            ok, detail = False, "被接受了"
        except ValueError as exc:
            ok, detail = True, str(exc)[:100]
        check("8.3 未知通道仍被拒绝", ok, detail)
        RUNTIME_FILE.write_text('{"purchase_mode": "browser"}', encoding="utf-8")
        bump_mtime()
        rc.reload()
        check(
            "8.4 只有 purchase_mode 的老文件仍能正常读，且覆盖清空回默认",
            rc.purchase_mode() == "browser"
            and rc.values()["seckill_http_concurrency"] == base["seckill_http_concurrency"],
            f"mode={rc.purchase_mode()} conc={rc.values()['seckill_http_concurrency']}",
        )

        print("\n--- 9. reset：全部回到 env/默认值 ---")
        try:
            RUNTIME_FILE.unlink()
        except FileNotFoundError:
            pass
        rc.reload()
        rc.update_values(
            {
                "seckill_http_concurrency": 9,
                "seckill_fanout_enabled": False,
                "seckill_http_adaptive_advance": False,
                "purchase_mode": "http",
            }
        )
        check(
            "9.1 写入后确实偏离默认值",
            rc.values()["seckill_http_concurrency"] == 9
            and rc.purchase_mode() == "http",
            f"{rc.values()['seckill_http_concurrency']}/{rc.purchase_mode()}",
        )
        reset_values = rc.reset()
        check(
            "9.2 reset 后 values 逐键等于 defaults",
            reset_values == base,
            f"diff={ {k: (reset_values[k], base[k]) for k in base if reset_values[k] != base[k]} }",
        )
        check(
            "9.3 reset 后 settings 逐键等于 defaults",
            all(getattr(settings, k) == v for k, v in base.items() if k != "purchase_mode"),
            "; ".join(
                f"{k}={getattr(settings, k)}!={v}"
                for k, v in base.items()
                if k != "purchase_mode" and getattr(settings, k) != v
            ),
        )
        check(
            "9.4 reset 后 runtime.json 不再有 seckill/purchase_mode 覆盖",
            "seckill" not in stored_json() and "purchase_mode" not in stored_json(),
            json.dumps(stored_json(), ensure_ascii=False)[:160],
        )
        r = client.post("/api/v1/admin/seckill/reset", headers=admin_headers)
        check(
            "9.5 HTTP POST reset 200 且返回 values == defaults",
            r.status_code == 200 and r.json()["values"] == base,
            f"{r.status_code}",
        )

        print("\n--- 10. 端点契约 ---")
        r = client.get("/api/v1/admin/seckill/config")
        check("10.1 无 token 401", r.status_code == 401, str(r.status_code))
        r = client.get("/api/v1/admin/seckill/config", headers=admin_headers)
        cfg = r.json()
        spec_keys = {"seckill_advance_ms", "seckill_http_concurrency", "seckill_fanout_enabled",
                     "seckill_fanout_one_way_ratio", "purchase_mode", "purchase_batch_size",
                     "seckill_http_adaptive_advance", "seckill_qualification_gate"}
        check(
            "10.2 需求列出的键都在 values 里",
            spec_keys <= set(cfg["values"]),
            f"缺失={sorted(spec_keys - set(cfg['values']))}",
        )
        check(
            "10.3 响应四件套齐全（values/defaults/schema/source/path）",
            {"values", "defaults", "schema", "source", "path"} <= set(cfg),
            str(sorted(cfg)),
        )
        item_ok = all(
            {"key", "kind", "group", "doc", "min", "max", "unit"} <= set(row)
            for row in cfg["schema"]
        ) and len(cfg["schema"]) == len(cfg["values"])
        check("10.4 schema 每项含 key/kind/group/doc/min/max/unit 且覆盖全部键", item_ok,
              f"schema={len(cfg['schema'])} values={len(cfg['values'])}")
        ratio = next(x for x in cfg["schema"] if x["key"] == "seckill_fanout_one_way_ratio")
        flag = next(x for x in cfg["schema"] if x["key"] == "seckill_fanout_enabled")
        check(
            "10.5 比例类限 0.2~0.8，布尔类无 min/max",
            ratio["min"] == 0.2 and ratio["max"] == 0.8
            and flag["kind"] == "bool" and flag["min"] is None and flag["max"] is None,
            f"ratio={ratio['min']}~{ratio['max']} flag={flag['kind']}",
        )
        groups = {row["group"] for row in cfg["schema"]}
        check(
            "10.6 分组覆盖 通道与批量/并发/时序/齐射/退避/行为",
            {"通道与批量", "并发", "时序", "齐射", "退避", "行为"} <= groups,
            str(sorted(groups)),
        )
        r = client.patch(
            "/api/v1/admin/seckill/config",
            json={"values": {"seckill_http_concurrency": 3}},
            headers=admin_headers,
        )
        check(
            "10.7 PATCH 合法值 200 且返回新值",
            r.status_code == 200 and r.json()["values"]["seckill_http_concurrency"] == 3,
            f"{r.status_code}",
        )
        client.post("/api/v1/admin/seckill/reset", headers=admin_headers)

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
