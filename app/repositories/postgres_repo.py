from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple
import uuid

from app.core.security import canonical_json
from app.repositories.base import IncidentRepository, utc_now_iso


PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    role TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    prompt TEXT NOT NULL,
    service_name TEXT,
    mode TEXT NOT NULL DEFAULT 'react',
    status TEXT NOT NULL,
    plan_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    outputs_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    current_step INTEGER NOT NULL DEFAULT 0,
    max_steps INTEGER NOT NULL DEFAULT 8,
    budget_cents INTEGER NOT NULL DEFAULT 40000,
    spent_cents INTEGER NOT NULL DEFAULT 0,
    token_budget INTEGER NOT NULL DEFAULT 40000,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    require_approval BOOLEAN NOT NULL DEFAULT TRUE,
    result TEXT,
    error TEXT,
    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    abstained BOOLEAN NOT NULL DEFAULT FALSE,
    report_json JSONB,
    recovered_from_id TEXT,
    stop_reason TEXT,
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id BIGSERIAL PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    step INTEGER,
    trace_id TEXT,
    event_type TEXT NOT NULL,
    payload_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    arguments_json JSONB NOT NULL,
    arguments_hmac TEXT NOT NULL,
    request_reason TEXT NOT NULL DEFAULT '',
    step INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    reason TEXT,
    decided_by TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    decided_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS audit_log (
    id BIGSERIAL PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    previous_hash TEXT NOT NULL,
    record_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    step INTEGER NOT NULL,
    state_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS evidences (
    id TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL,
    step INTEGER NOT NULL,
    source_type TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    summary TEXT NOT NULL,
    payload_json JSONB NOT NULL,
    content_sha256 TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (task_id, id)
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
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    idem_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, user_id, idem_key)
);

