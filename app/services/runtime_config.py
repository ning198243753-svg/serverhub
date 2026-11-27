"""运行时配置：管理后台在线调整、立即生效、多 worker / 重启仍生效。

优先级：`data/runtime.json` > 环境变量默认值（`settings` 里的 env/默认值）。

三层结构：

1. **白名单** `TUNABLES`：只有列出来的键允许在线改。管理口令、数据库地址、
   外部 URL、密钥这类键**不在**白名单里，因此不可能被这个端点改到。
2. **存储** `runtime.json`：`{"purchase_mode": "http", "seckill": {...}}`。
   `purchase_mode` 保持顶层老位置——旧文件、旧前端、仓库里其它进程照旧读得到；
   新增的参数收在 `"seckill"` 子对象里，与老键互不影响。
3. **生效**：`setattr(settings, key, value)`。`tencent.py` / `purchase_manager.py` /
   `purchase_queue.py` 都是**调用时**读 `settings.*`，所以写完下一次调用立刻用新值，
   不需要改 .env、不需要重启。

多 worker：缓存带文件指纹 `(st_mtime_ns, st_size)`，任何进程改文件后下一次读取
自动失效并重新 `setattr`，避免「A worker 改了、B worker 还按旧值跑」。
写用 `临时文件 + fsync + os.replace` 原子替换，读者永远看不到半截 JSON。

类型规则（与 `audit/repro_seckill_config.py`、`audit/findings-G-tunables.md` 一致）：

- `int`：只收 JSON 整数；`true/false`、`3.5`、`"5"` 一律拒绝（**不做静默取整/转型**，
  避免运营以为填了 3.5 就是 3）；
- `float`：收整数或小数（布尔不算），统一存 float；
- `bool`：只收 JSON `true/false`（`1/0` 不算，防止把「数量」误填进开关）；
- `str`：只收字符串，且必须在 `choices` 内（目前只有 `purchase_mode`）；
- 范围：闭区间 `[min, max]`，越界**整批拒绝**，不做半批生效。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Mapping

from app.core.config import settings

logger = logging.getLogger(__name__)

BACKEND_ROOT = Path(__file__).resolve().parents[2]

PurchaseMode = Literal["browser", "http"]

VALID_MODES: tuple[str, ...] = ("browser", "http")

#: runtime.json 里新参数所在的子对象；`purchase_mode` 仍在顶层（老位置）
SECTION = "seckill"
LEGACY_MODE_KEY = "purchase_mode"

#: 分组名（管理后台按此分区展示）
GROUP_CHANNEL = "通道与批量"
GROUP_CONCURRENCY = "并发"
GROUP_TIMING = "时序"
GROUP_FANOUT = "齐射"
GROUP_BACKOFF = "退避"
GROUP_BEHAVIOR = "行为"

Kind = Literal["int", "float", "bool", "str"]


@dataclass(frozen=True, slots=True)
class Tunable:
    """一个可在线调整的参数。"""

    key: str
    kind: Kind
    group: str
    doc: str
    unit: str = ""
    min: float | int | None = None
    max: float | int | None = None
    choices: tuple[str, ...] = ()
    #: True 表示沿用 runtime.json 顶层的老位置（目前只有 purchase_mode）
    legacy: bool = False

    def describe(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "group": self.group,
            "doc": self.doc,
            "unit": self.unit,
            "min": self.min,
            "max": self.max,
            "choices": list(self.choices) if self.choices else None,
        }


def _int(key: str, group: str, doc: str, lo: int, hi: int, unit: str = "") -> Tunable:
    return Tunable(key=key, kind="int", group=group, doc=doc, unit=unit, min=lo, max=hi)


def _float(
    key: str, group: str, doc: str, lo: float, hi: float, unit: str = ""
) -> Tunable:
    return Tunable(key=key, kind="float", group=group, doc=doc, unit=unit, min=lo, max=hi)


def _bool(key: str, group: str, doc: str) -> Tunable:
    return Tunable(key=key, kind="bool", group=group, doc=doc)


# ---------------------------------------------------------------------------
# 白名单：键名 == app/core/config.py 里的 Settings 字段名
# ---------------------------------------------------------------------------
_WHITELIST: tuple[Tunable, ...] = (
    # ---- 通道与批量 ----
    Tunable(
        key=LEGACY_MODE_KEY,
        kind="str",
        group=GROUP_CHANNEL,
        doc="抢购通道：browser=浏览器通道，http=纯接口通道",
        choices=VALID_MODES,
        legacy=True,
    ),
    _int("purchase_batch_size", GROUP_CHANNEL, "每个场次最多执行多少张卡密（同批次）", 1, 50, "张"),
    _int("purchase_batches_per_session", GROUP_CHANNEL, "同一场次内分几波执行", 1, 12, "波"),
    _int(
        "purchase_batch_wave_gap_seconds",
        GROUP_CHANNEL,
        "同一场次内相邻两波的间隔（须小于抢购窗口）",
        0,
        3600,
        "秒",
    ),
    # ---- 并发 ----
    _int("purchase_max_concurrency", GROUP_CONCURRENCY, "同时抢购的账号数上限", 1, 200, "个"),
    _int(
        "purchase_browser_max_concurrency",
        GROUP_CONCURRENCY,
        "浏览器通道每场最多并发账号数（吃内存，别开太大）",
        1,
        50,
        "个",
    ),
    _int("seckill_concurrency", GROUP_CONCURRENCY, "浏览器通道开抢瞬间的并发请求数", 1, 64, "并发"),
    _int("seckill_http_concurrency", GROUP_CONCURRENCY, "HTTP 通道每账号稳态并发", 1, 64, "并发"),
    _int(
        "seckill_http_burst_concurrency",
        GROUP_CONCURRENCY,
        "HTTP 通道开抢瞬间的爆发并发（只作用于第一波）",
        1,
        128,
        "并发",
    ),
    _int(
        "seckill_http_start_concurrency",
        GROUP_CONCURRENCY,
        "HTTP 通道开打时的起始并发（窗口内从低往上 AIMD）",
        1,
        64,
        "并发",
    ),
    _int(
        "seckill_http_max_inflight_per_slot",
        GROUP_CONCURRENCY,
        "每个出口 IP 同时在途的请求上限",
        1,
        128,
        "请求",
    ),
    _int(
        "seckill_http_max_inflight_direct",
        GROUP_CONCURRENCY,
        "无代理出口（共用本机 IP）时同时在途的请求上限，0=不限",
        0,
        64,
        "请求",
    ),
    _bool(
        "seckill_http_browser_headers",
        GROUP_BEHAVIOR,
        "HTTP 通道补齐 Chrome 风格请求头（sec-ch-ua / accept-language / priority）",
    ),
    # ---- 时序 ----
    _int("seckill_advance_ms", GROUP_TIMING, "浏览器通道的提前量", 0, 10000, "毫秒"),
    _int("seckill_http_advance_ms", GROUP_TIMING, "HTTP 通道的固定提前量", 0, 10000, "毫秒"),
    _int(
        "seckill_http_advance_margin_ms",
        GROUP_TIMING,
        "自适应提前量的余量（advance ≈ 单程 + 余量）",
        0,
        5000,
        "毫秒",
    ),
    _int(
        "seckill_landing_margin_ms",
        GROUP_TIMING,
        "首个请求期望落到服务端的时刻（开售正秒后多少毫秒）",
        0,
        5000,
        "毫秒",
    ),
    _int("seckill_duration", GROUP_TIMING, "单场抢购窗口时长", 1, 600, "秒"),
    _int("seckill_round_interval_ms", GROUP_TIMING, "浏览器通道每轮之间的间隔", 1, 10000, "毫秒"),
    _int("seckill_http_interval_ms", GROUP_TIMING, "HTTP 通道每轮之间的间隔", 0, 10000, "毫秒"),
    _bool(
        "seckill_http_adaptive_advance",
        GROUP_TIMING,
        "按实测往返延迟自动推算 HTTP 提前量（比写死值更准）",
    ),
    # ---- 齐射 ----
    _bool("seckill_fanout_enabled", GROUP_FANOUT, "是否启用多出口齐射（把请求分散到全部代理出口）"),
    _int("seckill_fanout_per_slot", GROUP_FANOUT, "齐射阶段每个出口打几发", 1, 50, "发"),
    _int(
        "seckill_fanout_max_per_slot",
        GROUP_FANOUT,
        "单个出口整场最多发射多少发（防打穿一个 IP）",
        1,
        200,
        "发",
    ),
    _int("seckill_fanout_wave_gap_ms", GROUP_FANOUT, "齐射波次间隔", 0, 10000, "毫秒"),
    _int("seckill_fanout_slow_gap_ms", GROUP_FANOUT, "齐射阶段之后的轮转间隔", 0, 10000, "毫秒"),
    _bool(
        "seckill_fanout_per_slot_advance",
        GROUP_FANOUT,
        "每个出口按自己的实测延迟单独算提前量",
    ),
    _float(
        "seckill_fanout_one_way_ratio",
        GROUP_FANOUT,
        "往返延迟里单程占比（公网对称取 0.5，跨境/窄上行按实测下调）",
        0.2,
        0.8,
    ),
    _int("seckill_fanout_advance_min_ms", GROUP_FANOUT, "单出口提前量下限", 0, 5000, "毫秒"),
    _int("seckill_fanout_advance_max_ms", GROUP_FANOUT, "单出口提前量上限", 0, 10000, "毫秒"),
    _int("seckill_fanout_rtt_samples", GROUP_FANOUT, "每个出口测几次往返取中位数", 1, 20, "次"),
    _int(
        "seckill_fanout_late_step_ms",
        GROUP_FANOUT,
        "命中「尚未开始」后该出口下一发往后推的步长",
        0,
        2000,
        "毫秒",
    ),
    _int("seckill_fanout_late_max_ms", GROUP_FANOUT, "迟到修正的累计上限", 0, 10000, "毫秒"),
    _int(
        "seckill_fanout_fail_streak_limit",
        GROUP_FANOUT,
        "单出口连续传输失败几次就踢掉",
        1,
        50,
        "次",
    ),
    # ---- 退避 ----
    _int("seckill_throttle_backoff_ms", GROUP_BACKOFF, "浏览器通道命中限频后的退避时长", 0, 30000, "毫秒"),
    _int(
        "seckill_throttle_max_backoff_ms",
        GROUP_BACKOFF,
        "浏览器通道退避上限",
        0,
        60000,
        "毫秒",
    ),
    _int("seckill_http_max_backoff_ms", GROUP_BACKOFF, "HTTP 通道命中限频后的最大退避", 0, 60000, "毫秒"),
    _int("seckill_http_ramp_step", GROUP_BACKOFF, "HTTP 通道每次成功后的加压步长（AIMD）", 1, 16, "并发"),
    _int(
        "seckill_fanout_congestion_backoff_ms",
        GROUP_BACKOFF,
        "「系统繁忙」柔性加压的单次退避",
        0,
        10000,
        "毫秒",
    ),
    _int(
        "seckill_fanout_congestion_max_backoff_ms",
        GROUP_BACKOFF,
        "「系统繁忙」柔性退避上限",
        0,
        30000,
        "毫秒",
    ),
    # ---- 行为 ----
    _bool(
        "seckill_abort_on_success",
        GROUP_BEHAVIOR,
        "首个成功返回后立即中止本轮其余请求（降低重复下单概率）",
    ),
    _bool(
        "seckill_qualification_gate",
        GROUP_BEHAVIOR,
        "开售前探测到无资格时直接放弃本场（省额度，默认关）",
    ),
    _bool(
        "seckill_fanout_late_recover",
        GROUP_BEHAVIOR,
        "拿到正常响应后是否把迟到修正收回来（默认关，防震荡）",
    ),
)


def _build_whitelist() -> dict[str, Tunable]:
    """建表并校验键名确实存在于 Settings（写错字段名时立刻暴露，而不是运行时崩）。"""
    table: dict[str, Tunable] = {}
    missing: list[str] = []
    for item in _WHITELIST:
        if item.legacy:
            table[item.key] = item
            continue
        if not hasattr(settings, item.key):
            missing.append(item.key)
            continue
        table[item.key] = item
    if missing:
        logger.error(
            "运行时参数白名单里有 Settings 不存在的字段，已跳过: %s", ", ".join(missing)
        )
    return table


#: 允许在线调整的参数表（key -> Tunable）
TUNABLES: dict[str, Tunable] = _build_whitelist()


class ConfigValidationError(ValueError):
    """整批校验失败：`.problems` 是 键 -> 原因。"""

    def __init__(self, problems: Mapping[str, str]) -> None:
        self.problems: dict[str, str] = dict(problems)
        detail = "；".join(f"{key}: {why}" for key, why in self.problems.items())
        super().__init__(f"参数校验失败（{len(self.problems)} 项）：{detail}")


def _env_default_purchase_mode() -> str:
    """环境变量 PURCHASE_HTTP_FIRST 作为缺省值。"""
    return "http" if settings.purchase_http_first else "browser"


def _capture_baseline() -> dict[str, Any]:
    """进程启动时的 env/默认值，作为「恢复默认」的目标值。

    必须在任何覆盖值 `setattr` 之前抓取 —— 本模块导入时即完成，之后
    `_apply_overrides()` 只会把 settings 改成「覆盖值 or 基线」。
    """
    baseline: dict[str, Any] = {}
    for key, tunable in TUNABLES.items():
        if tunable.legacy:
            baseline[key] = _env_default_purchase_mode()
        else:
            baseline[key] = getattr(settings, key)
    return baseline


#: env/默认值快照（reset 与 `defaults` 字段的唯一来源）
_BASELINE: dict[str, Any] = _capture_baseline()

_lock = threading.Lock()
#: 已校验的覆盖值缓存（只含白名单内键）
_cache: dict[str, Any] | None = None
_cache_stamp: tuple[int, int] | None = None


def config_path() -> Path:
    path = Path(settings.runtime_config_path)
    if not path.is_absolute():
        path = BACKEND_ROOT / path
    return path


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _coerce(tunable: Tunable, raw: Any) -> Any:
    """单个值的类型/范围校验；失败抛 ValueError（消息直接给运营看）。"""
    key = tunable.key
    if tunable.kind == "bool":
        if isinstance(raw, bool):
            return raw
        raise ValueError("需要布尔值 true/false（不接受 1/0、字符串）")
    if tunable.kind == "int":
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError("需要整数（不接受 true/false、小数、字符串）")
        value: Any = raw
    elif tunable.kind == "float":
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError("需要数字（整数或小数，不接受布尔、字符串）")
        value = float(raw)
    elif tunable.kind == "str":
        if not isinstance(raw, str):
            raise ValueError("需要字符串")
        value = raw.strip().lower()
        if tunable.choices and value not in tunable.choices:
            raise ValueError(f"只能是 {' / '.join(tunable.choices)}")
        return value
    else:  # pragma: no cover - 白名单里的 kind 都是上面四种
        raise ValueError(f"{key} 类型 {tunable.kind!r} 不可在线调整")

    if tunable.min is not None and value < tunable.min:
        raise ValueError(f"不能小于 {tunable.min}{tunable.unit}")
    if tunable.max is not None and value > tunable.max:
        raise ValueError(f"不能大于 {tunable.max}{tunable.unit}")
    return value


def _validate_batch(values: Mapping[str, Any]) -> dict[str, Any]:
    """整批校验；任何一键非法就整体失败，绝不半批生效。"""
    if not isinstance(values, Mapping) or not values:
        raise ConfigValidationError({"values": "需要非空对象 {键: 值}"})

    problems: dict[str, str] = {}
    normalized: dict[str, Any] = {}
    for key, raw in values.items():
        tunable = TUNABLES.get(key)
        if tunable is None:
            problems[str(key)] = "不在可在线调整的白名单里"
            continue
        try:
            normalized[key] = _coerce(tunable, raw)
        except ValueError as exc:
            problems[key] = str(exc)
    if problems:
        raise ConfigValidationError(problems)
    return normalized


def _parse_dict(stored: Mapping[str, Any]) -> dict[str, Any]:
    """从 runtime.json 的内容里取出**合法**的覆盖值（非法值忽略并告警）。"""
    overrides: dict[str, Any] = {}

    mode = str(stored.get(LEGACY_MODE_KEY) or "").strip().lower()
    if mode in VALID_MODES:
        overrides[LEGACY_MODE_KEY] = mode

    section = stored.get(SECTION)
    if isinstance(section, dict):
        for key, raw in section.items():
            tunable = TUNABLES.get(key)
            if tunable is None or tunable.legacy:
                continue
            try:
                overrides[key] = _coerce(tunable, raw)
            except ValueError as exc:
                logger.warning("忽略 runtime.json 里的非法覆盖值 %s=%r: %s", key, raw, exc)
    return overrides


def _read_raw() -> dict[str, Any]:
    """读文件的原始内容（保留未知键，写回时不丢别人放的东西）。

    Windows 上 `os.replace` 与并发读者会短暂争用：读取失败先重试几次，
    避免「读不到 → 当成无覆盖 → 把 settings 重置成默认值」的抖动。
    """
    path = config_path()
    if not path.is_file():
        return {}
    try:
        text = _read_text(path)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        logger.warning("运行时配置读取失败，本轮按无覆盖处理: %s (%s)", path, exc)
        return {}
    try:
        stored = json.loads(text)
    except Exception:  # noqa: BLE001 - 文件损坏按空覆盖处理
        logger.warning("运行时配置解析失败，按无覆盖处理: %s", path)
        return {}
    return dict(stored) if isinstance(stored, dict) else {}


def _read_text(path: Path, attempts: int = 20) -> str:
    """带重试的读：并发 replace 时 Windows 会短暂占用目标文件。"""
    last: OSError | None = None
    for attempt in range(attempts):
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise
        except OSError as exc:  # PermissionError / Sharing violation
            last = exc
            if attempt == attempts - 1:
                break
            time.sleep(0.005)
    assert last is not None  # pragma: no cover - 循环内必然赋值
    raise last


def _apply_overrides(overrides: Mapping[str, Any]) -> None:
    """把覆盖值写进 settings（缺省回落到基线），幂等。"""
    for key, tunable in TUNABLES.items():
        if tunable.legacy:
            continue
        target = overrides.get(key, _BASELINE[key])
        if getattr(settings, key, None) != target:
            setattr(settings, key, target)


def _write_file(path: Path, stored: Mapping[str, Any]) -> None:
    """临时文件 + fsync + os.replace：读者永远看不到半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(stored, ensure_ascii=False, indent=2, sort_keys=True)
    # 临时文件名带 pid+线程号：多 worker 同时写不会互相覆盖出半截 JSON
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        # 并发读者/其它 worker 正在读目标文件时，Windows 的 replace 会短暂
        # 报 PermissionError（共享冲突）；重试即可，不改变原子语义。
        last: OSError | None = None
        for attempt in range(50):
            try:
                tmp.replace(path)
                break
            except PermissionError as exc:
                last = exc
                if attempt == 49:
                    raise
                time.sleep(0.01)
        else:  # pragma: no cover - 循环内已 raise
            raise last  # type: ignore[misc]
    finally:
        if tmp.exists():  # pragma: no cover - 清理失败不影响主流程
            try:
                tmp.unlink()
            except OSError:
                pass


