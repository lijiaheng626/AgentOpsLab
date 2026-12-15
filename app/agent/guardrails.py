from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Dict, List, Optional

from app.core.exceptions import BudgetExceededError, PolicyViolationError


class TokenEstimator:
    """Fast local token estimator for budget checks before outbound model requests."""

    def count_text(self, text: Optional[str]) -> int:
        if not text:
            return 0
        ascii_chars = sum(1 for ch in text if ord(ch) < 128)
        non_ascii = len(text) - ascii_chars
        return max(1, ascii_chars // 4 + non_ascii + 4)

    def count_message(self, message: Dict[str, Any]) -> int:
        total = 6 + self.count_text(str(message.get("content") or ""))
        if message.get("tool_calls"):
            total += self.count_text(json.dumps(message["tool_calls"], ensure_ascii=False))
        return total

    def count_messages(self, messages: List[Dict[str, Any]]) -> int:
        return sum(self.count_message(m) for m in messages) + 8


@dataclass(frozen=True)
class BudgetDecision:
    status: str  # normal | warning | finalizing | exceeded
    reason: Optional[str]
    tokens_used: int
    steps_used: int


class RunBudget:
    """3-stage graduated budget guard (warning -> finalizing wrap-up -> hard stop)."""

    def __init__(
        self,
        *,
        hard_tokens: int = 40_000,
        max_steps: int = 8,
    ) -> None:
        self.hard_tokens = max(1000, hard_tokens)
        self.finalization_tokens = int(self.hard_tokens * 0.85)
        self.warning_tokens = int(self.hard_tokens * 0.65)
        self.max_steps = max(1, max_steps)

    def evaluate(self, tokens_used: int, steps_used: int) -> BudgetDecision:
        if tokens_used >= self.hard_tokens:
            return BudgetDecision("exceeded", "token_budget_exceeded", tokens_used, steps_used)
        if steps_used > self.max_steps:
            return BudgetDecision("exceeded", "max_steps_exceeded", tokens_used, steps_used)
        if tokens_used >= self.finalization_tokens or steps_used == self.max_steps:
            reason = "tokens_finalizing" if tokens_used >= self.finalization_tokens else "final_step"
            return BudgetDecision("finalizing", reason, tokens_used, steps_used)
        if tokens_used >= self.warning_tokens:
            return BudgetDecision("warning", "tokens_warning", tokens_used, steps_used)
        return BudgetDecision("normal", None, tokens_used, steps_used)


class RepeatedToolCallGuard:
    """Aborts when the model emits identical tool-call batches N consecutive turns."""

    def __init__(self, limit: int = 3) -> None:
        self.limit = limit
        self._last_sig: Optional[str] = None
        self._streak = 0

    def observe(self, tool_calls: List[Dict[str, Any]]) -> None:
        normalized = [
            {
                "name": str(c.get("name") or ""),
                "arguments": c.get("arguments") if isinstance(c.get("arguments"), dict) else {},
            }
            for c in tool_calls
        ]
        encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        sig = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        if sig == self._last_sig:
            self._streak += 1
        else:
            self._last_sig = sig
            self._streak = 1
        if self._streak >= self.limit:
            names = ", ".join(item["name"] for item in normalized)
            raise PolicyViolationError(
                f"Repeated tool call loop detected: {names}",
                code="repeated_tool_call",
            )


class ContextBudgetManager:
    """Bounds per-step prompt tokens via head+tail tool truncation and pair-safe history compaction."""

    def __init__(self, *, max_input_tokens: int = 24_000, tool_result_max_chars: int = 8_000) -> None:
        self.max_input_tokens = max_input_tokens
        self.tool_result_max_chars = tool_result_max_chars
        self.estimator = TokenEstimator()

    def truncate_tool_output(self, text: str) -> str:
        if len(text) <= self.tool_result_max_chars:
            return text
        head = self.tool_result_max_chars // 2
        tail = self.tool_result_max_chars - head - 80
        omitted = len(text) - head - max(0, tail)
        return f"{text[:head]}\n\n... [{omitted} chars omitted by context budget] ...\n\n{text[-max(0, tail):]}"

    def prepare(self, messages: List[Dict[str, Any]], *, tool_schema_tokens: int = 0) -> Dict[str, Any]:
        if not messages:
            return {"messages": [], "estimated_tokens": 0, "compacted": False, "dropped_messages": 0}
        budget = max(128, self.max_input_tokens - tool_schema_tokens)
        reduced: List[Dict[str, Any]] = []
        for msg in messages:
            copy = dict(msg)
            if copy.get("role") == "tool":
                copy["content"] = self.truncate_tool_output(str(copy.get("content") or ""))
            reduced.append(copy)

        est = self.estimator.count_messages(reduced)
        if est <= budget:
            return {"messages": reduced, "estimated_tokens": est + tool_schema_tokens, "compacted": False, "dropped_messages": 0}

        # Preserve system prompt + initial user message + recent assistant/tool pairs safely
        system_msg = reduced[0] if reduced[0].get("role") == "system" else None
        tail_start = 1 if system_msg else 0
        if tail_start < len(reduced) and reduced[tail_start].get("role") == "user":
            first_user = reduced[tail_start]
            rest = reduced[tail_start + 1 :]
        else:
            first_user = None
            rest = reduced[tail_start:]

        dropped = 0
        while len(rest) > 2 and self.estimator.count_messages(
            [m for m in (system_msg, first_user) if m] + rest
        ) > budget:
            # Drop complete assistant+tool_results groups to keep tool_call_id pairing valid
            removed = rest.pop(0)
            dropped += 1
            if removed.get("role") == "assistant" and removed.get("tool_calls"):
                while rest and rest[0].get("role") == "tool":
                    rest.pop(0)
                    dropped += 1

        prefix = [m for m in (system_msg, first_user) if m]
        if dropped > 0:
            prefix.append(
                {
                    "role": "system",
                    "content": f"[Context notice: {dropped} earlier intermediate messages were compacted to fit token budget.]",
                }
            )
        final_msgs = prefix + rest
        final_est = self.estimator.count_messages(final_msgs) + tool_schema_tokens
        if final_est > self.max_input_tokens + 4000:
            raise BudgetExceededError("Context exceeds maximum model input window", code="context_overflow")
        return {
            "messages": final_msgs,
            "estimated_tokens": final_est,
            "compacted": dropped > 0,
            "dropped_messages": dropped,
        }