CREATE INDEX IF NOT EXISTS idx_pg_tasks_tenant_created ON tasks(tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pg_tasks_status_lease ON tasks(status, lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_pg_events_task_seq ON events(task_id, seq);
CREATE INDEX IF NOT EXISTS idx_pg_evidences_task ON evidences(task_id, step);
CREATE INDEX IF NOT EXISTS idx_pg_approvals_tenant_status ON approvals(tenant_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pg_perm_rules_lookup ON permission_rules(tenant_id, tool_name, arguments_hmac);
CREATE INDEX IF NOT EXISTS idx_pg_audit_task ON audit_log(task_id, id);
"""


class PostgresRepository(IncidentRepository):
    """Async PostgreSQL repository (psycopg3 + AsyncConnectionPool) for distributed API + Worker."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self._pool: Any = None

    async def _ensure_pool(self) -> Any:
        if self._pool is None:
            try:
                from psycopg.rows import dict_row
                from psycopg_pool import AsyncConnectionPool
            except ImportError as exc:
                raise RuntimeError(
                    "PostgreSQL backend requires psycopg[binary] and psycopg_pool installed"
                ) from exc
            self._pool = AsyncConnectionPool(
                self.database_url,
                min_size=2,
                max_size=12,
                kwargs={"row_factory": dict_row},
                open=False,
            )
            await self._pool.open()
        return self._pool

    async def init_schema(self) -> None:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            for stmt in PG_SCHEMA.strip().split(";\n\n"):
                sql = stmt.strip()
                if sql:
                    await conn.execute(sql)
            await conn.commit()

    async def ping(self) -> bool:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            row = await (await conn.execute("SELECT 1 AS ok")).fetchone()
            return bool(row and row["ok"] == 1)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @staticmethod
    def _normalize_incident(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        item = dict(row)
        item["plan"] = item.pop("plan_json", []) or []
        item["outputs"] = item.pop("outputs_json", {}) or {}
        item["report"] = item.pop("report_json", None)
        for key in ("created_at", "updated_at", "lease_expires_at"):
            if isinstance(item.get(key), datetime):
                item[key] = item[key].isoformat()
        return item

    @staticmethod
    def _normalize_approval(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        item = dict(row)
        item["incident_id"] = item.pop("task_id")
        item["arguments"] = item.pop("arguments_json", {}) or {}
        for key in ("created_at", "decided_at"):
            if isinstance(item.get(key), datetime):
                item[key] = item[key].isoformat()
        return item

    async def create_user(self, *, username: str, password_hash: str, tenant_id: str, role: str) -> Dict[str, Any]:
        pool = await self._ensure_pool()
        uid = str(uuid.uuid4())
        now_dt = datetime.now(timezone.utc)
        async with pool.connection() as conn:
            await conn.execute(
                "INSERT INTO users(id, username, password_hash, tenant_id, role, created_at) VALUES (%s, %s, %s, %s, %s, %s)",
                (uid, username, password_hash, tenant_id, role, now_dt),
            )
            await conn.commit()
        return {"id": uid, "username": username, "tenant_id": tenant_id, "role": role, "created_at": now_dt.isoformat()}

    async def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            row = await (await conn.execute("SELECT * FROM users WHERE username = %s", (username,))).fetchone()
        if not row:
            return None
        if isinstance(row.get("created_at"), datetime):
            row["created_at"] = row["created_at"].isoformat()
        return row

    async def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            row = await (await conn.execute("SELECT * FROM users WHERE id = %s", (user_id,))).fetchone()
        if not row:
            return None
        if isinstance(row.get("created_at"), datetime):
            row["created_at"] = row["created_at"].isoformat()
        return row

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
        pool = await self._ensure_pool()
        inc_id = str(uuid.uuid4())
        now_dt = datetime.now(timezone.utc)
        async with pool.connection() as conn:
            row = await (
                await conn.execute(
                    """
                    INSERT INTO tasks (
                        id, tenant_id, owner_id, trace_id, prompt, service_name, mode,
                        status, max_steps, budget_cents, token_budget, require_approval,
                        recovered_from_id, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'queued', %s, %s, %s, %s, %s, %s, %s)
                    RETURNING *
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
                        require_approval,
                        recovered_from_id,
                        now_dt,
                        now_dt,
                    ),
                )
            ).fetchone()
            await conn.commit()
        return self._normalize_incident(row)  # type: ignore[return-value]

    async def get_incident(self, incident_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            if tenant_id is not None:
                row = await (
                    await conn.execute("SELECT * FROM tasks WHERE id = %s AND tenant_id = %s", (incident_id, tenant_id))
                ).fetchone()
            else:
                row = await (await conn.execute("SELECT * FROM tasks WHERE id = %s", (incident_id,))).fetchone()
        return self._normalize_incident(row)

    async def list_incidents(
        self, *, tenant_id: Optional[str] = None, status: Optional[str] = None, limit: int = 50
    ) -> List[Dict[str, Any]]:
        pool = await self._ensure_pool()
        clauses: List[str] = []
        args: List[Any] = []
        if tenant_id is not None:
            clauses.append("tenant_id = %s")
            args.append(tenant_id)
        if status is not None:
            clauses.append("status = %s")
            args.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(max(1, min(limit, 200)))
        async with pool.connection() as conn:
            rows = await (await conn.execute(f"SELECT * FROM tasks{where} ORDER BY created_at DESC LIMIT %s", tuple(args))).fetchall()
        return [self._normalize_incident(r) for r in rows if r]  # type: ignore[misc]

    async def update_incident(self, incident_id: str, **changes: Any) -> None:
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
        data["updated_at"] = datetime.now(timezone.utc)
        cols = list(data.keys())
        assignments = ", ".join(f"{col} = %s" for col in cols)
        values = [data[col] for col in cols] + [incident_id]
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            await conn.execute(f"UPDATE tasks SET {assignments} WHERE id = %s", tuple(values))
            await conn.commit()

    async def cancel_waiting(self, incident_id: str) -> bool:
        pool = await self._ensure_pool()
        async with pool.connection() as conn, conn.transaction():
            won = await conn.execute(
                """UPDATE approvals SET status='cancelled'
                   WHERE task_id=%s AND status='pending' AND EXISTS
                   (SELECT 1 FROM tasks WHERE id=%s AND status='waiting_approval')""",
                (incident_id, incident_id),
            )
            if not won.rowcount:
                return False
            await conn.execute(
                """UPDATE tasks SET status='cancelled', cancel_requested=TRUE,
                   stop_reason='cancelled', updated_at=NOW() WHERE id=%s""",
                (incident_id,),
            )
            return True

    async def claim_incident_lease(self, incident_id: str, worker_id: str, lease_seconds: int) -> bool:
        now_dt = datetime.now(timezone.utc)
        expires_dt = now_dt + timedelta(seconds=lease_seconds)
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE tasks
                SET status = 'running', lease_owner = %s, lease_expires_at = %s, updated_at = %s
                WHERE id = %s
                  AND (
                    status = 'queued'
                    OR (status = 'running' AND (lease_expires_at IS NULL OR lease_expires_at < %s OR lease_owner = %s))
                  )
                """,
                (worker_id, expires_dt, now_dt, incident_id, now_dt, worker_id),
            )
            await conn.commit()
            return cur.rowcount == 1

    async def renew_incident_lease(self, incident_id: str, worker_id: str, lease_seconds: int) -> bool:
        now_dt = datetime.now(timezone.utc)
        expires_dt = now_dt + timedelta(seconds=lease_seconds)
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE tasks SET lease_expires_at = %s, updated_at = %s
                WHERE id = %s AND status = 'running' AND lease_owner = %s
                """,
                (expires_dt, now_dt, incident_id, worker_id),
            )
            await conn.commit()
            return cur.rowcount == 1

    async def release_incident_lease(self, incident_id: str, worker_id: str) -> None:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            await conn.execute(
                """
                UPDATE tasks SET lease_owner = NULL, lease_expires_at = NULL, updated_at = %s
                WHERE id = %s AND lease_owner = %s
                """,
                (datetime.now(timezone.utc), incident_id, worker_id),
            )
            await conn.commit()

    async def reclaim_expired_leases(self, limit: int = 50) -> List[str]:
        now_dt = datetime.now(timezone.utc)
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            async with conn.transaction():
                rows = await (
                    await conn.execute(
                        """
                        SELECT id FROM tasks
                        WHERE status = 'queued'
                           OR (status = 'running' AND (lease_expires_at IS NULL OR lease_expires_at < %s))
                        ORDER BY created_at ASC LIMIT %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (now_dt, limit),
                    )
                ).fetchall()
                ids = [row["id"] for row in rows]
                if ids:
                    await conn.execute(
                        """
                        UPDATE tasks SET status = 'queued', lease_owner = NULL, lease_expires_at = NULL, updated_at = %s
                        WHERE id = ANY(%s)
                        """,
                        (now_dt, ids),
                    )
                return ids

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
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        payload_json = canonical_json(payload)
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("SELECT id FROM tasks WHERE id = %s FOR UPDATE", (incident_id,))
                seq_row = await (
                    await conn.execute("SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE task_id = %s", (incident_id,))
                ).fetchone()
                next_seq = int(seq_row["max_seq"]) + 1
                ev_row = await (
                    await conn.execute(
                        """
                        INSERT INTO events(task_id, tenant_id, seq, step, trace_id, event_type, payload_json, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                        RETURNING id
                        """,
                        (incident_id, tenant_id, next_seq, step, trace_id, event_type, payload_json, now_dt),
                    )
                ).fetchone()
                audit_row = await (
                    await conn.execute(
                        "SELECT record_hash FROM audit_log WHERE task_id = %s ORDER BY id DESC LIMIT 1",
                        (incident_id,),
                    )
                ).fetchone()
                previous_hash = audit_row["record_hash"] if audit_row else "GENESIS"
                content = "|".join((incident_id, event_type, payload_json, previous_hash, now_iso))
                record_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
                await conn.execute(
                    """
                    INSERT INTO audit_log(task_id, event_type, payload_json, previous_hash, record_hash, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (incident_id, event_type, payload_json, previous_hash, record_hash, now_iso),
                )
        return {
            "id": int(ev_row["id"]),
            "incident_id": incident_id,
            "tenant_id": tenant_id,
            "seq": next_seq,
            "step": step,
            "trace_id": trace_id,
            "event_type": event_type,
            "payload": payload,
            "created_at": now_iso,
        }

    async def list_events(self, incident_id: str, after_seq: int = 0, limit: int = 500) -> List[Dict[str, Any]]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT * FROM events WHERE task_id = %s AND seq > %s ORDER BY seq ASC LIMIT %s",
                    (incident_id, after_seq, limit),
                )
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["incident_id"] = item.pop("task_id")
            item["payload"] = item.pop("payload_json", {}) or {}
            if isinstance(item.get("created_at"), datetime):
                item["created_at"] = item["created_at"].isoformat()
            out.append(item)
        return out

    async def verify_audit(self, incident_id: str) -> Dict[str, Any]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            rows = await (
                await conn.execute("SELECT * FROM audit_log WHERE task_id = %s ORDER BY id ASC", (incident_id,))
            ).fetchall()
        previous_hash = "GENESIS"
        for row in rows:
            content = "|".join((incident_id, row["event_type"], row["payload_json"], previous_hash, row["created_at"]))
            expected = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if row["previous_hash"] != previous_hash or row["record_hash"] != expected:
                return {"valid": False, "records": len(rows), "broken_at": row["id"]}
            previous_hash = row["record_hash"]
        return {"valid": True, "records": len(rows), "head": previous_hash}

    async def save_checkpoint(self, incident_id: str, step: int, state: Dict[str, Any]) -> Dict[str, Any]:
        now_dt = datetime.now(timezone.utc)
        state_json = canonical_json(state)
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO checkpoints(task_id, step, state_json, created_at, updated_at)
                VALUES (%s, %s, %s::jsonb, %s, %s)
                ON CONFLICT(task_id) DO UPDATE SET
                    step = excluded.step,
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
                """,
                (incident_id, step, state_json, now_dt, now_dt),
            )
            await conn.commit()
        return {"incident_id": incident_id, "step": step, "state": state, "updated_at": now_dt.isoformat()}

    async def get_checkpoint(self, incident_id: str) -> Optional[Dict[str, Any]]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            row = await (await conn.execute("SELECT * FROM checkpoints WHERE task_id = %s", (incident_id,))).fetchone()
        if not row:
            return None
        return {
            "incident_id": row["task_id"],
            "step": row["step"],
            "state": row["state_json"],
            "created_at": row["created_at"].isoformat() if isinstance(row["created_at"], datetime) else row["created_at"],
            "updated_at": row["updated_at"].isoformat() if isinstance(row["updated_at"], datetime) else row["updated_at"],
        }

    async def clone_checkpoint(self, source_incident_id: str, target_incident_id: str) -> Optional[Dict[str, Any]]:
        ckpt = await self.get_checkpoint(source_incident_id)
        if not ckpt:
            return None
        state = dict(ckpt["state"])
        state["recovered_from_id"] = source_incident_id
        return await self.save_checkpoint(target_incident_id, ckpt["step"], state)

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
        now_dt = datetime.now(timezone.utc)
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO evidences(
                    id, task_id, tenant_id, step, source_type, source_ref,
                    summary, payload_json, content_sha256, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                ON CONFLICT (task_id, id) DO NOTHING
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
                    now_dt,
                ),
            )
            await conn.commit()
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
            "created_at": now_dt.isoformat(),
        }

    async def list_evidences(self, incident_id: str) -> List[Dict[str, Any]]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT * FROM evidences WHERE task_id = %s ORDER BY step ASC, created_at ASC", (incident_id,)
                )
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["incident_id"] = item.pop("task_id")
            item["payload"] = item.pop("payload_json", {}) or {}
            if isinstance(item.get("created_at"), datetime):
                item["created_at"] = item["created_at"].isoformat()
            out.append(item)
        return out

    async def get_evidence(self, evidence_id: str, incident_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            if incident_id:
                row = await (
                    await conn.execute("SELECT * FROM evidences WHERE id = %s AND task_id = %s", (evidence_id, incident_id))
                ).fetchone()
            else:
                row = await (await conn.execute("SELECT * FROM evidences WHERE id = %s", (evidence_id,))).fetchone()
        if not row:
            return None
        item = dict(row)
        item["incident_id"] = item.pop("task_id")
        item["payload"] = item.pop("payload_json", {}) or {}
        if isinstance(item.get("created_at"), datetime):
            item["created_at"] = item["created_at"].isoformat()
        return item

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
        aid = str(uuid.uuid4())
        now_dt = datetime.now(timezone.utc)
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            row = await (
                await conn.execute(
                    """
                    INSERT INTO approvals(
                        id, task_id, tenant_id, tool_name, arguments_json, arguments_hmac,
                        request_reason, step, status, created_at
                    ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, 'pending', %s)
                    RETURNING *
                    """,
                    (aid, incident_id, tenant_id, tool_name, canonical_json(arguments), arguments_hmac, reason, step, now_dt),
                )
            ).fetchone()
            await conn.commit()
        return self._normalize_approval(row)  # type: ignore[return-value]

    async def get_approval(self, approval_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            if tenant_id is not None:
                row = await (
                    await conn.execute(
                        "SELECT * FROM approvals WHERE id = %s AND tenant_id = %s", (approval_id, tenant_id)
                    )
                ).fetchone()
            else:
                row = await (await conn.execute("SELECT * FROM approvals WHERE id = %s", (approval_id,))).fetchone()
        return self._normalize_approval(row)

    async def get_latest_approval_for_tool(
        self, incident_id: str, tool_name: str, arguments_hmac: str
    ) -> Optional[Dict[str, Any]]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            row = await (
                await conn.execute(
                    """
                    SELECT * FROM approvals
                    WHERE task_id = %s AND tool_name = %s AND arguments_hmac = %s
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (incident_id, tool_name, arguments_hmac),
                )
            ).fetchone()
        return self._normalize_approval(row)

    async def list_approvals(
        self, *, tenant_id: Optional[str] = None, status: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        pool = await self._ensure_pool()
        clauses: List[str] = []
        args: List[Any] = []
        if tenant_id is not None:
            clauses.append("tenant_id = %s")
            args.append(tenant_id)
        if status is not None:
            clauses.append("status = %s")
            args.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(max(1, min(limit, 200)))
        async with pool.connection() as conn:
            rows = await (
                await conn.execute(f"SELECT * FROM approvals{where} ORDER BY created_at DESC LIMIT %s", tuple(args))
            ).fetchall()
        return [self._normalize_approval(r) for r in rows if r]  # type: ignore[misc]

    async def decide_approval(
        self, approval_id: str, decision: str, reason: str, decided_by: str
    ) -> Optional[Dict[str, Any]]:
        now_dt = datetime.now(timezone.utc)
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            row = await (
                await conn.execute(
                    """
                    UPDATE approvals
                    SET status = %s, reason = %s, decided_by = %s, decided_at = %s
                    WHERE id = %s AND status = 'pending'
                    RETURNING *
                    """,
                    (decision, reason, decided_by, now_dt, approval_id),
                )
            ).fetchone()
            await conn.commit()
        return self._normalize_approval(row)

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
        rid = str(uuid.uuid4())
        now_dt = datetime.now(timezone.utc)
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO permission_rules(
                    id, tenant_id, scope, scope_id, tool_name, arguments_hmac, effect, created_by, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (rid, tenant_id, scope, scope_id, tool_name, arguments_hmac, effect, created_by, now_dt),
            )
            await conn.commit()
        return {
            "id": rid,
            "tenant_id": tenant_id,
            "scope": scope,
            "scope_id": scope_id,
            "tool_name": tool_name,
            "arguments_hmac": arguments_hmac,
            "effect": effect,
            "created_by": created_by,
            "created_at": now_dt.isoformat(),
        }

    async def evaluate_permission_rule(
        self, *, tenant_id: str, incident_id: str, tool_name: str, arguments_hmac: str
    ) -> Optional[str]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT scope, scope_id, effect, created_at FROM permission_rules
                    WHERE tenant_id = %s AND tool_name = %s AND arguments_hmac = %s
                    ORDER BY created_at DESC
                    """,
                    (tenant_id, tool_name, arguments_hmac),
                )
            ).fetchall()
        best: Optional[Tuple[int, str, str]] = None
        for row in rows:
            scope = row["scope"]
            if scope == "incident" and row["scope_id"] != incident_id:
                continue
            if scope == "tenant" and row["scope_id"] != tenant_id:
                continue
            priority = 2 if scope == "incident" else 1
            ts = row["created_at"].isoformat() if isinstance(row["created_at"], datetime) else str(row["created_at"])
            candidate = (priority, ts, row["effect"])
            if best is None or candidate[:2] > best[:2]:
                best = candidate
        return best[2] if best else None

    async def get_idempotency_key(self, tenant_id: str, user_id: str, key: str) -> Optional[Dict[str, Any]]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT * FROM idempotency_keys WHERE tenant_id = %s AND user_id = %s AND idem_key = %s",
                    (tenant_id, user_id, key),
                )
            ).fetchone()
        if not row:
            return None
        return {
            "request_hash": row["request_hash"],
            "status_code": row["status_code"],
            "response_body": row["response_json"],
        }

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
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO idempotency_keys(
                    tenant_id, user_id, idem_key, request_hash, status_code, response_json, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)
                ON CONFLICT (tenant_id, user_id, idem_key) DO NOTHING
                """,
                (tenant_id, user_id, key, request_hash, status_code, canonical_json(response_body), datetime.now(timezone.utc)),
            )
            await conn.commit()

    async def get_stats(self, tenant_id: Optional[str] = None) -> Dict[str, Any]:
        pool = await self._ensure_pool()
        async with pool.connection() as conn:
            if tenant_id is not None:
                status_rows = await (
                    await conn.execute(
                        "SELECT status, COUNT(*) AS count FROM tasks WHERE tenant_id = %s GROUP BY status",
                        (tenant_id,),
                    )
                ).fetchall()
                pending_row = await (
                    await conn.execute(
                        "SELECT COUNT(*) AS count FROM approvals WHERE tenant_id = %s AND status = 'pending'",
                        (tenant_id,),
                    )
                ).fetchone()
            else:
                status_rows = await (await conn.execute("SELECT status, COUNT(*) AS count FROM tasks GROUP BY status")).fetchall()
                pending_row = await (
                    await conn.execute("SELECT COUNT(*) AS count FROM approvals WHERE status = 'pending'")
                ).fetchone()
        return {
            "tasks": {row["status"]: int(row["count"]) for row in status_rows},
            "pending_approvals": int(pending_row["count"]) if pending_row else 0,
        }