def _commit(stored: dict[str, Any]) -> dict[str, Any]:
    """落盘 + 应用 + 更新缓存；空内容时删文件（"没有任何覆盖" 的最干净表示）。"""
    global _cache, _cache_stamp

    path = config_path()
    overrides = _parse_dict(stored)
    if stored:
        _write_file(path, stored)
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    _apply_overrides(overrides)
    _cache = overrides
    _cache_stamp = _stamp(path)
    return overrides


def _load() -> dict[str, Any]:
    """当前生效的覆盖值（带文件指纹缓存）。文件被改过就重新 setattr。"""
    global _cache, _cache_stamp

    path = config_path()
    stamp = _stamp(path)
    cached = _cache
    if cached is not None and stamp == _cache_stamp:
        return cached

    overrides = _parse_dict(_read_raw())
    _apply_overrides(overrides)
    _cache = overrides
    _cache_stamp = _stamp(path)
    return _cache


# ---------------------------------------------------------------------------
# 对外只读 API
# ---------------------------------------------------------------------------
def defaults() -> dict[str, Any]:
    """env/默认值（进程启动时快照，不受运行时覆盖影响）。"""
    return dict(_BASELINE)


def overrides() -> dict[str, Any]:
    """当前实际生效的覆盖值（只含被覆盖过的键）。"""
    return dict(_load())


