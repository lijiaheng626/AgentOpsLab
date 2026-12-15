from __future__ import annotations

from abc import ABC, abstractmethod
from collections import defaultdict, deque
import threading
import time
from typing import Any, Deque, Dict, Tuple
import uuid


class RateLimiter(ABC):
    """Sliding-window API rate limiter."""

    @abstractmethod
    async def allow(self, key: str, limit_per_minute: int) -> Tuple[bool, int, int]:
        """Returns (allowed, remaining, retry_after_seconds)."""
        ...

    @abstractmethod
    async def close(self) -> None: ...


class InMemoryRateLimiter(RateLimiter):
    def __init__(self) -> None:
        self._buckets: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    async def allow(self, key: str, limit_per_minute: int) -> Tuple[bool, int, int]:
        if limit_per_minute <= 0:
            return True, 0, 0
        now = time.monotonic()
        cutoff = now - 60.0
        with self._lock:
            bucket = self._buckets[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit_per_minute:
                retry_after = max(1, int(60.0 - (now - bucket[0])) + 1)
                return False, 0, retry_after
            bucket.append(now)
            remaining = max(0, limit_per_minute - len(bucket))
            return True, remaining, 0

    async def close(self) -> None:
        with self._lock:
            self._buckets.clear()


class RedisRateLimiter(RateLimiter):
    """Atomic ZSET sliding-window rate limiter backed by Redis."""

    def __init__(self, redis_url: str, *, prefix: str = "agentops:rl:") -> None:
        self.redis_url = redis_url
        self.prefix = prefix
        self._client: Any = None

    async def _ensure_client(self) -> Any:
        if self._client is None:
            try:
                import redis.asyncio as aioredis
            except ImportError as exc:
                raise RuntimeError("Redis rate limiter requires the `redis` package installed") from exc
            self._client = aioredis.from_url(self.redis_url, decode_responses=True)
        return self._client

    async def allow(self, key: str, limit_per_minute: int) -> Tuple[bool, int, int]:
        if limit_per_minute <= 0:
            return True, 0, 0
        client = await self._ensure_client()
        now_ms = int(time.time() * 1000)
        window_start = now_ms - 60_000
        redis_key = self.prefix + key
        member = f"{now_ms}:{uuid.uuid4().hex[:8]}"
        async with client.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(redis_key, 0, window_start)
            pipe.zcard(redis_key)
            _, current_count = await pipe.execute()
        if int(current_count) >= limit_per_minute:
            oldest = await client.zrange(redis_key, 0, 0, withscores=True)
            retry_after = 1
            if oldest:
                retry_after = max(1, int((oldest[0][1] + 60_000 - now_ms) / 1000) + 1)
            return False, 0, retry_after
        async with client.pipeline(transaction=True) as pipe:
            pipe.zadd(redis_key, {member: now_ms})
            pipe.expire(redis_key, 65)
            await pipe.execute()
        return True, max(0, limit_per_minute - int(current_count) - 1), 0

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
