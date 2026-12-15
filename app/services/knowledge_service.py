from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from app.core.exceptions import ForbiddenError, NotFoundError, PolicyViolationError
from app.domain.schemas import KnowledgeDocUpsertRequest
from app.knowledge.retriever import RunbookIndex
from app.knowledge.telemetry import TelemetryStore


class KnowledgeService:
    """Service layer managing versioned Markdown runbooks and AIOps telemetry snapshots."""

    def __init__(self, index: RunbookIndex, telemetry: TelemetryStore) -> None:
        self.index = index
        self.telemetry = telemetry

    async def stats(self) -> Dict[str, Any]:
        return await asyncio.to_thread(self.index.stats)

    async def list_documents(self) -> List[Dict[str, Any]]:
        return await asyncio.to_thread(self.index.list_documents)

    async def search(self, query: str, limit: int = 3) -> Dict[str, Any]:
        return await asyncio.to_thread(self.index.search, query, limit)

    async def upsert_document(self, *, user: Dict[str, Any], req: KnowledgeDocUpsertRequest) -> Dict[str, Any]:
        if user["role"] != "admin":
            raise ForbiddenError("Only admin role can modify knowledge runbooks")
        try:
            return await asyncio.to_thread(self.index.upsert_document, req.filename, req.content)
        except ValueError as exc:
            raise PolicyViolationError(str(exc)) from exc

    async def delete_document(self, *, user: Dict[str, Any], filename: str) -> Dict[str, Any]:
        if user["role"] != "admin":
            raise ForbiddenError("Only admin role can delete knowledge runbooks")
        try:
            return await asyncio.to_thread(self.index.delete_document, filename)
        except FileNotFoundError as exc:
            raise NotFoundError(f"Knowledge document '{filename}' not found") from exc
        except ValueError as exc:
            raise PolicyViolationError(str(exc)) from exc

    async def telemetry_summary(self) -> Dict[str, Any]:
        logs = await asyncio.to_thread(self.telemetry.query_logs, limit=30)
        metrics = await asyncio.to_thread(self.telemetry.query_metrics)
        deployments = await asyncio.to_thread(self.telemetry.list_deployments, limit=20)
        return {
            "log_count": len(logs),
            "metric_services": [m.get("service") for m in metrics],
            "deployment_count": len(deployments),
        }
