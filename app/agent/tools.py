from __future__ import annotations

import asyncio
from pathlib import Path
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
import uuid

import aiohttp

from app.agent.citation import render_runbook_markdown, validate_diagnostic_report
from app.agent.mcp_client import McpClientManager
from app.core.config import Settings
from app.core.exceptions import PolicyViolationError
from app.core.security import canonical_json, compute_arguments_hmac, sha256_hex
from app.domain.models import MUTATING_TOOLS
from app.domain.schemas import DiagnosticReport
from app.knowledge.retriever import RunbookIndex
from app.knowledge.telemetry import TelemetryStore
from app.repositories.base import IncidentRepository


class ApprovalRequiredSignal(Exception):
    """Raised when a mutating tool pauses the worker cleanly so another worker can resume post-approval."""

    def __init__(self, approval: Dict[str, Any]) -> None:
        super().__init__(f"Approval required for {approval['tool_name']}")
        self.approval = approval


def _fn_def(name: str, description: str, properties: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required or [],
            },
        },
    }


BUILTIN_TOOLS: List[Dict[str, Any]] = [
    _fn_def(
        "search_knowledge",
        "Search versioned Markdown runbooks using bilingual FTS5 BM25 (+ optional vector RRF).",
        {"query": {"type": "string"}, "limit": {"type": "integer"}},
        ["query"],
    ),
    _fn_def(
        "read_knowledge_chunk",
        "Read the full content and source metadata of a specific knowledge chunk ID.",
        {"chunk_id": {"type": "string"}},
        ["chunk_id"],
    ),
    _fn_def(
        "query_service_logs",
        "Query recent structured service error/warning logs (secrets redacted).",
        {
            "service": {"type": "string"},
            "level": {"type": "string"},
            "keyword": {"type": "string"},
            "limit": {"type": "integer"},
        },
    ),
    _fn_def(
        "query_service_metrics",
        "Query recent service metrics snapshot (P99 latency, error rate, CPU, memory, DB pool).",
        {"service": {"type": "string"}},
    ),
    _fn_def(
        "list_recent_deployments",
        "List recent service deployments and config changes.",
        {"service": {"type": "string"}, "limit": {"type": "integer"}},
    ),
    _fn_def(
        "probe_service_health",
        "Perform a safe read-only HTTP GET probe against an allowlisted loopback health endpoint.",
        {"url": {"type": "string"}},
        ["url"],
    ),
    _fn_def(
        "save_runbook",
        "Persist a verified DiagnosticReport as a Markdown Runbook artifact (requires human approval when enabled).",
        {"title": {"type": "string"}, "report": {"type": "object"}},
        ["title", "report"],
    ),
    _fn_def(
        "propose_remediation_ticket",
        "Create a simulated remediation action ticket (rollback/restart/scale) requiring human approval.",
        {
            "service": {"type": "string"},
            "action": {"type": "string"},
            "target_version": {"type": "string"},
            "reason": {"type": "string"},
            "citation_ids": {"type": "array", "items": {"type": "string"}},
        },
        ["service", "action", "reason", "citation_ids"],
    ),
]


def safe_probe_url(raw_url: str, settings: Settings) -> str:
    candidate = raw_url.strip().rstrip(".,;，。；")
    parsed = urlparse(candidate)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname not in settings.allowed_probe_hosts
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in settings.allowed_probe_paths
    ):
        return ""
    return candidate


