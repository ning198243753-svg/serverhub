"""进程内滑动窗口限速（单机够用；多 worker 需要 Redis）。"""

import threading
import time
from collections import deque

_lock = threading.Lock()
_buckets: dict[tuple[str, str], deque[float]] = {}
MAX_KEYS = 10_000


def allow(scope: str, key: str, limit: int, window_seconds: float) -> bool:
    if limit <= 0:
        return True
    now = time.monotonic()
    bucket_key = (scope, key)
    with _lock:
        if len(_buckets) > MAX_KEYS:
            _buckets.clear()
        bucket = _buckets.get(bucket_key)
        if bucket is None:
            bucket = deque()
            _buckets[bucket_key] = bucket
        cutoff = now - window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True
