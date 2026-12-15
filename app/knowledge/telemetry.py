from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.security import redact_secrets


class TelemetryStore:
    """Read-only AIOps telemetry source for service logs, metrics snapshots, and recent deployments."""

    def __init__(self, telemetry_dir: Path) -> None:
        self.telemetry_dir = Path(telemetry_dir)

    def query_logs(
        self,
        *,
        service: Optional[str] = None,
        level: Optional[str] = None,
        keyword: Optional[str] = None,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        path = self.telemetry_dir / "service_logs.jsonl"
        if not path.is_file():
            return []
        limit = max(1, min(limit, 30))
        results: List[Dict[str, Any]] = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if service and entry.get("service", "").lower() != service.strip().lower():
                continue
            if level and entry.get("level", "").upper() != level.strip().upper():
                continue
            if keyword:
                haystack = f"{entry.get('message', '')} {entry.get('error_code', '')}".lower()
                if keyword.strip().lower() not in haystack:
                    continue
            safe_entry = dict(entry)
            safe_entry["message"] = redact_secrets(str(safe_entry.get("message", "")))
            results.append(safe_entry)
        return results[-limit:]

    def query_metrics(self, *, service: Optional[str] = None) -> List[Dict[str, Any]]:
        path = self.telemetry_dir / "service_metrics.json"
        if not path.is_file():
            return []
        items = json.loads(path.read_text(encoding="utf-8"))
        if service:
            target = service.strip().lower()
            items = [item for item in items if item.get("service", "").lower() == target]
        return items

    def list_deployments(self, *, service: Optional[str] = None, limit: int = 10) -> List[Dict[str, Any]]:
        path = self.telemetry_dir / "deployments.json"
        if not path.is_file():
            return []
        items = json.loads(path.read_text(encoding="utf-8"))
        if service:
            target = service.strip().lower()
            items = [item for item in items if item.get("service", "").lower() == target]
        return items[: max(1, min(limit, 20))]
