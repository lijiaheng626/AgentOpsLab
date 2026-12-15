from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class IncidentRepository(ABC):
    """Unified persistence contract implemented by both SQLite (local) and PostgreSQL (Docker/prod)."""

    @abstractmethod
    async def init_schema(self) -> None: ...

    @abstractmethod
    async def ping(self) -> bool: ...

    @abstractmethod
    async def close(self) -> None: ...

    # --- Users ---
    @abstractmethod
    async def create_user(
        self, *, username: str, password_hash: str, tenant_id: str, role: str
    ) -> Dict[str, Any]: ...

    @abstractmethod
    async def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]: ...

    @abstractmethod
    async def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]: ...

    # --- Incidents / Tasks ---
    @abstractmethod
    async def create_incident(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        trace_id: str,
        prompt: str,
        service_name: Optional[str],
        mode: str,
        max_steps: int,
        token_budget: int,
        require_approval: bool,
        recovered_from_id: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    @abstractmethod
    async def get_incident(self, incident_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]: ...

    @abstractmethod
    async def list_incidents(
        self, *, tenant_id: Optional[str] = None, status: Optional[str] = None, limit: int = 50
    ) -> List[Dict[str, Any]]: ...

    @abstractmethod
    async def update_incident(self, incident_id: str, **changes: Any) -> None: ...

    @abstractmethod
    async def cancel_waiting(self, incident_id: str) -> bool:
        """Invalidate a pending approval and cancel its paused task atomically."""
        ...

    @abstractmethod
    async def claim_incident_lease(self, incident_id: str, worker_id: str, lease_seconds: int) -> bool: ...

    @abstractmethod
    async def renew_incident_lease(self, incident_id: str, worker_id: str, lease_seconds: int) -> bool: ...

    @abstractmethod
    async def release_incident_lease(self, incident_id: str, worker_id: str) -> None: ...

    @abstractmethod
    async def reclaim_expired_leases(self, limit: int = 50) -> List[str]: ...

    # --- Events & Audit ---
    @abstractmethod
    async def append_event(
        self,
        incident_id: str,
        tenant_id: str,
        event_type: str,
        payload: Dict[str, Any],
        *,
        step: Optional[int] = None,
        trace_id: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    @abstractmethod
    async def list_events(self, incident_id: str, after_seq: int = 0, limit: int = 500) -> List[Dict[str, Any]]: ...

    @abstractmethod
    async def verify_audit(self, incident_id: str) -> Dict[str, Any]: ...

    # --- Checkpoints ---
    @abstractmethod
    async def save_checkpoint(self, incident_id: str, step: int, state: Dict[str, Any]) -> Dict[str, Any]: ...

    @abstractmethod
    async def get_checkpoint(self, incident_id: str) -> Optional[Dict[str, Any]]: ...

    @abstractmethod
    async def clone_checkpoint(self, source_incident_id: str, target_incident_id: str) -> Optional[Dict[str, Any]]: ...

    # --- Evidences ---
    @abstractmethod
    async def record_evidence(
        self,
        *,
        evidence_id: str,
        incident_id: str,
        tenant_id: str,
        step: int,
        source_type: str,
        source_ref: str,
        summary: str,
        payload: Dict[str, Any],
        content_sha256: str,
    ) -> Dict[str, Any]: ...

    @abstractmethod
    async def list_evidences(self, incident_id: str) -> List[Dict[str, Any]]: ...

    @abstractmethod
    async def get_evidence(self, evidence_id: str, incident_id: Optional[str] = None) -> Optional[Dict[str, Any]]: ...

    # --- Approvals & Permission Rules ---
    @abstractmethod
    async def create_approval(
        self,
        *,
        incident_id: str,
        tenant_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        arguments_hmac: str,
        reason: str,
        step: int,
    ) -> Dict[str, Any]: ...

    @abstractmethod
    async def get_approval(self, approval_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]: ...

    @abstractmethod
    async def get_latest_approval_for_tool(
        self, incident_id: str, tool_name: str, arguments_hmac: str
    ) -> Optional[Dict[str, Any]]: ...

    @abstractmethod
    async def list_approvals(
        self, *, tenant_id: Optional[str] = None, status: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]: ...

    @abstractmethod
    async def decide_approval(
        self, approval_id: str, decision: str, reason: str, decided_by: str
    ) -> Optional[Dict[str, Any]]: ...

    @abstractmethod
    async def add_permission_rule(
        self,
        *,
        tenant_id: str,
        scope: str,
        scope_id: str,
        tool_name: str,
        arguments_hmac: str,
        effect: str,
        created_by: str,
    ) -> Dict[str, Any]: ...

    @abstractmethod
    async def evaluate_permission_rule(
        self, *, tenant_id: str, incident_id: str, tool_name: str, arguments_hmac: str
    ) -> Optional[str]: ...

    # --- Idempotency ---
    @abstractmethod
    async def get_idempotency_key(self, tenant_id: str, user_id: str, key: str) -> Optional[Dict[str, Any]]: ...

    @abstractmethod
    async def save_idempotency_key(
        self,
        *,
        tenant_id: str,
        user_id: str,
        key: str,
        request_hash: str,
        status_code: int,
        response_body: Dict[str, Any],
    ) -> None: ...

    # --- Stats ---
    @abstractmethod
    async def get_stats(self, tenant_id: Optional[str] = None) -> Dict[str, Any]: ...
