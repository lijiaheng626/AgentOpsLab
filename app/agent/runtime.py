from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import time
from typing import Any, Dict, List, Optional, Set

from pydantic import ValidationError

from app.agent.citation import validate_diagnostic_report
from app.agent.guardrails import ContextBudgetManager, RepeatedToolCallGuard, RunBudget
from app.agent.llm import ModelClient
from app.agent.tools import AIOpsToolExecutor, ApprovalRequiredSignal
from app.core.config import Settings
from app.core.exceptions import BudgetExceededError, PolicyViolationError
from app.core.logging import get_logger, tenant_id_var, trace_id_var, user_id_var
from app.core.metrics import metrics
from app.domain.models import TERMINAL_STATUSES
from app.domain.schemas import DiagnosticReport
from app.infra.event_bus import EventBus
from app.repositories.base import IncidentRepository


logger = get_logger("agentops.runtime")


SYSTEM_PROMPT = (
    "You are AgentOpsLab, an AIOps Incident Diagnostic Agent. "
    "Investigate incidents methodically using read-only diagnostic tools (knowledge search, service logs, "
    "metrics, deployments, health probes) before forming conclusions. "
    "Never fabricate evidence IDs or claims. Distinguish verified observations from unverified hypotheses. "
    "If tools return no supporting evidence, abstain honestly. "
    "Your final response MUST be strict JSON matching DiagnosticReport: "
    '{"severity":"info|warning|critical","categories":["..."],"summary":"...",'
    '"verified_observations":[{"statement":"...","evidence_ids":["..."]}],'
    '"unverified_hypotheses":[{"statement":"...","evidence_ids":["..."]}],'
    '"recommended_steps":[{"action":"...","risk":"read_only|requires_approval","citation_ids":["..."]}],'
    '"rollback_conditions":["..."],"abstained":false,"abstention_reason":null}.'
)


