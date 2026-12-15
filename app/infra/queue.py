from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import socket
from typing import Any, Dict, Optional, Set


class TaskQueue(ABC):
    """Abstract async work queue implemented by In-Memory Queue and Redis Streams."""

    @abstractmethod
    async def initialize(self) -> None: ...

    @abstractmethod
    async def enqueue(self, incident_id: str) -> None: ...

    @abstractmethod
    async def dequeue(self, timeout: float = 1.0) -> Optional[str]: ...

    @abstractmethod
    async def ack(self, incident_id: str) -> None: ...

    @abstractmethod
    async def ping(self) -> bool: ...

    @abstractmethod
    async def close(self) -> None: ...


class InMemoryTaskQueue(TaskQueue):
    """Single-process asyncio queue with lightweight pending deduplication."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._pending: Set[str] = set()

    async def initialize(self) -> None:
        return None

    async def enqueue(self, incident_id: str) -> None:
        if incident_id in self._pending:
            return
        self._pending.add(incident_id)
        await self._queue.put(incident_id)

    async def dequeue(self, timeout: float = 1.0) -> Optional[str]:
        try:
            item = await asyncio.wait_for(self._queue.get(), timeout=timeout)
            return item
        except asyncio.TimeoutError:
            return None

    async def ack(self, incident_id: str) -> None:
        self._pending.discard(incident_id)
        try:
            self._queue.task_done()
        except ValueError:
            pass

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        self._pending.clear()


class RedisTaskQueue(TaskQueue):
    """Distributed Redis Streams queue with Consumer Groups and XAUTOCLAIM recovery."""

    def __init__(
        self,
        redis_url: str,
        *,
        stream_name: str = "agentops:incidents:stream",
        group_name: str = "agentops-workers",
        consumer_name: Optional[str] = None,
        claim_idle_ms: int = 35_000,
    ) -> None:
        self.redis_url = redis_url
        self.stream_name = stream_name
        self.group_name = group_name
        self.consumer_name = consumer_name or f"worker-{socket.gethostname()}"
        self.claim_idle_ms = claim_idle_ms
        self._client: Any = None
        self._inflight_msg_ids: Dict[str, str] = {}

    async def _ensure_client(self) -> Any:
        if self._client is None:
            try:
                import redis.asyncio as aioredis
            except ImportError as exc:
                raise RuntimeError("Redis backend requires the `redis` package installed") from exc
            self._client = aioredis.from_url(self.redis_url, decode_responses=True)
        return self._client

    async def initialize(self) -> None:
        client = await self._ensure_client()
        try:
            await client.xgroup_create(
                name=self.stream_name, groupname=self.group_name, id="0", mkstream=True
            )
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def enqueue(self, incident_id: str) -> None:
        client = await self._ensure_client()
        await client.xadd(self.stream_name, {"incident_id": incident_id})

    async def dequeue(self, timeout: float = 1.0) -> Optional[str]:
        client = await self._ensure_client()
        # First reclaim stalled entries from crashed consumers
        try:
            claimed = await client.xautoclaim(
                name=self.stream_name,
                groupname=self.group_name,
                consumername=self.consumer_name,
                min_idle_time=self.claim_idle_ms,
                start_id="0-0",
                count=1,
            )
            entries = claimed[1] if isinstance(claimed, (list, tuple)) and len(claimed) > 1 else []
            if entries:
                msg_id, fields = entries[0]
                incident_id = fields.get("incident_id")
                if incident_id:
                    self._inflight_msg_ids[incident_id] = msg_id
                    return incident_id
        except Exception:
            pass

        block_ms = max(100, int(timeout * 1000))
        response = await client.xreadgroup(
            groupname=self.group_name,
            consumername=self.consumer_name,
            streams={self.stream_name: ">"},
            count=1,
            block=block_ms,
        )
        if not response:
            return None
        _, messages = response[0]
        if not messages:
            return None
        msg_id, fields = messages[0]
        incident_id = fields.get("incident_id")
        if incident_id:
            self._inflight_msg_ids[incident_id] = msg_id
        return incident_id

    async def ack(self, incident_id: str) -> None:
        msg_id = self._inflight_msg_ids.pop(incident_id, None)
        if not msg_id:
            return
        client = await self._ensure_client()
        await client.xack(self.stream_name, self.group_name, msg_id)

    async def ping(self) -> bool:
        client = await self._ensure_client()
        return bool(await client.ping())

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
