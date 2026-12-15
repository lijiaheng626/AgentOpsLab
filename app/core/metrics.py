from __future__ import annotations

from collections import defaultdict
import threading
from typing import Dict, Iterable, Tuple


class MetricsRegistry:
    """Zero-dependency Prometheus text-format metrics collector."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], float] = defaultdict(float)
        self._help: Dict[str, str] = {}
        self._types: Dict[str, str] = {}
        self._hist_counts: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], int] = defaultdict(int)
        self._hist_sums: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], float] = defaultdict(float)
        self._hist_buckets: Dict[Tuple[str, Tuple[Tuple[str, str], ...], float], int] = defaultdict(int)
        self._bucket_defs: Dict[str, Tuple[float, ...]] = {}

    def register(self, name: str, kind: str, help_text: str, buckets: Iterable[float] = ()) -> None:
        with self._lock:
            self._help[name] = help_text
            self._types[name] = kind
            if kind == "histogram":
                self._bucket_defs[name] = tuple(sorted(buckets)) or (10, 50, 100, 250, 500, 1000, 3000, 10000)

    def inc(self, name: str, value: float = 1.0, **labels: str) -> None:
        key = (name, tuple(sorted((k, str(v)) for k, v in labels.items())))
        with self._lock:
            self._counters[key] += value

    def observe(self, name: str, value: float, **labels: str) -> None:
        label_tuple = tuple(sorted((k, str(v)) for k, v in labels.items()))
        key = (name, label_tuple)
        with self._lock:
            buckets = self._bucket_defs.get(name, (10, 50, 100, 250, 500, 1000, 3000, 10000))
            self._hist_counts[key] += 1
            self._hist_sums[key] += float(value)
            for b in buckets:
                if value <= b:
                    self._hist_buckets[(name, label_tuple, b)] += 1

    def render_prometheus(self) -> str:
        lines = []
        with self._lock:
            all_names = sorted(set(self._help) | {k[0] for k in self._counters} | {k[0] for k in self._hist_counts})
            for name in all_names:
                kind = self._types.get(name, "counter")
                help_text = self._help.get(name, name)
                lines.append(f"# HELP {name} {help_text}")
                lines.append(f"# TYPE {name} {kind}")
                if kind == "counter":
                    for (metric_name, label_tuple), val in sorted(self._counters.items()):
                        if metric_name != name:
                            continue
                        lbl = self._fmt_labels(label_tuple)
                        lines.append(f"{name}{lbl} {val}")
                elif kind == "histogram":
                    buckets = self._bucket_defs.get(name, (10, 50, 100, 250, 500, 1000, 3000, 10000))
                    for (metric_name, label_tuple), count in sorted(self._hist_counts.items()):
                        if metric_name != name:
                            continue
                        for b in buckets:
                            b_labels = label_tuple + (("le", str(b)),)
                            lines.append(f"{name}_bucket{self._fmt_labels(b_labels)} {self._hist_buckets[(name, label_tuple, b)]}")
                        inf_labels = label_tuple + (("le", "+Inf"),)
                        lines.append(f"{name}_bucket{self._fmt_labels(inf_labels)} {count}")
                        lines.append(f"{name}_sum{self._fmt_labels(label_tuple)} {round(self._hist_sums[(name, label_tuple)], 3)}")
                        lines.append(f"{name}_count{self._fmt_labels(label_tuple)} {count}")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _fmt_labels(label_tuple: Tuple[Tuple[str, str], ...]) -> str:
        if not label_tuple:
            return ""
        inner = ",".join(f'{k}="{v}"' for k, v in label_tuple)
        return "{" + inner + "}"


metrics = MetricsRegistry()
metrics.register("agentops_http_requests_total", "counter", "Total HTTP requests processed")
metrics.register("agentops_incidents_created_total", "counter", "Total incidents submitted")
metrics.register("agentops_incidents_completed_total", "counter", "Total incidents reaching terminal status")
metrics.register("agentops_agent_tool_calls_total", "counter", "Total agent tool executions")
metrics.register("agentops_llm_requests_total", "counter", "Total LLM provider calls")
metrics.register("agentops_llm_tokens_total", "counter", "Total LLM tokens consumed")
metrics.register("agentops_abstentions_total", "counter", "Total runs abstaining due to insufficient evidence")
metrics.register(
    "agentops_step_duration_ms",
    "histogram",
    "Agent step and tool execution latency in milliseconds",
    buckets=(5, 25, 100, 250, 500, 1500, 5000, 15000),
)
