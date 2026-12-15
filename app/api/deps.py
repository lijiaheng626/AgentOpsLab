from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from fastapi import Depends, Header, Request

from app.core.config import Settings
from app.core.exceptions import UnauthorizedError
from app.core.logging import tenant_id_var, user_id_var
from app.core.security import safe_extract_bearer
from app.infra import (
    EventBus,
    RateLimiter,
    TaskQueue,
    create_event_bus,
    create_queue,
    create_rate_limiter,
)
from app.knowledge import EmbeddingProvider, RunbookIndex, TelemetryStore
from app.repositories import IncidentRepository, create_repository
from app.services import ApprovalService, AuthService, IncidentService, KnowledgeService
from app.worker import WorkerRunner


@dataclass
class AppContainer:
    settings: Settings
    repo: IncidentRepository
    queue: TaskQueue
    event_bus: EventBus
    rate_limiter: RateLimiter
    knowledge: RunbookIndex
    telemetry: TelemetryStore
    auth_service: AuthService
    incident_service: IncidentService
    approval_service: ApprovalService
    knowledge_service: KnowledgeService
    worker: Optional[WorkerRunner] = None

    @classmethod
    def build(cls, settings: Settings) -> "AppContainer":
        settings.ensure_dirs()
        repo = create_repository(settings)
        queue = create_queue(settings)
        event_bus = create_event_bus(settings)
        rate_limiter = create_rate_limiter(settings)
        embedding = (
            EmbeddingProvider(
                base_url=settings.embedding_base_url,
                api_key=settings.embedding_api_key,
                model=settings.embedding_model,
            )
            if settings.embedding_model and settings.embedding_api_key
            else None
        )
        knowledge = RunbookIndex(settings.db_path.parent / "knowledge_v3.db", settings.knowledge_dir, embedding=embedding)
        telemetry = TelemetryStore(settings.telemetry_dir)
        auth_service = AuthService(settings, repo)
        incident_service = IncidentService(settings, repo, queue, event_bus)
        approval_service = ApprovalService(repo, queue, event_bus)
        knowledge_service = KnowledgeService(knowledge, telemetry)
        worker = (
            WorkerRunner(
                settings=settings,
                repo=repo,
                queue=queue,
                event_bus=event_bus,
                knowledge=knowledge,
                telemetry=telemetry,
            )
            if settings.embedded_worker
            else None
        )
        return cls(
            settings=settings,
            repo=repo,
            queue=queue,
            event_bus=event_bus,
            rate_limiter=rate_limiter,
            knowledge=knowledge,
            telemetry=telemetry,
            auth_service=auth_service,
            incident_service=incident_service,
            approval_service=approval_service,
            knowledge_service=knowledge_service,
            worker=worker,
        )

    async def startup(self) -> None:
        await self.repo.init_schema()
        await self.queue.initialize()
        await self.auth_service.ensure_demo_users()
        if self.worker is not None:
            await self.worker.start()

    async def shutdown(self) -> None:
        if self.worker is not None:
            await self.worker.stop()
        await self.event_bus.close()
        await self.queue.close()
        await self.rate_limiter.close()
        await self.repo.close()


def get_container(request: Request) -> AppContainer:
    return request.app.state.container


async def get_current_user(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    raw_token = safe_extract_bearer(authorization)
    if not raw_token:
        raise UnauthorizedError("Missing Bearer authentication token")
    user = container.auth_service.authenticate_token(raw_token)
    tenant_id_var.set(user["tenant_id"])
    user_id_var.set(user["id"])
    request.state.auth_user = user
    return user
