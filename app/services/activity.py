"""活动与商品配置。

腾讯云活动会换场次、换 act_id，甚至把旧活动 URL 302 到新活动。
把活动配置从代码里挪到 `data/activity.json`，改活动时只改 JSON 并重启/热加载，
不需要改代码重新发版。
"""

import json
import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path

from app.core.config import settings

logger = logging.getLogger(__name__)

BACKEND_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_GOODS_PARAM: dict = {
    "BlueprintId": "LINUX_UNIX",
    "area": 1,
    "ddocUnionConnect": 0,
    "goodsNum": 1,
    "imageId": "lhbp-eqora508",
    "scenario": "0",
    "timeSpanUnit": "12m",
    "zone": "",
    "regionId": 8,
    "type": "bundle_budget_mc_lg4_01",
}


@dataclass(frozen=True)
class Activity:
    activity_url: str
    login_url: str
    do_goods_url: str
    check_available_url: str
    vip_info_url: str
    order_url: str
    act_id: int
    activity_id: int
    type: str
    name: str
    goods_param: dict = field(default_factory=dict)
    source: str = "default"


def _defaults() -> dict:
    return {
        "activity_url": settings.tencent_activity_url,
        "login_url": settings.tencent_login_url,
        "do_goods_url": settings.tencent_do_goods_url,
        "check_available_url": (
            "https://act-api.cloud.tencent.com/dianshi/check-available"
        ),
        "vip_info_url": settings.tencent_vip_info_url,
        "order_url": settings.tencent_order_url,
        "act_id": 1897632168296710,
        "activity_id": 164461404341040,
        "type": "lighthouse_v5",
        "name": "上云精选·限时秒杀-轻量4核4G3M (38元/年)",
        "goods_param": dict(DEFAULT_GOODS_PARAM),
    }


def config_path() -> Path:
    path = Path(settings.activity_config_path)
    if not path.is_absolute():
        path = BACKEND_ROOT / path
    return path


def _from_dict(data: dict, source: str) -> Activity:
    merged = _defaults()
    merged.update({k: v for k, v in data.items() if v is not None})
    goods_param = dict(DEFAULT_GOODS_PARAM)
    goods_param.update(data.get("goods_param") or {})
    return Activity(
        activity_url=str(merged["activity_url"]),
        login_url=str(merged["login_url"]),
        do_goods_url=str(merged["do_goods_url"]),
        check_available_url=str(merged["check_available_url"]),
        vip_info_url=str(merged["vip_info_url"]),
        order_url=str(merged["order_url"]),
        act_id=int(merged["act_id"]),
        activity_id=int(merged["activity_id"]),
        type=str(merged["type"]),
        name=str(merged["name"]),
        goods_param=goods_param,
        source=source,
    )


def load() -> Activity:
    path = config_path()
    if not path.exists():
        return _from_dict({}, "default")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("活动配置必须是 JSON 对象")
        return _from_dict(data, str(path))
    except Exception:  # noqa: BLE001
        logger.exception("加载活动配置失败，使用默认值: %s", path)
        return _from_dict({}, "default")


_cache: Activity | None = None
_cache_stamp: tuple[int, int] | None = None
_lock = threading.Lock()


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def current() -> Activity:
    """读当前活动配置；文件被改动（任何 worker）后自动重新加载。"""
    global _cache, _cache_stamp

    path = config_path()
    stamp = _stamp(path)
    cached = _cache
    if cached is not None and stamp == _cache_stamp:
        return cached

    with _lock:
        if _cache is not None and stamp == _cache_stamp:
            return _cache
        loaded = load()
        _cache = loaded
        _cache_stamp = _stamp(path)
        logger.info(
            "活动配置: %s (act_id=%s, activity_id=%s, 来源 %s)",
            loaded.name,
            loaded.act_id,
            loaded.activity_id,
            loaded.source,
        )
        return loaded


def reload() -> Activity:
    global _cache, _cache_stamp
    with _lock:
        _cache = None
        _cache_stamp = None
    return current()
