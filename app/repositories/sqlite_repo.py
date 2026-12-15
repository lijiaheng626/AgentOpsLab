from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Dict, List, Optional, Tuple
import uuid

from app.core.security import canonical_json
from app.repositories.base import IncidentRepository, utc_now_iso


SCHEMA_VERSION = 3


class SQLiteRepository(IncidentRepository):
    """Normalized SQLite repository with WAL mode and backward-compatible V2 migration."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=15, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    @staticmethod
    def _existing_columns(conn: sqlite3.Connection, table: str) -> set:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {row["name"] for row in rows}

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
        if column not in SQLiteRepository._existing_columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def _init_schema_sync(self) -> None:
        with self._write_lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    prompt TEXT NOT NULL,
                    status TEXT NOT NULL,
                    plan_json TEXT NOT NULL DEFAULT '[]',
                    outputs_json TEXT NOT NULL DEFAULT '{}',
                    current_step INTEGER NOT NULL DEFAULT 0,
                    max_steps INTEGER NOT NULL DEFAULT 8,
                    budget_cents INTEGER NOT NULL DEFAULT 40000,
                    spent_cents INTEGER NOT NULL DEFAULT 0,
                    require_approval INTEGER NOT NULL DEFAULT 1,
                    result TEXT,
                    error TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(id)
                );

                CREATE TABLE IF NOT EXISTS approvals (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    arguments_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT,
                    created_at TEXT NOT NULL,
                    decided_at TEXT,
                    FOREIGN KEY(task_id) REFERENCES tasks(id)
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    previous_hash TEXT NOT NULL,
                    record_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(id)
                );

                CREATE TABLE IF NOT EXISTS checkpoints (
                    task_id TEXT PRIMARY KEY,
                    step INTEGER NOT NULL,
                    state_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(id)
                );

                CREATE TABLE IF NOT EXISTS evidences (
                    id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    step INTEGER NOT NULL,
                    source_type TEXT NOT NULL,
                    source_ref TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (task_id, id),
                    FOREIGN KEY(task_id) REFERENCES tasks(id)
                );

                CREATE TABLE IF NOT EXISTS permission_rules (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    arguments_hmac TEXT NOT NULL,
                    effect TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    tenant_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    idem_key TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    status_code INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, user_id, idem_key)
                );

                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );
                """
            )

            # Non-destructive column upgrades for existing V2 databases
            for col, ddl in (
                ("tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("owner_id", "TEXT NOT NULL DEFAULT 'system'"),
                ("trace_id", "TEXT NOT NULL DEFAULT ''"),
                ("service_name", "TEXT"),
                ("mode", "TEXT NOT NULL DEFAULT 'react'"),
                ("token_budget", "INTEGER NOT NULL DEFAULT 40000"),
                ("tokens_used", "INTEGER NOT NULL DEFAULT 0"),
                ("lease_owner", "TEXT"),
                ("lease_expires_at", "TEXT"),
                ("abstained", "INTEGER NOT NULL DEFAULT 0"),
                ("report_json", "TEXT"),
                ("recovered_from_id", "TEXT"),
                ("stop_reason", "TEXT"),
            ):
                self._ensure_column(conn, "tasks", col, ddl)

            for col, ddl in (
                ("tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("seq", "INTEGER NOT NULL DEFAULT 0"),
                ("step", "INTEGER"),
                ("trace_id", "TEXT"),
            ):
                self._ensure_column(conn, "events", col, ddl)

            # Backfill seq for pre-V3 event rows safely
            conn.execute("UPDATE events SET seq = id WHERE seq = 0")

            for col, ddl in (
                ("tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("arguments_hmac", "TEXT NOT NULL DEFAULT ''"),
                ("reason", "TEXT"),
                ("request_reason", "TEXT NOT NULL DEFAULT ''"),
                ("step", "INTEGER NOT NULL DEFAULT 0"),
                ("decided_by", "TEXT"),
            ):
                self._ensure_column(conn, "approvals", col, ddl)

            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_tasks_tenant_created ON tasks(tenant_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_tasks_status_lease ON tasks(status, lease_expires_at);
                CREATE INDEX IF NOT EXISTS idx_events_task_seq ON events(task_id, seq);
                CREATE INDEX IF NOT EXISTS idx_evidences_task ON evidences(task_id, step);
                CREATE INDEX IF NOT EXISTS idx_approvals_tenant_status ON approvals(tenant_id, status, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_perm_rules_lookup ON permission_rules(tenant_id, tool_name, arguments_hmac);
                CREATE INDEX IF NOT EXISTS idx_audit_task ON audit_log(task_id, id);
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (SCHEMA_VERSION, utc_now_iso()),
            )

    async def init_schema(self) -> None:
        await asyncio.to_thread(self._init_schema_sync)

    async def ping(self) -> bool:
        def _ping() -> bool:
            with self._connect() as conn:
                return conn.execute("SELECT 1").fetchone()[0] == 1

        return await asyncio.to_thread(_ping)

    async def close(self) -> None:
        return None

    @staticmethod
    def _row_to_incident(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
        if row is None:
            return None
        item = dict(row)
        item["plan"] = json.loads(item.pop("plan_json", "[]") or "[]")
        item["outputs"] = json.loads(item.pop("outputs_json", "{}") or "{}")
        raw_report = item.pop("report_json", None)
        item["report"] = json.loads(raw_report) if raw_report else None
        item["require_approval"] = bool(item.get("require_approval", 1))
        item["cancel_requested"] = bool(item.get("cancel_requested", 0))
        item["abstained"] = bool(item.get("abstained", 0))
        return item

    # --- Users ---
    def _create_user_sync(self, username: str, password_hash: str, tenant_id: str, role: str) -> Dict[str, Any]:
        uid = str(uuid.uuid4())
        now = utc_now_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO users(id, username, password_hash, tenant_id, role, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, username, password_hash, tenant_id, role, now),
            )
        return {
            "id": uid,
            "username": username,
            "tenant_id": tenant_id,
            "role": role,
            "created_at": now,
        }

    async def create_user(self, *, username: str, password_hash: str, tenant_id: str, role: str) -> Dict[str, Any]:
        return await asyncio.to_thread(self._create_user_sync, username, password_hash, tenant_id, role)

    async def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        def _get() -> Optional[Dict[str, Any]]:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
                return dict(row) if row else None

        return await asyncio.to_thread(_get)

    async def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        def _get() -> Optional[Dict[str, Any]]:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
                return dict(row) if row else None

        return await asyncio.to_thread(_get)

    # --- Incidents ---
    def _create_incident_sync(
        self,
        tenant_id: str,
        owner_id: str,
        trace_id: str,
        prompt: str,
        service_name: Optional[str],
        mode: str,
        max_steps: int,
        token_budget: int,
        require_approval: bool,
        recovered_from_id: Optional[str],
    ) -> Dict[str, Any]:
        inc_id = str(uuid.uuid4())
        now = utc_now_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    id, tenant_id, owner_id, trace_id, prompt, service_name, mode,
                    status, plan_json, outputs_json, current_step, max_steps,
                    budget_cents, spent_cents, token_budget, tokens_used,
                    require_approval, recovered_from_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', '[]', '{}', 0, ?, ?, 0, ?, 0, ?, ?, ?, ?)
                """,
                (
                    inc_id,
                    tenant_id,
                    owner_id,
                    trace_id,
                    prompt,
                    service_name,
                    mode,
                    max_steps,
                    token_budget,
                    token_budget,
                    int(require_approval),
                    recovered_from_id,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (inc_id,)).fetchone()
        return self._row_to_incident(row)  # type: ignore[return-value]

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
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(
            self._create_incident_sync,
            tenant_id,
            owner_id,
            trace_id,
            prompt,
            service_name,
            mode,
            max_steps,
            token_budget,
            require_approval,
            recovered_from_id,
        )

    async def get_incident(self, incident_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        def _get() -> Optional[Dict[str, Any]]:
            with self._connect() as conn:
                if tenant_id is not None:
                    row = conn.execute(
                        "SELECT * FROM tasks WHERE id = ? AND tenant_id = ?", (incident_id, tenant_id)
                    ).fetchone()
                else:
                    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (incident_id,)).fetchone()
                return self._row_to_incident(row)

        return await asyncio.to_thread(_get)

    async def list_incidents(
        self, *, tenant_id: Optional[str] = None, status: Optional[str] = None, limit: int = 50
    ) -> List[Dict[str, Any]]:
        def _list() -> List[Dict[str, Any]]:
            clauses: List[str] = []
            args: List[Any] = []
            if tenant_id is not None:
                clauses.append("tenant_id = ?")
                args.append(tenant_id)
            if status is not None:
                clauses.append("status = ?")
                args.append(status)
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            args.append(max(1, min(limit, 200)))
            with self._connect() as conn:
                rows = conn.execute(
                    f"SELECT * FROM tasks{where} ORDER BY created_at DESC LIMIT ?", tuple(args)
                ).fetchall()
            return [self._row_to_incident(r) for r in rows if r is not None]  # type: ignore[misc]

        return await asyncio.to_thread(_list)

    def _update_incident_sync(self, incident_id: str, changes: Dict[str, Any]) -> None:
        allowed = {
            "status",
            "plan_json",
            "outputs_json",
            "current_step",
            "spent_cents",
            "tokens_used",
            "result",
            "error",
            "cancel_requested",
            "abstained",
            "report_json",
            "stop_reason",
            "lease_owner",
            "lease_expires_at",
        }
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f"Unsupported incident fields: {sorted(unknown)}")
        data = dict(changes)
        for json_col in ("plan_json", "outputs_json", "report_json"):
            if json_col in data and data[json_col] is not None and not isinstance(data[json_col], str):
                data[json_col] = canonical_json(data[json_col])
        for bool_col in ("cancel_requested", "abstained"):
            if bool_col in data:
                data[bool_col] = int(bool(data[bool_col]))
        data["updated_at"] = utc_now_iso()
        cols = list(data.keys())
        assignments = ", ".join(f"{col} = ?" for col in cols)
        values = [data[col] for col in cols] + [incident_id]
        with self._write_lock, self._connect() as conn:
            conn.execute(f"UPDATE tasks SET {assignments} WHERE id = ?", values)

    async def update_incident(self, incident_id: str, **changes: Any) -> None:
        await asyncio.to_thread(self._update_incident_sync, incident_id, changes)

    async def cancel_waiting(self, incident_id: str) -> bool:
        def cancel() -> bool:
            with self._write_lock, self._connect() as conn:
                won = conn.execute(
                    """UPDATE approvals SET status='cancelled'
                       WHERE task_id=? AND status='pending' AND EXISTS
                       (SELECT 1 FROM tasks WHERE id=? AND status='waiting_approval')""",
                    (incident_id, incident_id),
                )
                if not won.rowcount:
                    return False
                conn.execute(
                    """UPDATE tasks SET status='cancelled', cancel_requested=1,
                       stop_reason='cancelled', updated_at=? WHERE id=?""",
                    (utc_now_iso(), incident_id),
                )
                return True
        return await asyncio.to_thread(cancel)

    def _claim_lease_sync(self, incident_id: str, worker_id: str, lease_seconds: int) -> bool:
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'running', lease_owner = ?, lease_expires_at = ?, updated_at = ?
                WHERE id = ?
                  AND (
                    status = 'queued'
                    OR (status = 'running' AND (lease_expires_at IS NULL OR lease_expires_at < ? OR lease_owner = ?))
                  )
                """,
                (worker_id, expires_iso, now_iso, incident_id, now_iso, worker_id),
            )
            return cur.rowcount == 1

    async def claim_incident_lease(self, incident_id: str, worker_id: str, lease_seconds: int) -> bool:
        return await asyncio.to_thread(self._claim_lease_sync, incident_id, worker_id, lease_seconds)

    def _renew_lease_sync(self, incident_id: str, worker_id: str, lease_seconds: int) -> bool:
        now_dt = datetime.now(timezone.utc)
        expires_iso = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks SET lease_expires_at = ?, updated_at = ?
                WHERE id = ? AND status = 'running' AND lease_owner = ?
                """,
                (expires_iso, now_dt.isoformat(), incident_id, worker_id),
            )
            return cur.rowcount == 1

    async def renew_incident_lease(self, incident_id: str, worker_id: str, lease_seconds: int) -> bool:
        return await asyncio.to_thread(self._renew_lease_sync, incident_id, worker_id, lease_seconds)

    def _release_lease_sync(self, incident_id: str, worker_id: str) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE tasks SET lease_owner = NULL, lease_expires_at = NULL, updated_at = ?
                WHERE id = ? AND lease_owner = ?
                """,
                (utc_now_iso(), incident_id, worker_id),
            )

    async def release_incident_lease(self, incident_id: str, worker_id: str) -> None:
        await asyncio.to_thread(self._release_lease_sync, incident_id, worker_id)

    def _reclaim_expired_sync(self, limit: int) -> List[str]:
        now_iso = utc_now_iso()
        with self._write_lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id FROM tasks
                WHERE status = 'queued'
                   OR (status = 'running' AND (lease_expires_at IS NULL OR lease_expires_at < ?))
                ORDER BY created_at ASC LIMIT ?
                """,
                (now_iso, limit),
            ).fetchall()
            ids = [row["id"] for row in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE tasks SET status = 'queued', lease_owner = NULL, lease_expires_at = NULL, updated_at = ? WHERE id IN ({placeholders})",
                    [now_iso] + ids,
                )
            return ids

    async def reclaim_expired_leases(self, limit: int = 50) -> List[str]:
        return await asyncio.to_thread(self._reclaim_expired_sync, limit)

    # --- Events & Audit ---
    def _append_event_sync(
        self,
        incident_id: str,
        tenant_id: str,
        event_type: str,
        payload: Dict[str, Any],
        step: Optional[int],
        trace_id: Optional[str],
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        payload_json = canonical_json(payload)
        with self._write_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE task_id = ?", (incident_id,)
            ).fetchone()
            next_seq = int(seq_row["max_seq"]) + 1
            cursor = conn.execute(
                """
                INSERT INTO events(task_id, tenant_id, seq, step, trace_id, event_type, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (incident_id, tenant_id, next_seq, step, trace_id, event_type, payload_json, now),
            )
            event_id = int(cursor.lastrowid)

            audit_row = conn.execute(
                "SELECT record_hash FROM audit_log WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                (incident_id,),
            ).fetchone()
            previous_hash = audit_row["record_hash"] if audit_row else "GENESIS"
            content = "|".join((incident_id, event_type, payload_json, previous_hash, now))
            record_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            conn.execute(
                """
                INSERT INTO audit_log(task_id, event_type, payload_json, previous_hash, record_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (incident_id, event_type, payload_json, previous_hash, record_hash, now),
            )
            conn.commit()
        return {
            "id": event_id,
            "incident_id": incident_id,
            "tenant_id": tenant_id,
            "seq": next_seq,
            "step": step,
            "trace_id": trace_id,
            "event_type": event_type,
            "payload": payload,
            "created_at": now,
        }

    async def append_event(
        self,
        incident_id: str,
        tenant_id: str,
        event_type: str,
        payload: Dict[str, Any],
        *,
        step: Optional[int] = None,
        trace_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(
            self._append_event_sync, incident_id, tenant_id, event_type, payload, step, trace_id
        )

    async def list_events(self, incident_id: str, after_seq: int = 0, limit: int = 500) -> List[Dict[str, Any]]:
        def _list() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM events WHERE task_id = ? AND seq > ?
                    ORDER BY seq ASC LIMIT ?
                    """,
                    (incident_id, after_seq, limit),
                ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["incident_id"] = item.pop("task_id")
                item["payload"] = json.loads(item.pop("payload_json", "{}") or "{}")
                result.append(item)
            return result

        return await asyncio.to_thread(_list)

    async def verify_audit(self, incident_id: str) -> Dict[str, Any]:
        def _verify() -> Dict[str, Any]:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM audit_log WHERE task_id = ? ORDER BY id ASC", (incident_id,)
                ).fetchall()
            previous_hash = "GENESIS"
            for row in rows:
                content = "|".join(
                    (incident_id, row["event_type"], row["payload_json"], previous_hash, row["created_at"])
                )
                expected = hashlib.sha256(content.encode("utf-8")).hexdigest()
                if row["previous_hash"] != previous_hash or row["record_hash"] != expected:
                    return {"valid": False, "records": len(rows), "broken_at": row["id"]}
                previous_hash = row["record_hash"]
            return {"valid": True, "records": len(rows), "head": previous_hash}

        return await asyncio.to_thread(_verify)

    # --- Checkpoints ---
    def _save_checkpoint_sync(self, incident_id: str, step: int, state: Dict[str, Any]) -> Dict[str, Any]:
        now = utc_now_iso()
        state_json = canonical_json(state)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO checkpoints(task_id, step, state_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    step = excluded.step,
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
                """,
                (incident_id, step, state_json, now, now),
            )
        return {"incident_id": incident_id, "step": step, "state": state, "updated_at": now}

    async def save_checkpoint(self, incident_id: str, step: int, state: Dict[str, Any]) -> Dict[str, Any]:
        return await asyncio.to_thread(self._save_checkpoint_sync, incident_id, step, state)

    async def get_checkpoint(self, incident_id: str) -> Optional[Dict[str, Any]]:
        def _get() -> Optional[Dict[str, Any]]:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM checkpoints WHERE task_id = ?", (incident_id,)).fetchone()
            if not row:
                return None
            return {
                "incident_id": row["task_id"],
                "step": row["step"],
                "state": json.loads(row["state_json"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

        return await asyncio.to_thread(_get)

    async def clone_checkpoint(self, source_incident_id: str, target_incident_id: str) -> Optional[Dict[str, Any]]:
        ckpt = await self.get_checkpoint(source_incident_id)
        if not ckpt:
            return None
        state = dict(ckpt["state"])
        state["recovered_from_id"] = source_incident_id
        return await self.save_checkpoint(target_incident_id, ckpt["step"], state)

    # --- Evidences ---
    def _record_evidence_sync(
        self,
        evidence_id: str,
        incident_id: str,
        tenant_id: str,
        step: int,
        source_type: str,
        source_ref: str,
        summary: str,
        payload: Dict[str, Any],
        content_sha256: str,
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO evidences(
                    id, task_id, tenant_id, step, source_type, source_ref,
                    summary, payload_json, content_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    evidence_id,
                    incident_id,
                    tenant_id,
                    step,
                    source_type,
                    source_ref,
                    summary,
                    canonical_json(payload),
                    content_sha256,
                    now,
                ),
            )
        return {
            "id": evidence_id,
            "incident_id": incident_id,
            "tenant_id": tenant_id,
            "step": step,
            "source_type": source_type,
            "source_ref": source_ref,
            "summary": summary,
            "payload": payload,
            "content_sha256": content_sha256,
            "created_at": now,
        }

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
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(
            self._record_evidence_sync,
            evidence_id,
            incident_id,
            tenant_id,
            step,
            source_type,
            source_ref,
            summary,
            payload,
            content_sha256,
        )

    async def list_evidences(self, incident_id: str) -> List[Dict[str, Any]]:
        def _list() -> List[Dict[str, Any]]:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM evidences WHERE task_id = ? ORDER BY step ASC, created_at ASC", (incident_id,)
                ).fetchall()
            out = []
            for row in rows:
                item = dict(row)
                item["incident_id"] = item.pop("task_id")
                item["payload"] = json.loads(item.pop("payload_json", "{}") or "{}")
                out.append(item)
            return out

        return await asyncio.to_thread(_list)

    async def get_evidence(self, evidence_id: str, incident_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        def _get() -> Optional[Dict[str, Any]]:
            with self._connect() as conn:
                if incident_id:
                    row = conn.execute(
                        "SELECT * FROM evidences WHERE id = ? AND task_id = ?", (evidence_id, incident_id)
                    ).fetchone()
                else:
                    row = conn.execute("SELECT * FROM evidences WHERE id = ?", (evidence_id,)).fetchone()
            if not row:
                return None
            item = dict(row)
            item["incident_id"] = item.pop("task_id")
            item["payload"] = json.loads(item.pop("payload_json", "{}") or "{}")
            return item

        return await asyncio.to_thread(_get)

    # --- Approvals & Permission Rules ---
    @staticmethod
    def _row_to_approval(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        item = dict(row)
        item["incident_id"] = item.pop("task_id")
        item["arguments"] = json.loads(item.pop("arguments_json", "{}") or "{}")
        return item

    def _create_approval_sync(
        self,
        incident_id: str,
        tenant_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        arguments_hmac: str,
        reason: str,
        step: int,
    ) -> Dict[str, Any]:
        aid = str(uuid.uuid4())
        now = utc_now_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO approvals(
                    id, task_id, tenant_id, tool_name, arguments_json, arguments_hmac,
                    request_reason, step, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (aid, incident_id, tenant_id, tool_name, canonical_json(arguments), arguments_hmac, reason, step, now),
            )
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (aid,)).fetchone()
        return self._row_to_approval(row)  # type: ignore[return-value]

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
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(
            self._create_approval_sync, incident_id, tenant_id, tool_name, arguments, arguments_hmac, reason, step
        )

    async def get_approval(self, approval_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        def _get() -> Optional[Dict[str, Any]]:
            with self._connect() as conn:
                if tenant_id is not None:
                    row = conn.execute(
                        "SELECT * FROM approvals WHERE id = ? AND tenant_id = ?", (approval_id, tenant_id)
                    ).fetchone()
                else:
                    row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
                return self._row_to_approval(row)

        return await asyncio.to_thread(_get)

    async def get_latest_approval_for_tool(
        self, incident_id: str, tool_name: str, arguments_hmac: str
    ) -> Optional[Dict[str, Any]]:
        def _get() -> Optional[Dict[str, Any]]:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT * FROM approvals
                    WHERE task_id = ? AND tool_name = ? AND arguments_hmac = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (incident_id, tool_name, arguments_hmac),
                ).fetchone()
                return self._row_to_approval(row)

        return await asyncio.to_thread(_get)

    async def list_approvals(
        self, *, tenant_id: Optional[str] = None, status: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        def _list() -> List[Dict[str, Any]]:
            clauses: List[str] = []
            args: List[Any] = []
            if tenant_id is not None:
                clauses.append("tenant_id = ?")
                args.append(tenant_id)
            if status is not None:
                clauses.append("status = ?")
                args.append(status)
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            args.append(max(1, min(limit, 200)))
            with self._connect() as conn:
                rows = conn.execute(
                    f"SELECT * FROM approvals{where} ORDER BY created_at DESC LIMIT ?", tuple(args)
                ).fetchall()
            return [self._row_to_approval(r) for r in rows if r is not None]  # type: ignore[misc]

        return await asyncio.to_thread(_list)

    def _decide_approval_sync(
        self, approval_id: str, decision: str, reason: str, decided_by: str
    ) -> Optional[Dict[str, Any]]:
        now = utc_now_iso()
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE approvals
                SET status = ?, reason = ?, decided_by = ?, decided_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (decision, reason, decided_by, now, approval_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
            return self._row_to_approval(row)

    async def decide_approval(
        self, approval_id: str, decision: str, reason: str, decided_by: str
    ) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self._decide_approval_sync, approval_id, decision, reason, decided_by)

    def _add_permission_rule_sync(
        self,
        tenant_id: str,
        scope: str,
        scope_id: str,
        tool_name: str,
        arguments_hmac: str,
        effect: str,
        created_by: str,
    ) -> Dict[str, Any]:
        rid = str(uuid.uuid4())
        now = utc_now_iso()
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO permission_rules(
                    id, tenant_id, scope, scope_id, tool_name, arguments_hmac, effect, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (rid, tenant_id, scope, scope_id, tool_name, arguments_hmac, effect, created_by, now),
            )
        return {
            "id": rid,
            "tenant_id": tenant_id,
            "scope": scope,
            "scope_id": scope_id,
            "tool_name": tool_name,
            "arguments_hmac": arguments_hmac,
            "effect": effect,
            "created_by": created_by,
            "created_at": now,
        }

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
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(
            self._add_permission_rule_sync,
            tenant_id,
            scope,
            scope_id,
            tool_name,
            arguments_hmac,
            effect,
            created_by,
        )

    async def evaluate_permission_rule(
        self, *, tenant_id: str, incident_id: str, tool_name: str, arguments_hmac: str
    ) -> Optional[str]:
        def _eval() -> Optional[str]:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT scope, scope_id, effect, created_at FROM permission_rules
                    WHERE tenant_id = ? AND tool_name = ? AND arguments_hmac = ?
                    ORDER BY created_at DESC
                    """,
                    (tenant_id, tool_name, arguments_hmac),
                ).fetchall()
            best: Optional[Tuple[int, str, str]] = None
            for row in rows:
                scope = row["scope"]
                if scope == "incident" and row["scope_id"] != incident_id:
                    continue
                if scope == "tenant" and row["scope_id"] != tenant_id:
                    continue
                priority = 2 if scope == "incident" else 1
                candidate = (priority, row["created_at"], row["effect"])
                if best is None or candidate[:2] > best[:2]:
                    best = candidate
            return best[2] if best else None

        return await asyncio.to_thread(_eval)

    # --- Idempotency ---
    async def get_idempotency_key(self, tenant_id: str, user_id: str, key: str) -> Optional[Dict[str, Any]]:
        def _get() -> Optional[Dict[str, Any]]:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT * FROM idempotency_keys
                    WHERE tenant_id = ? AND user_id = ? AND idem_key = ?
                    """,
                    (tenant_id, user_id, key),
                ).fetchone()
            if not row:
                return None
            return {
                "request_hash": row["request_hash"],
                "status_code": row["status_code"],
                "response_body": json.loads(row["response_json"]),
            }

        return await asyncio.to_thread(_get)

    def _save_idem_sync(
        self,
        tenant_id: str,
        user_id: str,
        key: str,
        request_hash: str,
        status_code: int,
        response_body: Dict[str, Any],
    ) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO idempotency_keys(
                    tenant_id, user_id, idem_key, request_hash, status_code, response_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (tenant_id, user_id, key, request_hash, status_code, canonical_json(response_body), utc_now_iso()),
            )

    async def save_idempotency_key(
        self,
        *,
        tenant_id: str,
        user_id: str,
        key: str,
        request_hash: str,
        status_code: int,
        response_body: Dict[str, Any],
    ) -> None:
        await asyncio.to_thread(self._save_idem_sync, tenant_id, user_id, key, request_hash, status_code, response_body)

    async def get_stats(self, tenant_id: Optional[str] = None) -> Dict[str, Any]:
        def _stats() -> Dict[str, Any]:
            with self._connect() as conn:
                if tenant_id is not None:
                    status_rows = conn.execute(
                        "SELECT status, COUNT(*) AS count FROM tasks WHERE tenant_id = ? GROUP BY status",
                        (tenant_id,),
                    ).fetchall()
                    pending = conn.execute(
                        "SELECT COUNT(*) AS count FROM approvals WHERE tenant_id = ? AND status = 'pending'",
                        (tenant_id,),
                    ).fetchone()["count"]
                else:
                    status_rows = conn.execute(
                        "SELECT status, COUNT(*) AS count FROM tasks GROUP BY status"
                    ).fetchall()
                    pending = conn.execute(
                        "SELECT COUNT(*) AS count FROM approvals WHERE status = 'pending'"
                    ).fetchone()["count"]
            return {
                "tasks": {row["status"]: row["count"] for row in status_rows},
                "pending_approvals": pending,
            }

        return await asyncio.to_thread(_stats)
