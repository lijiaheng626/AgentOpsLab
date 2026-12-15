from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.domain.schemas import ApprovalDecisionRequest
from app.infra.event_bus import EventBus
from app.infra.queue import TaskQueue
from app.repositories.base import IncidentRepository


class ApprovalService:
    """Human-in-the-loop approval service that persists decisions and re-queues paused tasks across workers."""

    def __init__(self, repo: IncidentRepository, queue: TaskQueue, event_bus: EventBus) -> None:
        self.repo = repo
        self.queue = queue
        self.event_bus = event_bus

    async def list_approvals(self, *, user: Dict[str, Any], status: Optional[str] = None) -> List[Dict[str, Any]]:
        return await self.repo.list_approvals(tenant_id=user["tenant_id"], status=status)

    async def decide_approval(
        self, *, user: Dict[str, Any], approval_id: str, req: ApprovalDecisionRequest
    ) -> Dict[str, Any]:
        if user["role"] not in {"operator", "admin"}:
            raise ForbiddenError("Only operator or admin roles can decide approvals")
        existing = await self.repo.get_approval(approval_id, tenant_id=user["tenant_id"])
        if not existing:
            raise NotFoundError("Approval request not found")
        if existing["status"] != "pending":
            raise ConflictError("Approval request has already been decided")

        updated = await self.repo.decide_approval(
            approval_id, req.decision, req.reason, user["username"]
        )
        if not updated:
            raise ConflictError("Approval decision raced with another request")

        if req.remember_scope in {"incident", "tenant"} and existing.get("arguments_hmac"):
            scope_id = existing["incident_id"] if req.remember_scope == "incident" else user["tenant_id"]
            effect = "allow" if req.decision == "approved" else "deny"
            await self.repo.add_permission_rule(
                tenant_id=user["tenant_id"],
                scope=req.remember_scope,
                scope_id=scope_id,
                tool_name=existing["tool_name"],
                arguments_hmac=existing["arguments_hmac"],
                effect=effect,
                created_by=user["username"],
            )

        ev = await self.repo.append_event(
            existing["incident_id"],
            user["tenant_id"],
            "approval.decided",
            {
                "approval_id": approval_id,
                "decision": req.decision,
                "reason": req.reason,
                "decided_by": user["username"],
                "remember_scope": req.remember_scope,
            },
        )
        await self.event_bus.publish(f"incident:{existing['incident_id']}", ev)
        await self.repo.update_incident(existing["incident_id"], status="queued")
        await self.queue.enqueue(existing["incident_id"])
        return updated
