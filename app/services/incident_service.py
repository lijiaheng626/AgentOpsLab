from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Dict, List, Optional
import uuid

from app.core.config import Settings
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, PolicyViolationError
from app.core.metrics import metrics
from app.core.security import canonical_json, sha256_hex
from app.domain.models import TERMINAL_STATUSES
from app.domain.schemas import CreateIncidentRequest
from app.infra.event_bus import EventBus
from app.infra.queue import TaskQueue
from app.repositories.base import IncidentRepository


class IncidentService:
    """Application service orchestrating incident creation, idempotency, tracing, and clone recovery."""

    def __init__(
        self,
        settings: Settings,
        repo: IncidentRepository,
        queue: TaskQueue,
        event_bus: EventBus,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.queue = queue
        self.event_bus = event_bus

    async def create_incident(
        self,
        *,
        user: Dict[str, Any],
        req: CreateIncidentRequest,
        trace_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        req_hash = sha256_hex(canonical_json(req.model_dump()))
        if idempotency_key:
            cached = await self.repo.get_idempotency_key(user["tenant_id"], user["id"], idempotency_key)
            if cached:
                if cached["request_hash"] != req_hash:
                    raise ConflictError("Idempotency-Key reused with different request payload")
                return cached["response_body"]

        eff_trace_id = trace_id or str(uuid.uuid4())
        incident = await self.repo.create_incident(
            tenant_id=user["tenant_id"],
            owner_id=user["id"],
            trace_id=eff_trace_id,
            prompt=req.prompt,
            service_name=req.service_name,
            mode=req.mode,
            max_steps=req.max_steps,
            token_budget=req.token_budget,
            require_approval=req.require_approval,
        )
        ev = await self.repo.append_event(
            incident["id"],
            user["tenant_id"],
            "task.created",
            {"prompt": req.prompt, "mode": req.mode, "service_name": req.service_name},
            trace_id=eff_trace_id,
        )
        await self.event_bus.publish(f"incident:{incident['id']}", ev)
        await self.queue.enqueue(incident["id"])
        metrics.inc("agentops_incidents_created_total", mode=req.mode)

        if idempotency_key:
            await self.repo.save_idempotency_key(
                tenant_id=user["tenant_id"],
                user_id=user["id"],
                key=idempotency_key,
                request_hash=req_hash,
                status_code=202,
                response_body=incident,
            )
        return incident

    async def list_incidents(
        self, *, user: Dict[str, Any], status: Optional[str] = None, limit: int = 50
    ) -> List[Dict[str, Any]]:
        return await self.repo.list_incidents(tenant_id=user["tenant_id"], status=status, limit=limit)

    async def get_incident(self, *, user: Dict[str, Any], incident_id: str) -> Dict[str, Any]:
        incident = await self.repo.get_incident(incident_id, tenant_id=user["tenant_id"])
        if not incident:
            raise NotFoundError("Incident not found")
        return incident

    async def list_events(self, *, user: Dict[str, Any], incident_id: str, after_seq: int = 0) -> List[Dict[str, Any]]:
        await self.get_incident(user=user, incident_id=incident_id)
        return await self.repo.list_events(incident_id, after_seq=after_seq)

    async def get_trace(self, *, user: Dict[str, Any], incident_id: str) -> Dict[str, Any]:
        incident = await self.get_incident(user=user, incident_id=incident_id)
        events = await self.repo.list_events(incident_id)
        evidences = await self.repo.list_evidences(incident_id)
        llm_steps = [e["payload"] for e in events if e["event_type"] == "step.llm_completed"]
        tool_steps = [e["payload"] for e in events if e["event_type"] in {"tool.completed", "tool.failed"}]
        return {
            "incident_id": incident_id,
            "trace_id": incident.get("trace_id"),
            "status": incident["status"],
            "mode": incident.get("mode"),
            "tokens_used": incident.get("tokens_used", 0),
            "token_budget": incident.get("token_budget", 40000),
            "abstained": incident.get("abstained", False),
            "llm_steps": llm_steps,
            "tool_steps": tool_steps,
            "evidence_ids": [ev["id"] for ev in evidences],
            "report": incident.get("report"),
        }

    async def list_evidences(self, *, user: Dict[str, Any], incident_id: str) -> List[Dict[str, Any]]:
        await self.get_incident(user=user, incident_id=incident_id)
        return await self.repo.list_evidences(incident_id)

    async def get_runbook_artifact(self, *, user: Dict[str, Any], incident_id: str) -> str:
        await self.get_incident(user=user, incident_id=incident_id)
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", incident_id)
        target = (self.settings.artifact_dir / f"{safe_id}-runbook.md").resolve()
        if self.settings.artifact_dir.resolve() not in target.parents or not target.is_file():
            raise NotFoundError("Runbook artifact has not been generated yet")
        return target.read_text(encoding="utf-8")

    async def cancel_incident(self, *, user: Dict[str, Any], incident_id: str) -> Dict[str, Any]:
        if user["role"] == "viewer":
            raise ForbiddenError("Viewers cannot cancel incidents")
        incident = await self.get_incident(user=user, incident_id=incident_id)
        if incident["status"] in TERMINAL_STATUSES:
            return incident
        paused = incident["status"] == "waiting_approval"
        if paused:
            if not await self.repo.cancel_waiting(incident_id):
                raise ConflictError("Approval state changed; refresh the incident")
        else:
            await self.repo.update_incident(incident_id, cancel_requested=True)
        ev = await self.repo.append_event(
            incident_id,
            user["tenant_id"],
            "task.cancelled" if paused else "task.cancel_requested",
            {"requested_by": user["username"]},
            trace_id=incident.get("trace_id"),
        )
        await self.event_bus.publish(f"incident:{incident_id}", ev)
        return await self.get_incident(user=user, incident_id=incident_id)

    async def recover_incident(self, *, user: Dict[str, Any], incident_id: str) -> Dict[str, Any]:
        """Clone-on-recover: forks checkpoint into a fresh incident run preserving failed audit history."""
        if user["role"] == "viewer":
            raise ForbiddenError("Viewers cannot recover incidents")
        old = await self.get_incident(user=user, incident_id=incident_id)
        if old["status"] not in {"failed", "cancelled", "budget_exceeded"}:
            raise PolicyViolationError("Only terminated non-completed incidents can be recovered")
        ckpt = await self.repo.get_checkpoint(incident_id)
        if not ckpt:
            raise PolicyViolationError("Incident has no saved checkpoint to recover from")

        new_trace = str(uuid.uuid4())
        new_inc = await self.repo.create_incident(
            tenant_id=old["tenant_id"],
            owner_id=user["id"],
            trace_id=new_trace,
            prompt=old["prompt"],
            service_name=old.get("service_name"),
            mode=old.get("mode", "react"),
            max_steps=old["max_steps"],
            token_budget=old["token_budget"],
            require_approval=old["require_approval"],
            recovered_from_id=old["id"],
        )
        await self.repo.clone_checkpoint(old["id"], new_inc["id"])
        for old_ev in await self.repo.list_evidences(old["id"]):
            await self.repo.record_evidence(
                evidence_id=old_ev["id"],
                incident_id=new_inc["id"],
                tenant_id=new_inc["tenant_id"],
                step=old_ev["step"],
                source_type=old_ev["source_type"],
                source_ref=old_ev["source_ref"],
                summary=old_ev["summary"],
                payload=old_ev["payload"],
                content_sha256=old_ev["content_sha256"],
            )
        ev = await self.repo.append_event(
            new_inc["id"],
            new_inc["tenant_id"],
            "task.recovered_clone",
            {"recovered_from_id": old["id"], "checkpoint_step": ckpt["step"]},
            trace_id=new_trace,
        )
        await self.event_bus.publish(f"incident:{new_inc['id']}", ev)
        await self.queue.enqueue(new_inc["id"])
        return new_inc

    async def verify_audit(self, *, user: Dict[str, Any], incident_id: str) -> Dict[str, Any]:
        await self.get_incident(user=user, incident_id=incident_id)
        return await self.repo.verify_audit(incident_id)

    async def get_stats(self, *, user: Dict[str, Any]) -> Dict[str, Any]:
        return await self.repo.get_stats(tenant_id=user["tenant_id"])