class AgentRuntime:
    """ReAct agent execution runtime with checkpoint recovery, distributed leases, and streaming SSE events."""

    def __init__(
        self,
        *,
        settings: Settings,
        repo: IncidentRepository,
        event_bus: EventBus,
        tool_executor: AIOpsToolExecutor,
        model_client: Optional[ModelClient] = None,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.event_bus = event_bus
        self.tools = tool_executor
        self.model = model_client or ModelClient(settings)

    async def _emit(
        self,
        incident: Dict[str, Any],
        event_type: str,
        payload: Dict[str, Any],
        *,
        step: Optional[int] = None,
        persist: bool = True,
    ) -> None:
        channel = f"incident:{incident['id']}"
        if persist:
            ev = await self.repo.append_event(
                incident["id"],
                incident["tenant_id"],
                event_type,
                payload,
                step=step,
                trace_id=incident.get("trace_id"),
            )
            await self.event_bus.publish(channel, ev)
        else:
            await self.event_bus.publish(
                channel,
                {
                    "id": 0,
                    "incident_id": incident["id"],
                    "tenant_id": incident["tenant_id"],
                    "seq": 0,
                    "step": step,
                    "trace_id": incident.get("trace_id"),
                    "event_type": event_type,
                    "payload": payload,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "ephemeral": True,
                },
            )

    async def execute(self, incident_id: str, *, worker_id: str = "embedded-worker") -> None:
        incident = await self.repo.get_incident(incident_id)
        if not incident or incident["status"] in TERMINAL_STATUSES:
            return
        if incident.get("cancel_requested"):
            await self.repo.update_incident(incident_id, status="cancelled", stop_reason="cancelled")
            await self._emit(incident, "task.cancelled", {})
            return

        claimed = await self.repo.claim_incident_lease(
            incident_id, worker_id, self.settings.worker_lease_seconds
        )
        if not claimed:
            return

        t_token = tenant_id_var.set(incident["tenant_id"])
        u_token = user_id_var.set(incident["owner_id"])
        tr_token = trace_id_var.set(incident.get("trace_id") or incident_id)

        heartbeat_stop = asyncio.Event()
        heartbeat_task = asyncio.create_task(self._lease_heartbeat(incident_id, worker_id, heartbeat_stop))

        try:
            await self._run_loop(incident_id)
        finally:
            heartbeat_stop.set()
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
            await self.repo.release_incident_lease(incident_id, worker_id)
            tenant_id_var.reset(t_token)
            user_id_var.reset(u_token)
            trace_id_var.reset(tr_token)

    async def _lease_heartbeat(self, incident_id: str, worker_id: str, stop_ev: asyncio.Event) -> None:
        interval = max(2, self.settings.worker_heartbeat_seconds)
        while not stop_ev.is_set():
            try:
                await asyncio.wait_for(stop_ev.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                ok = await self.repo.renew_incident_lease(
                    incident_id, worker_id, self.settings.worker_lease_seconds
                )
                if not ok:
                    return

    async def _run_loop(self, incident_id: str) -> None:
        incident = await self.repo.get_incident(incident_id)
        assert incident is not None

        ckpt = await self.repo.get_checkpoint(incident_id)
        pending_batch: Optional[Dict[str, Any]] = None
        if ckpt:
            state = ckpt["state"]
            messages: List[Dict[str, Any]] = list(state.get("messages") or [])
            tokens_used = int(state.get("tokens_used", 0))
            start_step = int(state.get("next_step", 1))
            outputs: Dict[str, Any] = dict(state.get("outputs") or incident.get("outputs") or {})
            pending_batch = state.get("pending_batch")
            await self._emit(incident, "task.resumed", {"resume_from_step": start_step, "tokens_used": tokens_used})
        else:
            user_header = incident["prompt"]
            if incident.get("service_name"):
                user_header = f"[Service: {incident['service_name']}]\n{user_header}"
            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_header},
            ]
            tokens_used = 0
            start_step = 1
            outputs = dict(incident.get("outputs") or {})
            await self._emit(incident, "task.started", {"mode": incident["mode"], "max_steps": incident["max_steps"]})

        existing_evidences = await self.repo.list_evidences(incident_id)
        valid_evidence_ids: Set[str] = {ev["id"] for ev in existing_evidences}

        budget = RunBudget(hard_tokens=incident["token_budget"], max_steps=incident["max_steps"])
        ctx_mgr = ContextBudgetManager(tool_result_max_chars=self.settings.tool_result_max_chars)
        repeat_guard = RepeatedToolCallGuard(limit=3)
        warned = False

        try:
            # If resuming right from an approval gate, finish the paused tool batch first without re-calling the LLM.
            if pending_batch:
                paused_step = int(pending_batch.get("step", start_step))
                remaining_calls = list(pending_batch.get("calls") or [])
                for idx, call in enumerate(remaining_calls):
                    tool_name = call["name"]
                    args = call["arguments"] if isinstance(call.get("arguments"), dict) else {}
                    await self._emit(
                        incident,
                        "tool.started",
                        {"tool": tool_name, "arguments": args, "step": paused_step, "resumed": True},
                        step=paused_step,
                    )
                    t_start = time.perf_counter()
                    try:
                        res = await self.tools.execute(
                            incident=incident,
                            step=paused_step,
                            tool_name=tool_name,
                            arguments=args,
                            valid_evidence_ids=valid_evidence_ids,
                        )
                        for ev in res.get("recorded_evidences") or []:
                            valid_evidence_ids.add(ev["id"])
                        outputs.setdefault("tool_history", []).append(
                            {"step": paused_step, "tool": tool_name, "ok": True, "summary": str(res)[:300]}
                        )
                        if tool_name == "save_runbook":
                            outputs["runbook_artifact"] = res
                        elif tool_name == "propose_remediation_ticket":
                            outputs["remediation_ticket"] = res
                        tool_text = json.dumps(res, ensure_ascii=False)
                        t_ms = round((time.perf_counter() - t_start) * 1000, 2)
                        metrics.inc("agentops_agent_tool_calls_total", tool=tool_name, status="ok")
                        metrics.observe("agentops_step_duration_ms", t_ms, kind="tool")
                        await self._emit(
                            incident,
                            "tool.completed",
                            {"tool": tool_name, "duration_ms": t_ms, "output": res},
                            step=paused_step,
                        )
                    except ApprovalRequiredSignal as sig:
                        await self.repo.save_checkpoint(
                            incident_id,
                            paused_step,
                            {
                                "messages": messages,
                                "tokens_used": tokens_used,
                                "next_step": paused_step + 1,
                                "outputs": outputs,
                                "pending_batch": {"step": paused_step, "calls": remaining_calls[idx:]},
                            },
                        )
                        await self.repo.update_incident(
                            incident_id,
                            status="waiting_approval",
                            current_step=paused_step - 1,
                            tokens_used=tokens_used,
                            spent_cents=tokens_used,
                            outputs_json=outputs,
                        )
                        await self._emit(
                            incident,
                            "approval.requested",
                            {
                                "approval_id": sig.approval["id"],
                                "tool": sig.approval["tool_name"],
                                "arguments": sig.approval["arguments"],
                                "step": paused_step,
                            },
                            step=paused_step,
                        )
                        return
                    except Exception as exc:
                        t_ms = round((time.perf_counter() - t_start) * 1000, 2)
                        metrics.inc("agentops_agent_tool_calls_total", tool=tool_name, status="error")
                        if isinstance(exc, PolicyViolationError) and exc.code in {"fabricated_citation", "ungrounded_non_abstention"}:
                            raise
                        tool_text = json.dumps({"error": str(exc)}, ensure_ascii=False)
                        await self._emit(
                            incident,
                            "tool.failed",
                            {"tool": tool_name, "duration_ms": t_ms, "error": str(exc)},
                            step=paused_step,
                        )
                    messages.append(
                        {"role": "tool", "tool_call_id": call["id"], "name": tool_name, "content": tool_text}
                    )
                await self.repo.update_incident(
                    incident_id,
                    current_step=paused_step,
                    tokens_used=tokens_used,
                    spent_cents=tokens_used,
                    outputs_json=outputs,
                )
                await self.repo.save_checkpoint(
                    incident_id,
                    paused_step,
                    {"messages": messages, "tokens_used": tokens_used, "next_step": paused_step + 1, "outputs": outputs},
                )
                start_step = paused_step + 1

            for step in range(start_step, incident["max_steps"] + 2):
                fresh = await self.repo.get_incident(incident_id)
                if not fresh or fresh.get("cancel_requested"):
                    await self.repo.update_incident(incident_id, status="cancelled", stop_reason="cancelled")
                    await self._emit(incident, "task.cancelled", {})
                    metrics.inc("agentops_incidents_completed_total", status="cancelled")
                    return

                decision = budget.evaluate(tokens_used, step)
                if decision.status == "exceeded":
                    await self.repo.update_incident(
                        incident_id,
                        status="budget_exceeded",
                        tokens_used=tokens_used,
                        spent_cents=tokens_used,
                        stop_reason=decision.reason,
                        error=f"Execution stopped: {decision.reason}",
                    )
                    await self._emit(
                        incident,
                        "task.budget_exceeded",
                        {"reason": decision.reason, "tokens_used": tokens_used, "step": step},
                        step=step,
                    )
                    metrics.inc("agentops_incidents_completed_total", status="budget_exceeded")
                    return

                if decision.status == "warning" and not warned:
                    warned = True
                    await self._emit(
                        incident, "budget.warning", {"tokens_used": tokens_used, "hard_tokens": budget.hard_tokens}, step=step
                    )

                force_final = decision.status == "finalizing"
                tool_defs = [] if force_final else self.tools.tool_definitions(mode=incident["mode"])
                schema_tokens = ctx_mgr.estimator.count_text(json.dumps(tool_defs)) if tool_defs else 0
                prepared = ctx_mgr.prepare(messages, tool_schema_tokens=schema_tokens)
                messages = prepared["messages"]
                request_msgs = (
                    messages + [{"role": "system", "content": "Budget finalizing: DO NOT call tools. Output DiagnosticReport JSON now."}]
                    if force_final
                    else messages
                )

                await self.repo.save_checkpoint(
                    incident_id,
                    step,
                    {
                        "messages": messages,
                        "tokens_used": tokens_used,
                        "next_step": step,
                        "outputs": outputs,
                    },
                )
                await self._emit(
                    incident,
                    "step.started",
                    {"step": step, "estimated_input_tokens": prepared["estimated_tokens"], "compacted": prepared["compacted"]},
                    step=step,
                )

                async def on_text(delta: str, s: int = step) -> None:
                    await self._emit(incident, "assistant.delta", {"delta": delta}, step=s, persist=False)

                async def on_reason(delta: str, s: int = step) -> None:
                    await self._emit(incident, "reasoning.delta", {"delta": delta}, step=s, persist=False)

                llm_start = time.perf_counter()
                reply = await self.model.complete(
                    messages=request_msgs,
                    tools=tool_defs,
                    step=step,
                    incident=incident,
                    on_text_delta=on_text,
                    on_reasoning_delta=on_reason,
                )
                llm_ms = round((time.perf_counter() - llm_start) * 1000, 2)
                metrics.inc("agentops_llm_requests_total", provider=reply.provider, model=reply.model)
                metrics.observe("agentops_step_duration_ms", llm_ms, kind="llm")
                step_tokens = int(reply.usage.get("total_tokens", 0))
                tokens_used += step_tokens
                metrics.inc("agentops_llm_tokens_total", float(step_tokens), provider=reply.provider)

                post_decision = budget.evaluate(tokens_used, step)
                if post_decision.status == "exceeded":
                    await self.repo.update_incident(
                        incident_id,
                        status="budget_exceeded",
                        tokens_used=tokens_used,
                        spent_cents=tokens_used,
                        stop_reason=post_decision.reason,
                        error=f"Execution stopped: {post_decision.reason}",
                    )
                    await self._emit(
                        incident,
                        "task.budget_exceeded",
                        {"reason": post_decision.reason, "tokens_used": tokens_used, "step": step},
                        step=step,
                    )
                    metrics.inc("agentops_incidents_completed_total", status="budget_exceeded")
                    return

                await self._emit(
                    incident,
                    "step.llm_completed",
                    {
                        "step": step,
                        "provider": reply.provider,
                        "model": reply.model,
                        "usage": reply.usage,
                        "duration_ms": llm_ms,
                        "has_tool_calls": bool(reply.tool_calls),
                        "reasoning": reply.reasoning,
                    },
                    step=step,
                )

                assistant_msg: Dict[str, Any] = {"role": "assistant", "content": reply.content or ""}
                if reply.tool_calls:
                    assistant_msg["tool_calls"] = [
                        {
                            "id": c["id"],
                            "type": "function",
                            "function": {
                                "name": c["name"],
                                "arguments": json.dumps(c["arguments"], ensure_ascii=False),
                            },
                        }
                        for c in reply.tool_calls
                    ]
                messages.append(assistant_msg)

                if not reply.tool_calls:
                    report = self._parse_and_validate_report(reply.content or "", valid_evidence_ids)
                    outputs["final_report"] = report.model_dump()
                    outputs["evidence_ids"] = sorted(valid_evidence_ids)
                    if report.abstained:
                        metrics.inc("agentops_abstentions_total")
                    await self.repo.update_incident(
                        incident_id,
                        status="completed",
                        current_step=step,
                        tokens_used=tokens_used,
                        spent_cents=tokens_used,
                        outputs_json=outputs,
                        report_json=report.model_dump(),
                        abstained=report.abstained,
                        result=report.summary,
                        stop_reason="completed",
                    )
                    await self.repo.save_checkpoint(
                        incident_id,
                        step,
                        {"messages": messages, "tokens_used": tokens_used, "next_step": step + 1, "outputs": outputs},
                    )
                    await self._emit(
                        incident,
                        "task.completed",
                        {
                            "report": report.model_dump(),
                            "tokens_used": tokens_used,
                            "steps": step,
                            "evidence_ids": sorted(valid_evidence_ids),
                        },
                        step=step,
                    )
                    metrics.inc("agentops_incidents_completed_total", status="completed")
                    return

                if force_final:
                    raise BudgetExceededError("Model attempted tool calls during finalization", code="run_budget")

                repeat_guard.observe(reply.tool_calls)

                for idx, call in enumerate(reply.tool_calls):
                    tool_name = call["name"]
                    args = call["arguments"] if isinstance(call.get("arguments"), dict) else {}
                    await self._emit(
                        incident,
                        "tool.started",
                        {"tool": tool_name, "arguments": args, "step": step},
                        step=step,
                    )
                    t_start = time.perf_counter()
                    try:
                        res = await self.tools.execute(
                            incident=incident,
                            step=step,
                            tool_name=tool_name,
                            arguments=args,
                            valid_evidence_ids=valid_evidence_ids,
                        )
                        for ev in res.get("recorded_evidences") or []:
                            valid_evidence_ids.add(ev["id"])
                        outputs.setdefault("tool_history", []).append(
                            {"step": step, "tool": tool_name, "ok": True, "summary": str(res)[:300]}
                        )
                        if tool_name == "save_runbook":
                            outputs["runbook_artifact"] = res
                        elif tool_name == "propose_remediation_ticket":
                            outputs["remediation_ticket"] = res
                        tool_text = json.dumps(res, ensure_ascii=False)
                        t_ms = round((time.perf_counter() - t_start) * 1000, 2)
                        metrics.inc("agentops_agent_tool_calls_total", tool=tool_name, status="ok")
                        metrics.observe("agentops_step_duration_ms", t_ms, kind="tool")
                        await self._emit(
                            incident,
                            "tool.completed",
                            {"tool": tool_name, "duration_ms": t_ms, "output": res},
                            step=step,
                        )
                    except ApprovalRequiredSignal as sig:
                        # Save exact checkpoint & remaining tool batch BEFORE suspending so any Worker resumes seamlessly!
                        await self.repo.save_checkpoint(
                            incident_id,
                            step,
                            {
                                "messages": messages,
                                "tokens_used": tokens_used,
                                "next_step": step + 1,
                                "outputs": outputs,
                                "pending_batch": {"step": step, "calls": reply.tool_calls[idx:]},
                            },
                        )
                        await self.repo.update_incident(
                            incident_id,
                            status="waiting_approval",
                            current_step=step - 1,
                            tokens_used=tokens_used,
                            spent_cents=tokens_used,
                            outputs_json=outputs,
                        )
                        await self._emit(
                            incident,
                            "approval.requested",
                            {
                                "approval_id": sig.approval["id"],
                                "tool": sig.approval["tool_name"],
                                "arguments": sig.approval["arguments"],
                                "step": step,
                            },
                            step=step,
                        )
                        return
                    except Exception as exc:
                        t_ms = round((time.perf_counter() - t_start) * 1000, 2)
                        metrics.inc("agentops_agent_tool_calls_total", tool=tool_name, status="error")
                        # Fabricated citations or plan-mode violations fail immediately when strict
                        if isinstance(exc, PolicyViolationError) and exc.code in {"fabricated_citation", "ungrounded_non_abstention"}:
                            raise
                        tool_text = json.dumps({"error": str(exc)}, ensure_ascii=False)
                        await self._emit(
                            incident,
                            "tool.failed",
                            {"tool": tool_name, "duration_ms": t_ms, "error": str(exc)},
                            step=step,
                        )

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "name": tool_name,
                            "content": tool_text,
                        }
                    )

                await self.repo.update_incident(
                    incident_id,
                    current_step=step,
                    tokens_used=tokens_used,
                    spent_cents=tokens_used,
                    outputs_json=outputs,
                )
                await self.repo.save_checkpoint(
                    incident_id,
                    step,
                    {"messages": messages, "tokens_used": tokens_used, "next_step": step + 1, "outputs": outputs},
                )

        except Exception as exc:
            logger.exception("Incident execution failed", extra={"extra_fields": {"incident_id": incident_id}})
            code = getattr(exc, "code", "runtime_error")
            await self.repo.update_incident(
                incident_id,
                status="failed",
                tokens_used=tokens_used,
                spent_cents=tokens_used,
                outputs_json=outputs,
                error=str(exc),
                stop_reason=code,
            )
            await self._emit(incident, "task.failed", {"error": str(exc), "code": code})
            metrics.inc("agentops_incidents_completed_total", status="failed")

    @staticmethod
    def _parse_and_validate_report(raw_content: str, valid_evidence_ids: Set[str]) -> DiagnosticReport:
        cleaned = raw_content.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise PolicyViolationError("Final model reply is not valid DiagnosticReport JSON", code="invalid_report_json")
        try:
            report = DiagnosticReport.model_validate_json(cleaned[start : end + 1])
        except ValidationError as exc:
            raise PolicyViolationError(f"DiagnosticReport schema violation: {exc}", code="invalid_report_schema") from exc
        validate_diagnostic_report(report, valid_evidence_ids)
        return report
