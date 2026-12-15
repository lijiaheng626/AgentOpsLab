from __future__ import annotations

from app.core.config import Settings
from app.infra.event_bus import EventBus, InMemoryEventBus, RedisEventBus
from app.infra.queue import InMemoryTaskQueue, RedisTaskQueue, TaskQueue
from app.infra.rate_limit import InMemoryRateLimiter, RateLimiter, RedisRateLimiter


def create_queue(settings: Settings) -> TaskQueue:
    if settings.queue_backend == "redis":
        return RedisTaskQueue(settings.redis_url)
    return InMemoryTaskQueue()


def create_event_bus(settings: Settings) -> EventBus:
    if settings.queue_backend == "redis":
        return RedisEventBus(settings.redis_url)
    return InMemoryEventBus()


def create_rate_limiter(settings: Settings) -> RateLimiter:
    if settings.queue_backend == "redis":
        return RedisRateLimiter(settings.redis_url)
    return InMemoryRateLimiter()


__all__ = [
    "EventBus",
    "InMemoryEventBus",
    "InMemoryRateLimiter",
    "InMemoryTaskQueue",
    "RateLimiter",
    "RedisEventBus",
    "RedisRateLimiter",
    "RedisTaskQueue",
    "TaskQueue",
    "create_event_bus",
    "create_queue",
    "create_rate_limiter",
]