class AIOpsToolExecutor:
    """Executes read-only and approval-gated mutating AIOps tools, recording durable evidences."""

    def __init__(
        self,
        *,
        settings: Settings,
        repo: IncidentRepository,
        knowledge: RunbookIndex,
        telemetry: TelemetryStore,
        mcp: Optional[McpClientManager] = None,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.knowledge = knowledge
        self.telemetry = telemetry
        self.mcp = mcp

    def tool_definitions(self, *, mode: str = "react") -> List[Dict[str, Any]]:
        defs = list(BUILTIN_TOOLS)
        if mode == "plan":
            defs = [d for d in defs if d["function"]["name"] not in MUTATING_TOOLS]
        if self.mcp:
            defs.extend(self.mcp.tool_definitions(mode=mode))
        return defs

    async def execute(
        self,
        *,
        incident: Dict[str, Any],
        step: int,
        tool_name: str,
        arguments: Dict[str, Any],
        valid_evidence_ids: set,
    ) -> Dict[str, Any]:
        mode = incident.get("mode", "react")
        if mode == "plan" and tool_name in MUTATING_TOOLS:
            raise PolicyViolationError(f"Tool '{tool_name}' is forbidden in read-only plan mode", code="plan_mode_guard")

        if tool_name.startswith("mcp__") and self.mcp:
            return await self._exec_mcp(incident, step, tool_name, arguments)

        if tool_name == "search_knowledge":
            return await self._search_knowledge(incident, step, arguments)
        if tool_name == "read_knowledge_chunk":
            return await self._read_chunk(incident, step, arguments)
        if tool_name == "query_service_logs":
            return await self._query_logs(incident, step, arguments)
        if tool_name == "query_service_metrics":
            return await self._query_metrics(incident, step, arguments)
        if tool_name == "list_recent_deployments":
            return await self._list_deployments(incident, step, arguments)
        if tool_name == "probe_service_health":
            return await self._probe_health(incident, step, arguments)
        if tool_name in MUTATING_TOOLS:
            await self._enforce_approval_gate(incident, step, tool_name, arguments)
            if tool_name == "save_runbook":
                return await self._save_runbook(incident, arguments, valid_evidence_ids)
            if tool_name == "propose_remediation_ticket":
                return await self._propose_remediation(incident, arguments, valid_evidence_ids)

        raise PolicyViolationError(f"Unknown tool: {tool_name}", code="unknown_tool")

    async def _record_ev(
        self,
        *,
        incident: Dict[str, Any],
        step: int,
        evidence_id: str,
        source_type: str,
        source_ref: str,
        summary: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        existing = await self.repo.get_evidence(evidence_id, incident["id"])
        if existing:
            return existing
        return await self.repo.record_evidence(
            evidence_id=evidence_id,
            incident_id=incident["id"],
            tenant_id=incident["tenant_id"],
            step=step,
            source_type=source_type,
            source_ref=source_ref,
            summary=summary,
            payload=payload,
            content_sha256=sha256_hex(canonical_json(payload)),
        )

    async def _search_knowledge(
        self, incident: Dict[str, Any], step: int, arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        query = str(arguments.get("query") or "")
        limit = max(1, min(int(arguments.get("limit") or 3), 5))
        res = await asyncio.to_thread(self.knowledge.search, query, limit)
        recorded = []
        for match in res.get("matches", []):
            ev = await self._record_ev(
                incident=incident,
                step=step,
                evidence_id=match["id"],
                source_type="knowledge",
                source_ref=f"{match['source']}#L{match['start_line']}-L{match['end_line']}",
                summary=match["content"][:220],
                payload=match,
            )
            recorded.append({"id": ev["id"], "source_type": ev["source_type"], "source_ref": ev["source_ref"], "summary": ev["summary"]})
        return {
            "version": res["version"],
            "retriever": res["retriever"],
            "matches": res["matches"],
            "recorded_evidences": recorded,
        }

    async def _read_chunk(self, incident: Dict[str, Any], step: int, arguments: Dict[str, Any]) -> Dict[str, Any]:
        cid = str(arguments.get("chunk_id") or "")
        chunk = await asyncio.to_thread(self.knowledge.get_chunk, cid)
        if not chunk:
            return {"found": False, "chunk_id": cid, "recorded_evidences": []}
        ev = await self._record_ev(
            incident=incident,
            step=step,
            evidence_id=chunk["id"],
            source_type="knowledge",
            source_ref=f"{chunk['source']}#L{chunk['start_line']}-L{chunk['end_line']}",
            summary=chunk["content"][:220],
            payload=chunk,
        )
        return {
            "found": True,
            "chunk": chunk,
            "recorded_evidences": [{"id": ev["id"], "source_type": ev["source_type"], "source_ref": ev["source_ref"], "summary": ev["summary"]}],
        }

    async def _query_logs(self, incident: Dict[str, Any], step: int, arguments: Dict[str, Any]) -> Dict[str, Any]:
        service = arguments.get("service")
        level = arguments.get("level")
        keyword = arguments.get("keyword")
        limit = int(arguments.get("limit") or 8)
        rows = await asyncio.to_thread(
            self.telemetry.query_logs,
            service=str(service) if service else None,
            level=str(level) if level else None,
            keyword=str(keyword) if keyword else None,
            limit=limit,
        )
        recorded = []
        for row in rows:
            eid = str(row.get("id") or f"log-{uuid.uuid4().hex[:8]}")
            ev = await self._record_ev(
                incident=incident,
                step=step,
                evidence_id=eid,
                source_type="service_log",
                source_ref=f"{row.get('service', 'unknown')}@{row.get('ts', '')}",
                summary=f"[{row.get('level')}] {row.get('error_code')}: {row.get('message')}",
                payload=row,
            )
            recorded.append({"id": ev["id"], "source_type": ev["source_type"], "source_ref": ev["source_ref"], "summary": ev["summary"]})
        return {"count": len(rows), "logs": rows, "recorded_evidences": recorded}

    async def _query_metrics(self, incident: Dict[str, Any], step: int, arguments: Dict[str, Any]) -> Dict[str, Any]:
        service = arguments.get("service")
        rows = await asyncio.to_thread(
            self.telemetry.query_metrics,
            service=str(service) if service else None,
        )
        recorded = []
        for row in rows:
            eid = str(row.get("id") or f"metric-{uuid.uuid4().hex[:8]}")
            ev = await self._record_ev(
                incident=incident,
                step=step,
                evidence_id=eid,
                source_type="service_metric",
                source_ref=f"{row.get('service', 'unknown')}({row.get('window', 'recent')})",
                summary=f"p99={row.get('p99_latency_ms')}ms, err={row.get('error_rate_pct')}%, cpu={row.get('cpu_pct')}%, mem={row.get('memory_pct')}%",
                payload=row,
            )
            recorded.append({"id": ev["id"], "source_type": ev["source_type"], "source_ref": ev["source_ref"], "summary": ev["summary"]})
        return {"count": len(rows), "metrics": rows, "recorded_evidences": recorded}

    async def _list_deployments(self, incident: Dict[str, Any], step: int, arguments: Dict[str, Any]) -> Dict[str, Any]:
        service = arguments.get("service")
        limit = int(arguments.get("limit") or 5)
        rows = await asyncio.to_thread(
            self.telemetry.list_deployments,
            service=str(service) if service else None,
            limit=limit,
        )
        recorded = []
        for row in rows:
            eid = str(row.get("id") or f"deploy-{uuid.uuid4().hex[:8]}")
            ev = await self._record_ev(
                incident=incident,
                step=step,
                evidence_id=eid,
                source_type="deployment",
                source_ref=f"{row.get('service', 'unknown')}@{row.get('version', '')}",
                summary=f"{row.get('deployed_at')}: {row.get('summary')}",
                payload=row,
            )
            recorded.append({"id": ev["id"], "source_type": ev["source_type"], "source_ref": ev["source_ref"], "summary": ev["summary"]})
        return {"count": len(rows), "deployments": rows, "recorded_evidences": recorded}

    async def _probe_health(self, incident: Dict[str, Any], step: int, arguments: Dict[str, Any]) -> Dict[str, Any]:
        raw_url = str(arguments.get("url") or "")
        safe = safe_probe_url(raw_url, self.settings)
        if not safe:
            return {"attempted": False, "rejected": True, "reason": "URL not in loopback health allowlist", "recorded_evidences": []}
        probe_res: Dict[str, Any] = {"attempted": True, "url": safe}
        try:
            timeout = aiohttp.ClientTimeout(total=2.5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(safe, allow_redirects=False, headers={"User-Agent": "AgentOpsLab/3.0"}) as resp:
                    probe_res.update({"reachable": True, "status_code": resp.status})
        except Exception as exc:
            probe_res.update({"reachable": False, "error": str(exc)[:200]})
        eid = f"probe-{sha256_hex(safe)[:12]}"
        ev = await self._record_ev(
            incident=incident,
            step=step,
            evidence_id=eid,
            source_type="health_probe",
            source_ref=safe,
            summary=f"reachable={probe_res.get('reachable')} status={probe_res.get('status_code', probe_res.get('error'))}",
            payload=probe_res,
        )
        return {**probe_res, "recorded_evidences": [{"id": ev["id"], "source_type": ev["source_type"], "source_ref": ev["source_ref"], "summary": ev["summary"]}]}

    async def _exec_mcp(self, incident: Dict[str, Any], step: int, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        assert self.mcp is not None
        res = await self.mcp.call_tool(tool_name, arguments)
        eid = f"mcp-{sha256_hex(tool_name + canonical_json(arguments))[:12]}"
        ev = await self._record_ev(
            incident=incident,
            step=step,
            evidence_id=eid,
            source_type="mcp_tool",
            source_ref=tool_name,
            summary=json.dumps(res, ensure_ascii=False)[:220],
            payload=res,
        )
        return {**res, "recorded_evidences": [{"id": ev["id"], "source_type": ev["source_type"], "source_ref": ev["source_ref"], "summary": ev["summary"]}]}

    async def _enforce_approval_gate(
        self, incident: Dict[str, Any], step: int, tool_name: str, arguments: Dict[str, Any]
    ) -> None:
        if not incident.get("require_approval", True):
            return
        args_hmac = compute_arguments_hmac({"tool": tool_name, "arguments": arguments}, self.settings.jwt_secret)
        rule_effect = await self.repo.evaluate_permission_rule(
            tenant_id=incident["tenant_id"],
            incident_id=incident["id"],
            tool_name=tool_name,
            arguments_hmac=args_hmac,
        )
        if rule_effect == "allow":
            return
        if rule_effect == "deny":
            raise PolicyViolationError(f"Tool '{tool_name}' denied by persistent policy rule", code="permission_denied")

        existing = await self.repo.get_latest_approval_for_tool(incident["id"], tool_name, args_hmac)
        if existing is None:
            approval = await self.repo.create_approval(
                incident_id=incident["id"],
                tenant_id=incident["tenant_id"],
                tool_name=tool_name,
                arguments=arguments,
                arguments_hmac=args_hmac,
                reason=f"Mutating AIOps action '{tool_name}' requires human approval",
                step=step,
            )
            raise ApprovalRequiredSignal(approval)
        if existing["status"] == "pending":
            raise ApprovalRequiredSignal(existing)
        if existing["status"] == "rejected":
            raise PolicyViolationError(
                f"Mutating tool '{tool_name}' rejected by reviewer: {existing.get('reason') or 'rejected'}",
                code="approval_rejected",
            )

    async def _save_runbook(
        self, incident: Dict[str, Any], arguments: Dict[str, Any], valid_evidence_ids: set
    ) -> Dict[str, Any]:
        raw_report = arguments.get("report")
        if not isinstance(raw_report, dict):
            raise PolicyViolationError("save_runbook requires a DiagnosticReport dict", code="invalid_tool_args")
        report = DiagnosticReport.model_validate(raw_report)
        validate_diagnostic_report(report, valid_evidence_ids)
        evidences = await self.repo.list_evidences(incident["id"])
        markdown = render_runbook_markdown(incident, report, evidences)
        self.settings.artifact_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", incident["id"])
        target = (self.settings.artifact_dir / f"{safe_id}-runbook.md").resolve()
        if self.settings.artifact_dir.resolve() not in target.parents:
            raise PolicyViolationError("Unsafe artifact path", code="unsafe_path")
        target.write_text(markdown, encoding="utf-8")
        return {"saved": True, "path": str(target), "bytes": len(markdown.encode("utf-8")), "recorded_evidences": []}

    async def _propose_remediation(
        self, incident: Dict[str, Any], arguments: Dict[str, Any], valid_evidence_ids: set
    ) -> Dict[str, Any]:
        cites = list(arguments.get("citation_ids") or [])
        if not cites or not set(cites) <= valid_evidence_ids:
            raise PolicyViolationError("Remediation ticket must cite collected evidences", code="fabricated_citation")
        self.settings.artifact_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", incident["id"])
        target = (self.settings.artifact_dir / f"{safe_id}-remediation.json").resolve()
        ticket = {
            "ticket_id": f"REM-{uuid.uuid4().hex[:8]}",
            "incident_id": incident["id"],
            "service": str(arguments.get("service") or ""),
            "action": str(arguments.get("action") or ""),
            "target_version": arguments.get("target_version"),
            "reason": str(arguments.get("reason") or ""),
            "citation_ids": cites,
            "status": "approved_simulated_ticket",
        }
        target.write_text(json.dumps(ticket, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"created": True, "ticket": ticket, "path": str(target), "recorded_evidences": []}
