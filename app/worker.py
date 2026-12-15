from __future__ import annotations

import asyncio
import os
import signal
import socket
from typing import Optional, Set
import uuid

from app.agent.mcp_client import McpClientManager
from app.agent.runtime import AgentRuntime
from app.agent.tools import AIOpsToolExecutor
from app.core.config import Settings, load_settings
from app.core.logging import get_logger
from app.infra import EventBus, TaskQueue, create_event_bus, create_queue
from app.knowledge import EmbeddingProvider, RunbookIndex, TelemetryStore
from app.repositories import IncidentRepository, create_repository


logger = get_logger("agentops.worker")


class WorkerRunner:
    """Async worker consuming queued incidents with semaphore concurrency and lease recovery."""

    def __init__(
        self,
        *,
        settings: Settings,
        repo: IncidentRepository,
        queue: TaskQueue,
        event_bus: EventBus,
        knowledge: RunbookIndex,
        telemetry: TelemetryStore,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.queue = queue
        self.event_bus = event_bus
        self.knowledge = knowledge
        self.telemetry = telemetry
        self.worker_id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.mcp = McpClientManager(settings.mcp_servers_json)
        self.tool_executor = AIOpsToolExecutor(
            settings=settings,
            repo=repo,
            knowledge=knowledge,
            telemetry=telemetry,
            mcp=self.mcp,
        )
        self.runtime = AgentRuntime(
            settings=settings,
            repo=repo,
            event_bus=event_bus,
            tool_executor=self.tool_executor,
        )
        self._stop_event = asyncio.Event()
        self._sem = asyncio.Semaphore(max(1, settings.worker_concurrency))
        self._inflight: Set[asyncio.Task[None]] = set()
        self._loop_task: Optional[asyncio.Task[None]] = None
        self._reclaim_task: Optional[asyncio.Task[None]] = None

    async def start(self) -> None:
        await asyncio.to_thread(self.knowledge.ensure)
        await self.mcp.start()
        reclaimed = await self.repo.reclaim_expired_leases()
        for inc_id in reclaimed:
            await self.queue.enqueue(inc_id)
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(self._consume_loop(), name=f"worker-{self.worker_id}")
        self._reclaim_task = asyncio.create_task(self._reclaim_loop(), name=f"reclaim-{self.worker_id}")
        logger.info("Worker started", extra={"extra_fields": {"worker_id": self.worker_id, "reclaimed": len(reclaimed)}})

    async def stop(self) -> None:
        self._stop_event.set()
        for task in (self._loop_task, self._reclaim_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if self._inflight:
            await asyncio.gather(*self._inflight, return_exceptions=True)
        await self.mcp.close()
        logger.info("Worker stopped", extra={"extra_fields": {"worker_id": self.worker_id}})

    async def _reclaim_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=15.0)
                return
            except asyncio.TimeoutError:
                try:
                    for inc_id in await self.repo.reclaim_expired_leases():
                        await self.queue.enqueue(inc_id)
                except Exception:
                    logger.exception("Lease reclaim cycle failed")

    async def _consume_loop(self) -> None:
        while not self._stop_event.is_set():
            incident_id = await self.queue.dequeue(timeout=0.5)
            if not incident_id:
                continue
            await self._sem.acquire()
            task = asyncio.create_task(self._run_job(incident_id))
            self._inflight.add(task)
            task.add_done_callback(self._inflight.discard)

    async def _run_job(self, incident_id: str) -> None:
        try:
            await self.runtime.execute(incident_id, worker_id=self.worker_id)
        except Exception:
            logger.exception("Unhandled worker error", extra={"extra_fields": {"incident_id": incident_id}})
        finally:
            await self.queue.ack(incident_id)
            self._sem.release()


async def run_standalone_worker() -> None:
    cfg = load_settings()
    cfg.ensure_dirs()
    repo = create_repository(cfg)
    queue = create_queue(cfg)
    event_bus = create_event_bus(cfg)
    embedding = (
        EmbeddingProvider(
            base_url=cfg.embedding_base_url,
            api_key=cfg.embedding_api_key,
            model=cfg.embedding_model,
        )
        if cfg.embedding_model and cfg.embedding_api_key
        else None
    )
    knowledge = RunbookIndex(cfg.db_path.parent / "knowledge_v3.db", cfg.knowledge_dir, embedding=embedding)
    telemetry = TelemetryStore(cfg.telemetry_dir)
    await repo.init_schema()
    await queue.initialize()

    worker = WorkerRunner(
        settings=cfg,
        repo=repo,
        queue=queue,
        event_bus=event_bus,
        knowledge=knowledge,
        telemetry=telemetry,
    )
    await worker.start()

    stop_ev = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_ev.set)
        except NotImplementedError:
            pass

    await stop_ev.wait()
    await worker.stop()
    await event_bus.close()
    await queue.close()
    await repo.close()


if __name__ == "__main__":
    asyncio.run(run_standalone_worker())
