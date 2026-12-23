'''In-process sliding-window rate limiter (per key, per minute).

This is a single-process guard: it protects one API worker from runaway
retry loops and abusive clients. Multi-replica deployments need a shared
store (for example gateway-level limiting) in addition to this guard.
'''

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Callable


class SlidingWindowRateLimiter:
    '''Allow at most ``limit`` requests per key inside ``window_seconds``.'''

    def __init__(
        self,
        limit: int,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.limit = int(limit)
        self.window_seconds = float(window_seconds)
        self._clock = clock
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> tuple[bool, int]:
        '''Return (allowed, retry_after_seconds). limit <= 0 disables limiting.'''
        if self.limit <= 0:
            return True, 0
        now = self._clock()
        with self._lock:
            bucket = self._events[key]
            cutoff = now - self.window_seconds
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.limit:
                retry_after = max(1, int(self.window_seconds - (now - bucket[0])) + 1)
                return False, retry_after
            bucket.append(now)
            return True, 0

    def reset(self) -> None:
        '''Clear all buckets (tests and worker reloads).'''
        with self._lock:
            self._events.clear()


_limiters: dict[int, SlidingWindowRateLimiter] = {}
_limiters_lock = threading.Lock()


def get_rate_limiter(limit: int) -> SlidingWindowRateLimiter:
    '''Return the process-wide limiter for a configured limit.'''
    if limit <= 0:
        return SlidingWindowRateLimiter(0)
    with _limiters_lock:
        limiter = _limiters.get(limit)
        if limiter is None:
            limiter = SlidingWindowRateLimiter(limit)
            _limiters[limit] = limiter
        return limiter


def reset_rate_limiters() -> None:
    '''Clear and forget all process-wide limiters (tests).'''
    with _limiters_lock:
        for limiter in _limiters.values():
            limiter.reset()
        _limiters.clear()
