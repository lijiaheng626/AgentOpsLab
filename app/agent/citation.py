from __future__ import annotations

from typing import Any, Dict, List, Set

from app.core.exceptions import PolicyViolationError
from app.domain.schemas import DiagnosticReport


def validate_diagnostic_report(report: DiagnosticReport, valid_evidence_ids: Set[str]) -> None:
    """Enforce strict citation grounding and anti-hallucination abstention rules."""
    if not valid_evidence_ids:
        if not report.abstained:
            raise PolicyViolationError(
                "Agent must abstain when zero evidence was collected",
                code="ungrounded_non_abstention",
            )
        if report.verified_observations or report.unverified_hypotheses or report.recommended_steps:
            raise PolicyViolationError(
                "Claims cannot be emitted when zero evidence was collected",
                code="fabricated_claims",
            )
        return

    for claim in report.verified_observations:
        if not set(claim.evidence_ids) <= valid_evidence_ids:
            raise PolicyViolationError(
                f"Verified observation cites non-existent evidence: {claim.evidence_ids}",
                code="fabricated_citation",
            )
    for claim in report.unverified_hypotheses:
        if not set(claim.evidence_ids) <= valid_evidence_ids:
            raise PolicyViolationError(
                f"Hypothesis cites non-existent evidence: {claim.evidence_ids}",
                code="fabricated_citation",
            )
    for step in report.recommended_steps:
        if not set(step.citation_ids) <= valid_evidence_ids:
            raise PolicyViolationError(
                f"Recommended step cites non-existent evidence: {step.citation_ids}",
                code="fabricated_citation",
            )
    if not report.abstained and not report.recommended_steps and not report.verified_observations:
        raise PolicyViolationError(
            "Non-abstained report must include cited observations or recommended steps",
            code="empty_grounded_report",
        )


def render_runbook_markdown(
    incident: Dict[str, Any],
    report: DiagnosticReport,
    evidences: List[Dict[str, Any]],
) -> str:
    lines: List[str] = [
        "# AgentOpsLab 故障诊断与处置 Runbook",
        "",
        f"- **Incident ID**: `{incident['id']}`",
        f"- **Trace ID**: `{incident.get('trace_id', '-')}`",
        f"- **Service**: `{incident.get('service_name') or 'unspecified'}`",
        f"- **Severity**: `{report.severity}`",
        f"- **Categories**: `{', '.join(report.categories)}`",
        f"- **Abstained**: `{report.abstained}`",
        "",
        "## 问题描述",
        incident["prompt"],
        "",
        "## 诊断摘要",
        report.summary,
        "",
    ]

    if report.abstained:
        lines.extend(
            [
                "## 证据不足说明（主动弃答）",
                report.abstention_reason or "未检索或观测到足够支撑根因判断的证据，请补充服务名、报错日志与变更时间线。",
                "",
            ]
        )

    if report.verified_observations:
        lines.append("## 已观测事实（Verified Observations）")
        for obs in report.verified_observations:
            cites = " ".join(f"[{eid}]" for eid in obs.evidence_ids)
            lines.append(f"- {obs.statement} {cites}")
        lines.append("")

    if report.unverified_hypotheses:
        lines.append("## 待验证根因假设（Unverified Hypotheses）")
        for hyp in report.unverified_hypotheses:
            cites = " ".join(f"[{eid}]" for eid in hyp.evidence_ids)
            lines.append(f"- {hyp.statement} {cites}")
        lines.append("")

    if report.recommended_steps:
        lines.append("## 建议排查与处置步骤")
        for idx, step in enumerate(report.recommended_steps, 1):
            cites = " ".join(f"[{eid}]" for eid in step.citation_ids)
            lines.append(f"{idx}. [{step.risk}] {step.action} {cites}")
        lines.append("")

    if report.rollback_conditions:
        lines.append("## 回滚与止损条件")
        for cond in report.rollback_conditions:
            lines.append(f"- {cond}")
        lines.append("")

    if evidences:
        lines.append("## 证据溯源索引")
        for ev in evidences:
            lines.append(
                f"- `[{ev['id']}]` ({ev['source_type']}) `{ev['source_ref']}` — {ev['summary']} (sha256: `{ev['content_sha256'][:12]}`)"
            )
        lines.append("")

    return "\n".join(lines)
