from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import PlainTextResponse, StreamingResponse

from app.api.deps import AppContainer, get_container, get_current_user
from app.core.logging import trace_id_var
from app.core.exceptions import ForbiddenError
from app.domain.models import TERMINAL_STATUSES
from app.domain.schemas import CreateIncidentRequest


router = APIRouter(prefix="/api/v1/incidents", tags=["incidents"])


@router.post("", status_code=202)
async def create_incident(
    req: CreateIncidentRequest,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    trace_id = getattr(request.state, "trace_id", trace_id_var.get())
    if user["role"] == "viewer":
        raise ForbiddenError("Viewers cannot create incidents")
    return await container.incident_service.create_incident(
        user=user,
        req=req,
        trace_id=trace_id,
        idempotency_key=idempotency_key,
    )


@router.get("")
async def list_incidents(
    status: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> List[Dict[str, Any]]:
    return await container.incident_service.list_incidents(user=user, status=status, limit=limit)


@router.get("/{incident_id}")
async def get_incident(
    incident_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    return await container.incident_service.get_incident(user=user, incident_id=incident_id)


@router.get("/{incident_id}/events")
async def list_events(
    incident_id: str,
    after_seq: int = Query(default=0, ge=0),
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> List[Dict[str, Any]]:
    return await container.incident_service.list_events(user=user, incident_id=incident_id, after_seq=after_seq)


@router.get("/{incident_id}/stream")
async def stream_incident(
    incident_id: str,
    after_seq: int = Query(default=0, ge=0),
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> StreamingResponse:
    incident = await container.incident_service.get_incident(user=user, incident_id=incident_id)
    cursor = after_seq
    if last_event_id and last_event_id.isdigit():
        cursor = max(cursor, int(last_event_id))

    async def sse_gen() -> AsyncIterator[str]:
        nonlocal cursor
        terminal = {"task.completed", "task.failed", "task.cancelled", "task.budget_exceeded"}
        stream = container.event_bus.subscribe(f"incident:{incident_id}")
        pending = asyncio.create_task(stream.__anext__())
        try:
            while True:
                # Re-read the durable log on wake-up. Pub/Sub is a hint, not storage.
                backlog = await container.repo.list_events(incident_id, after_seq=cursor)
                for event in backlog:
                    cursor = int(event["seq"])
                    yield f"id: {cursor}\nevent: {event['event_type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                    if event["event_type"] in terminal:
                        return
                if backlog:
                    continue
                latest = await container.repo.get_incident(incident_id, tenant_id=user["tenant_id"])
                if latest and latest["status"] in TERMINAL_STATUSES:
                    if await container.repo.list_events(incident_id, after_seq=cursor):
                        continue
                    return
                done, _ = await asyncio.wait({pending}, timeout=10.0)
                if not done:
                    yield ": heartbeat\n\n"
                    continue
                try:
                    ev = pending.result()
                except StopAsyncIteration:
                    return
                pending = asyncio.create_task(stream.__anext__())
                if ev.get("ephemeral"):
                    yield f"event: {ev['event_type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await stream.aclose()  # type: ignore[attr-defined]

    return StreamingResponse(
        sse_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/{incident_id}/trace")
async def get_trace(
    incident_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    return await container.incident_service.get_trace(user=user, incident_id=incident_id)


@router.get("/{incident_id}/evidences")
async def list_evidences(
    incident_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> List[Dict[str, Any]]:
    return await container.incident_service.list_evidences(user=user, incident_id=incident_id)


@router.get("/{incident_id}/artifact", response_class=PlainTextResponse)
async def get_runbook_artifact(
    incident_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> str:
    return await container.incident_service.get_runbook_artifact(user=user, incident_id=incident_id)


@router.get("/{incident_id}/audit/verify")
async def verify_audit(
    incident_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    return await container.incident_service.verify_audit(user=user, incident_id=incident_id)


@router.post("/{incident_id}/cancel")
async def cancel_incident(
    incident_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    return await container.incident_service.cancel_incident(user=user, incident_id=incident_id)


@router.post("/{incident_id}/recover", status_code=202)
async def recover_incident(
    incident_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    return await container.incident_service.recover_incident(user=user, incident_id=incident_id)