def _effective(data: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, tunable in TUNABLES.items():
        if tunable.legacy:
            out[key] = data.get(key) or _BASELINE[key]
        else:
            out[key] = data.get(key, _BASELINE[key])
    return out


def values() -> dict[str, Any]:
    """当前生效值：有覆盖用覆盖，否则用 env/默认值。"""
    return _effective(_load())


def schema() -> list[dict[str, Any]]:
    return [tunable.describe() for tunable in TUNABLES.values()]


def describe() -> dict[str, Any]:
    """管理后台 GET 的完整响应体。"""
    data = _load()
    return {
        "values": _effective(data),
        "defaults": dict(_BASELINE),
        "schema": schema(),
        "source": {key: ("runtime" if key in data else "env") for key in TUNABLES},
        "path": str(config_path()),
    }


def purchase_mode() -> str:
    """当前抢购通道：browser / http。"""
    return str(_load().get(LEGACY_MODE_KEY) or _BASELINE[LEGACY_MODE_KEY])


def purchase_http_first() -> bool:
    return purchase_mode() == "http"


def snapshot() -> dict[str, Any]:
    """老接口兼容视图（字段只加不改）。"""
    data = _load()
    return {
        "purchase_mode": purchase_mode(),
        "env_default": _env_default_purchase_mode(),
        "source": "runtime" if data else "env",
        "config_path": str(config_path()),
        # ---- 增量字段 ----
        "overrides": dict(data),
        "tunable_count": len(TUNABLES),
    }


def reload() -> dict[str, Any]:
    """丢弃缓存，重新从文件加载并应用（等价于「新进程第一次读」）。"""
    global _cache, _cache_stamp
    with _lock:
        _cache = None
        _cache_stamp = None
        _load()
    return _effective(_load())


# ---------------------------------------------------------------------------
# 对外写 API
# ---------------------------------------------------------------------------
def update_values(values: Mapping[str, Any]) -> dict[str, Any]:
    """写入一组覆盖值：整批校验 → 原子落盘 → 立刻 setattr 生效。

    返回写入后的完整生效值；非法值抛 `ConfigValidationError`（什么都没改）。
    """
    normalized = _validate_batch(values)

    with _lock:
        stored = _read_raw()
        section = stored.get(SECTION)
        seckill = dict(section) if isinstance(section, dict) else {}
        mode = normalized.pop(LEGACY_MODE_KEY, None)
        seckill.update(normalized)
        if seckill:
            stored[SECTION] = seckill
        else:
            stored.pop(SECTION, None)
        if mode is not None:
            stored[LEGACY_MODE_KEY] = mode
        _commit(stored)

    logger.info(
        "运行时参数已更新并立即生效: %s",
        ", ".join(
            f"{key}={value!r}"
            for key, value in {**normalized, **({LEGACY_MODE_KEY: mode} if mode else {})}.items()
        ),
    )
    # 注意：不要写 `return values()` —— 形参名 values 会遮住模块级函数
    return _effective(_load())


def set_purchase_mode(mode: str) -> str:
    """老接口：只切抢购通道。"""
    normalized = str(mode).strip().lower()
    if normalized not in VALID_MODES:
        raise ValueError(f"未知抢购通道 {mode!r}，可选值: {', '.join(VALID_MODES)}")
    with _lock:
        stored = _read_raw()
        stored[LEGACY_MODE_KEY] = normalized
        _commit(stored)
    logger.info("抢购通道已切换为 %s", normalized)
    return normalized


def reset(*, include_purchase_mode: bool = True) -> dict[str, Any]:
    """恢复默认：清空运行时的 seckill 覆盖（可选连 purchase_mode 一起清）。

    清空后 settings 逐键回到 env/默认值，`values()` 与 `defaults()` 相等。
    """
    with _lock:
        stored = _read_raw()
        removed = list(stored.get(SECTION) or {}) if isinstance(stored.get(SECTION), dict) else []
        stored.pop(SECTION, None)
        if include_purchase_mode:
            stored.pop(LEGACY_MODE_KEY, None)
        _commit(stored)

    logger.info("运行时参数已恢复默认（清空 %d 项 seckill 覆盖）", len(removed))
    return values()
