"""运行时开关：可在管理后台热切换、重启后仍生效。

优先级：`data/runtime.json` > 环境变量默认值。
放在 data/ 卷里，容器重建不会丢。
"""

import json
import logging
import threading
from pathlib import Path
from typing import Any, Literal

from app.core.config import settings

logger = logging.getLogger(__name__)

BACKEND_ROOT = Path(__file__).resolve().parents[2]

PurchaseMode = Literal["browser", "http"]

VALID_MODES: tuple[str, ...] = ("browser", "http")

_DEFAULTS: dict[str, Any] = {
    "purchase_mode": "browser",
}

_lock = threading.Lock()
_cache: dict[str, Any] | None = None


def config_path() -> Path:
    path = Path(settings.runtime_config_path)
    if not path.is_absolute():
        path = BACKEND_ROOT / path
    return path


def _env_default_purchase_mode() -> str:
    """环境变量 PURCHASE_HTTP_FIRST 作为缺省值。"""
    return "http" if settings.purchase_http_first else "browser"


def _load() -> dict[str, Any]:
    global _cache
    if _cache is not None:
        return _cache
    data = dict(_DEFAULTS)
    data["purchase_mode"] = _env_default_purchase_mode()
    path = config_path()
    if path.is_file():
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                mode = str(stored.get("purchase_mode") or "").strip()
                if mode in VALID_MODES:
                    data["purchase_mode"] = mode
        except Exception:  # noqa: BLE001 - 配置损坏时回退默认值
            logger.warning("运行时配置解析失败，使用默认值: %s", path)
    _cache = data
    return _cache


def _save(data: dict[str, Any]) -> None:
    global _cache
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp.replace(path)
    _cache = data


def reload() -> dict[str, Any]:
    global _cache
    with _lock:
        _cache = None
        return dict(_load())


def purchase_mode() -> str:
    """当前抢购通道：browser / http。"""
    return str(_load()["purchase_mode"])


def purchase_http_first() -> bool:
    return purchase_mode() == "http"


def set_purchase_mode(mode: str) -> str:
    normalized = mode.strip().lower()
    if normalized not in VALID_MODES:
        raise ValueError(
            f"未知抢购通道 {mode!r}，可选值: {', '.join(VALID_MODES)}"
        )
    with _lock:
        data = dict(_load())
        data["purchase_mode"] = normalized
        _save(data)
    logger.info("抢购通道已切换为 %s", normalized)
    return normalized


def snapshot() -> dict[str, Any]:
    data = dict(_load())
    return {
        "purchase_mode": data["purchase_mode"],
        "env_default": _env_default_purchase_mode(),
        "source": "runtime" if config_path().is_file() else "env",
        "config_path": str(config_path()),
    }
