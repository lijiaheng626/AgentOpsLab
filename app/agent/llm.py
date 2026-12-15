from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiohttp

from app.core.config import Settings
from app.core.security import redact_secrets


DeltaSink = Callable[[str], Awaitable[None]]


@dataclass
class ModelReply:
    content: Optional[str]
    reasoning: Optional[str]
    tool_calls: List[Dict[str, Any]]
    usage: Dict[str, int]
    provider: str
    model: str


class ModelClient:
    """Offline planner and a narrow chat-completions streaming adapter."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def complete(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        step: int,
        incident: Dict[str, Any],
        on_text_delta: Optional[DeltaSink] = None,
        on_reasoning_delta: Optional[DeltaSink] = None,
    ) -> ModelReply:
        provider = self.settings.llm_provider
        if provider == "rules":
            return await self._deterministic_react(
                messages=messages,
                tools=tools,
                step=step,
                incident=incident,
                on_text_delta=on_text_delta,
                on_reasoning_delta=on_reasoning_delta,
            )
        cfg = self.settings
        if provider not in {"openai", "deepseek", "qwen", "compatible"}:
            raise ValueError("Use rules or an OpenAI-compatible chat-completions endpoint")
        if not (cfg.llm_api_key and cfg.llm_model and cfg.llm_base_url.startswith("https://")):
            raise ValueError("Set an explicit model, HTTPS base URL and provider key")
        def scrub(value):
            if isinstance(value, dict):
                return {key: scrub(item) for key, item in value.items()}
            if isinstance(value, list):
                return [scrub(item) for item in value]
            return redact_secrets(value) if isinstance(value, str) else value

        request = dict(model=cfg.llm_model, stream=True, max_tokens=1200, messages=scrub(messages))
        if tools:
            request.update(tools=tools, tool_choice="auto")
        if provider != "qwen":
            request["stream_options"] = {"include_usage": True}
        endpoint = cfg.llm_base_url.rstrip("/") + "/chat/completions"
        auth = {"Authorization": "Bearer " + cfg.llm_api_key}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            # Never silently replay a partially delivered stream.
            async with session.post(endpoint, json=request, headers=auth, allow_redirects=False) as reply:
                if reply.status != 200:
                    raise RuntimeError(f"Model endpoint returned HTTP {reply.status}")
                return await self._read_stream(reply.content, on_text_delta, on_reasoning_delta)

    async def _read_stream(self, lines, text_sink=None, note_sink=None) -> ModelReply:
        """Decode one JSON data line at a time; reject incomplete tool arguments."""
        output, notes, parts, usage = [], [], {}, {}
        async for line in lines:
            field, separator, raw = line.decode("utf-8").partition(":")
            if not separator or field != "data":
                continue
            if raw.strip() == "[DONE]":
                break
            frame = json.loads(raw)
            if frame.get("error"):
                raise RuntimeError("Provider error during stream")
            usage.update(frame.get("usage") or {})
            for choice in frame.get("choices", []):
                if choice.get("index", 0) != 0:
                    continue
                change = choice.get("delta") or {}
                for key, accumulator, sink in (("content", output, text_sink),
                                                ("reasoning_content", notes, note_sink)):
                    piece = change.get(key)
                    if isinstance(piece, str) and piece:
                        accumulator.append(piece)
                        if sink is not None:
                            await sink(piece)
                for piece in change.get("tool_calls", []):
                    slot = parts.setdefault(int(piece["index"]), [[], [], []])
                    fn = piece.get("function", {})
                    for buf, fragment in zip(slot, (piece.get("id"), fn.get("name"), fn.get("arguments"))):
                        if fragment:
                            buf.append(fragment)
        else:
            raise ValueError("Stream ended before the completion marker")
        calls = []
        for _, buffers in sorted(parts.items()):
            call_id, name, raw_args = ("".join(buf) for buf in buffers)
            args = json.loads(raw_args or "{}")
            if not (call_id and name and isinstance(args, dict)):
                raise ValueError("Invalid streamed tool call")
            calls.append(dict(id=call_id, name=name, arguments=args))
        prompt = int(usage.get("prompt_tokens", 0))
        generated = int(usage.get("completion_tokens", 0))
        return ModelReply(
            content="".join(output) or None, reasoning="".join(notes) or None, tool_calls=calls,
            usage=dict(input_tokens=prompt, output_tokens=generated,
                       total_tokens=int(usage.get("total_tokens", prompt + generated))),
            provider=self.settings.llm_provider, model=self.settings.llm_model,
        )

    async def _deterministic_react(
        self,
        *,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        step: int,
        incident: Dict[str, Any],
        on_text_delta: Optional[DeltaSink],
        on_reasoning_delta: Optional[DeltaSink],
    ) -> ModelReply:
        """Offline multi-turn deterministic ReAct planner for zero-key demos & deterministic CI."""
        prompt = str(incident.get("prompt") or "")
        service = incident.get("service_name") or self._infer_service(prompt)
        available = {t["function"]["name"] for t in tools}
        tool_outputs = [m for m in messages if m.get("role") == "tool"]

        # Step 1: Gather read-only evidence across knowledge, logs, metrics, deployments, and optional health probe
        if step == 1 and tools:
            thought = f"需要首先收集与故障描述相关的运维知识、服务日志、指标与最近变更（目标服务：{service or '全局'}）。"
            if on_reasoning_delta:
                await on_reasoning_delta(thought)
            calls: List[Dict[str, Any]] = []
            if "search_knowledge" in available:
                calls.append(
                    {
                        "id": f"call_kb_{step}",
                        "name": "search_knowledge",
                        "arguments": {"query": prompt[:500], "limit": 3},
                    }
                )
            if "query_service_logs" in available:
                calls.append(
                    {
                        "id": f"call_logs_{step}",
                        "name": "query_service_logs",
                        "arguments": {"service": service, "limit": 8} if service else {"limit": 8},
                    }
                )
            if "query_service_metrics" in available and service:
                calls.append(
                    {
                        "id": f"call_metrics_{step}",
                        "name": "query_service_metrics",
                        "arguments": {"service": service},
                    }
                )
            if "list_recent_deployments" in available and service:
                calls.append(
                    {
                        "id": f"call_deploy_{step}",
                        "name": "list_recent_deployments",
                        "arguments": {"service": service},
                    }
                )
            url_match = re.search(r"https?://[^\s]+", prompt)
            if url_match and "probe_service_health" in available:
                calls.append(
                    {
                        "id": f"call_probe_{step}",
                        "name": "probe_service_health",
                        "arguments": {"url": url_match.group(0).rstrip(".,;，。；")},
                    }
                )
            if calls:
                return ModelReply(
                    content=None,
                    reasoning=thought,
                    tool_calls=calls,
                    usage={"input_tokens": 220, "output_tokens": 90, "total_tokens": 310},
                    provider="rules",
                    model="deterministic-react-v3",
                )

        # Parse gathered evidence from tool messages
        evidences: List[Dict[str, Any]] = []
        saved_runbook = False
        for msg in tool_outputs:
            name = msg.get("name")
            if name == "save_runbook":
                saved_runbook = True
                continue
            try:
                data = json.loads(str(msg.get("content") or "{}"))
            except json.JSONDecodeError:
                continue
            for ev in data.get("recorded_evidences") or []:
                evidences.append(ev)

        # Build structured DiagnosticReport strictly grounded in collected evidences
        report = self._build_grounded_report(prompt, service, evidences)

        # Step 2: Persist runbook in react mode (triggers HITL approval if require_approval=True)
        if (not saved_runbook and not report["abstained"] and incident.get("mode", "react") == "react"
                and "save_runbook" in available and evidences):
            thought = "已收集到有效排查证据，接下来将生成结构化 Runbook 交付物并触发人工审批门禁。"
            if on_reasoning_delta:
                await on_reasoning_delta(thought)
            return ModelReply(
                content=None,
                reasoning=thought,
                tool_calls=[
                    {
                        "id": f"call_save_{step}",
                        "name": "save_runbook",
                        "arguments": {
                            "title": f"Incident {incident['id'][:8]} Runbook",
                            "report": report,
                        },
                    }
                ],
                usage={"input_tokens": 380, "output_tokens": 140, "total_tokens": 520},
                provider="rules",
                model="deterministic-react-v3",
            )

        # Final Step: Return DiagnosticReport JSON
        thought = (
            "未获取到足够证据支撑根因推断，按防幻觉准则执行主动弃答。"
            if report["abstained"]
            else f"已完成多维证据核验（共 {len(evidences)} 条），输出带引用的结构化诊断报告。"
        )
        if on_reasoning_delta:
            await on_reasoning_delta(thought)
        content = json.dumps(report, ensure_ascii=False)
        if on_text_delta:
            await on_text_delta(content)
        return ModelReply(
            content=content,
            reasoning=thought,
            tool_calls=[],
            usage={"input_tokens": 320, "output_tokens": 220, "total_tokens": 540},
            provider="rules",
            model="deterministic-react-v3",
        )

    @staticmethod
    def _infer_service(prompt: str) -> Optional[str]:
        lowered = prompt.lower()
        for svc in ("order-service", "auth-gateway", "payment-worker", "redis-cache"):
            if svc in lowered:
                return svc
        if any(k in lowered for k in ("sql", "mysql", "postgres", "连接池", "database", "订单")):
            return "order-service"
        if any(k in lowered for k in ("401", "403", "token", "429", "auth", "鉴权", "限流")):
            return "auth-gateway"
        if any(k in lowered for k in ("oom", "connection refused", "deploy", "部署", "支付", "memory")):
            return "payment-worker"
        if any(k in lowered for k in ("redis", "bigkey", "缓存")):
            return "redis-cache"
        return None

    @staticmethod
    def _build_grounded_report(
        prompt: str, service: Optional[str], evidences: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        lowered = prompt.lower()
        severity = "info"
        if any(k in lowered for k in ("critical", "p0", "sev-1", "oom", "宕机", "全挂")):
            severity = "critical"
        elif any(k in lowered for k in ("error", "timeout", "401", "403", "429", "502", "503", "connection refused", "异常", "失败", "耗尽")):
            severity = "warning"

        cat_map = {
            "database": ("database", "sql", "postgres", "mysql", "连接池"),
            "authentication": ("401", "403", "token", "auth", "鉴权"),
            "deployment": ("deploy", "release", "connection refused", "oom", "部署"),
            "cache": ("redis", "cache", "bigkey", "缓存"),
            "gateway": ("429", "502", "503", "gateway", "限流", "熔断"),
        }
        categories = [k for k, words in cat_map.items() if any(w in lowered for w in words)] or ["general"]

        if not evidences:
            return {
                "severity": severity,
                "categories": categories,
                "summary": "未检索到匹配的运维知识库片段或服务遥测证据，主动放弃给出根因断言。",
                "verified_observations": [],
                "unverified_hypotheses": [],
                "recommended_steps": [],
                "rollback_conditions": ["在补全报错日志、服务名与变更上下文前，不执行任何变更操作。"],
                "abstained": True,
                "abstention_reason": "知识库与遥测工具均未返回与当前输入相关的证据。",
            }

        kb_evs = [ev for ev in evidences if ev["source_type"] == "knowledge"]
        telemetry_evs = [ev for ev in evidences if ev["source_type"] != "knowledge"]

        # If prompt matched zero KB chunks and only unfiltered telemetry was returned without keyword relevance, abstain when topic is completely unknown
        if not kb_evs and not service and not any(ev["source_type"] == "health_probe" for ev in evidences):
            return {
                "severity": severity,
                "categories": categories,
                "summary": "未定位到相关服务且知识库无命中，无法给出可靠诊断结论。",
                "verified_observations": [],
                "unverified_hypotheses": [],
                "recommended_steps": [],
                "rollback_conditions": ["补充受影响服务名称及错误码后重新发起诊断。"],
                "abstained": True,
                "abstention_reason": "知识库零命中且未能匹配到特定服务遥测证据。",
            }

        observations = [
            {"statement": f"{ev['source_type']}({ev['source_ref']}): {ev['summary']}", "evidence_ids": [ev["id"]]}
            for ev in telemetry_evs[:5]
        ]
        if not observations and kb_evs:
            observations.append(
                {
                    "statement": f"已检索到对应知识库条目 {kb_evs[0]['source_ref']}（仅作排查背景参考）",
                    "evidence_ids": [kb_evs[0]["id"]],
                }
            )

        hyp_source = (telemetry_evs + kb_evs)[:2]
        hypotheses = [
            {
                "statement": f"基于 {ev['source_ref']} 的线索，需重点核查最近变更与对应组件瓶颈（尚未证实为唯一根因）",
                "evidence_ids": [ev["id"]],
            }
            for ev in hyp_source
        ]

        steps = []
        for ev in kb_evs[:3]:
            steps.append(
                {
                    "action": f"查阅 {ev['source_ref']}，核对只读排查项：{ev['summary'].splitlines()[0].lstrip('# ')[:150]}",
                    "risk": "read_only",
                    "citation_ids": [ev["id"]],
                }
            )
        if telemetry_evs:
            steps.append(
                {
                    "action": f"结合遥测证据 {telemetry_evs[0]['source_ref']} 制定并人工审批处置 Runbook/变更工单",
                    "risk": "requires_approval",
                    "citation_ids": [telemetry_evs[0]["id"]],
                }
            )

        return {
            "severity": severity,
            "categories": categories,
            "summary": f"已基于 {len(evidences)} 条可追溯证据完成阶段排查（知识库 {len(kb_evs)} 条，遥测/探针 {len(telemetry_evs)} 条）。",
            "verified_observations": observations,
            "unverified_hypotheses": hypotheses,
            "recommended_steps": steps,
            "rollback_conditions": [
                "变更后若 5xx 错误率或 P99 延迟持续上升超过 2 分钟，立即回滚到上一个稳定版本。"
            ],
            "abstained": False,
            "abstention_reason": None,
        }
