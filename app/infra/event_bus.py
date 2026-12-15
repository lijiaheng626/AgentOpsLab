from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections import defaultdict
import json
from typing import Any, AsyncIterator, Dict, Set


class EventBus(ABC):
    """Real-time event pub/sub abstraction for zero-polling SSE streaming."""

    @abstractmethod
    async def publish(self, channel: str, event: Dict[str, Any]) -> None: ...

    @abstractmethod
    def subscribe(self, channel: str) -> AsyncIterator[Dict[str, Any]]: ...

    @abstractmethod
    async def ping(self) -> bool: ...

    @abstractmethod
    async def close(self) -> None: ...


class InMemoryEventBus(EventBus):
    """Per-process asyncio queue fanout bus."""

    def __init__(self, max_queue_size: int = 256) -> None:
        self._channels: Dict[str, Set[asyncio.Queue[Dict[str, Any]]]] = defaultdict(set)
        self._max_queue_size = max_queue_size

    async def publish(self, channel: str, event: Dict[str, Any]) -> None:
        subscribers = list(self._channels.get(channel, ()))
        for queue in subscribers:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    async def subscribe(self, channel: str) -> AsyncIterator[Dict[str, Any]]:
        queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue_size)
        self._channels[channel].add(queue)
        try:
            while True:
                item = await queue.get()
                yield item
        finally:
            self._channels[channel].discard(queue)
            if not self._channels[channel]:
                self._channels.pop(channel, None)

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        self._channels.clear()


class RedisEventBus(EventBus):
    """Cross-process Redis Pub/Sub event bus for distributed API + Worker SSE."""

    def __init__(self, redis_url: str, *, prefix: str = "agentops:events:") -> None:
        self.redis_url = redis_url
        self.prefix = prefix
        self._pub_client: Any = None

    async def _ensure_pub(self) -> Any:
        if self._pub_client is None:
            try:
                import redis.asyncio as aioredis
            except ImportError as exc:
                raise RuntimeError("Redis EventBus requires the `redis` package installed") from exc
            self._pub_client = aioredis.from_url(self.redis_url, decode_responses=True)
        return self._pub_client

    async def publish(self, channel: str, event: Dict[str, Any]) -> None:
        client = await self._ensure_pub()
        await client.publish(self.prefix + channel, json.dumps(event, ensure_ascii=False))

    async def subscribe(self, channel: str) -> AsyncIterator[Dict[str, Any]]:
        try:
            import redis.asyncio as aioredis
        except ImportError as exc:
            raise RuntimeError("Redis EventBus requires the `redis` package installed") from exc
        client = aioredis.from_url(self.redis_url, decode_responses=True)
        pubsub = client.pubsub()
        topic = self.prefix + channel
        await pubsub.subscribe(topic)
        try:
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg and msg.get("type") == "message" and msg.get("data"):
                    try:
                        yield json.loads(msg["data"])
                    except json.JSONDecodeError:
                        continue
                await asyncio.sleep(0.01)
        finally:
            try:
                await pubsub.unsubscribe(topic)
                await pubsub.aclose()
            finally:
                await client.aclose()

    async def ping(self) -> bool:
        client = await self._ensure_pub()
        return bool(await client.ping())

    async def close(self) -> None:
        if self._pub_client is not None:
            await self._pub_client.aclose()
            self._pub_client = None
