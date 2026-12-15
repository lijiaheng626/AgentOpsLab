from __future__ import annotations

from typing import Set


TERMINAL_STATUSES: Set[str] = {"completed", "failed", "cancelled", "budget_exceeded"}
ACTIVE_STATUSES: Set[str] = {"queued", "running", "waiting_approval"}
ROLES: Set[str] = {"viewer", "operator", "admin"}

MUTATING_TOOLS: Set[str] = {"save_runbook", "propose_remediation_ticket"}
READONLY_TOOLS: Set[str] = {
    "search_knowledge",
    "read_knowledge_chunk",
    "query_service_logs",
    "query_service_metrics",
    "probe_service_health",
    "list_recent_deployments",
}
