"""进程内滑动窗口限速（单机够用；多 worker 需要 Redis）。

容量上限按 scope 独立计算（MAX_KEYS_PER_SCOPE）。到达上限后的策略是**失败关闭**：
先回收窗口内已经没有任何记录的过期桶；仍然满就拒绝该 scope 下的新键，
而不是清空整表或淘汰存活桶——那样等于把别人的计数一起归零，
攻击者只要灌满表就能让自己的限流额度重置（限流绕过）。
按 scope 分账还能避免「灌满 public 表把 admin 认证计数挤掉」。
"""

import threading
import time
from collections import deque

_lock = threading.Lock()
_buckets: dict[tuple[str, str], deque[float]] = {}
_scope_size: dict[str, int] = {}
MAX_KEYS_PER_SCOPE = 10_000
# 兼容旧名字（外部只读引用）
MAX_KEYS = MAX_KEYS_PER_SCOPE
# 单个键的最大长度：限流键来自请求头，不设上限会让攻击者用超长串撑内存
MAX_KEY_LEN = 96


def _normalize_key(key: str) -> str:
    key = key.strip()
    return key[:MAX_KEY_LEN] if len(key) > MAX_KEY_LEN else key


def _prune_expired(now: float, window_seconds: float) -> None:
    """只回收窗口内已无任何记录的桶（对存活计数零影响）。"""
    cutoff = now - window_seconds
    stale = [
        bucket_key
        for bucket_key, bucket in _buckets.items()
        if not bucket or bucket[-1] <= cutoff
    ]
    for bucket_key in stale:
        del _buckets[bucket_key]
        scope = bucket_key[0]
        remaining = _scope_size.get(scope, 1) - 1
        if remaining > 0:
            _scope_size[scope] = remaining
        else:
            _scope_size.pop(scope, None)


def allow(scope: str, key: str, limit: int, window_seconds: float) -> bool:
    if limit <= 0:
        return True
    now = time.monotonic()
    bucket_key = (scope, _normalize_key(key))
    with _lock:
        bucket = _buckets.get(bucket_key)
        if bucket is None:
            if _scope_size.get(scope, 0) >= MAX_KEYS_PER_SCOPE:
                _prune_expired(now, window_seconds)
                if _scope_size.get(scope, 0) >= MAX_KEYS_PER_SCOPE:
                    # 该 scope 已满且全在活跃窗口内：拒绝新键（失败关闭）
                    return False
            bucket = deque()
            _buckets[bucket_key] = bucket
            _scope_size[scope] = _scope_size.get(scope, 0) + 1
        cutoff = now - window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True
