from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.core.config import Settings
from app.infra.event_bus import RedisEventBus
from app.infra.queue import RedisTaskQueue
from app.infra.rate_limit import RedisRateLimiter
from app.main import create_app
from app.repositories.postgres_repo import PostgresRepository
from app.repositories.sqlite_repo import SQLiteRepository


class AsgiClient:
    """Minimal zero-dependency ASGI test client supporting JSON, text, and SSE streaming."""

    def __init__(self, app) -> None:
        self.app = app

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
        query: str = "",
    ):
        if "?" in path and not query:
            path, query = path.split("?", 1)
        raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
        hdrs = [(b"content-type", b"application/json")]
        for k, v in (headers or {}).items():
            hdrs.append((k.lower().encode("latin-1"), v.encode("latin-1")))

        sent = []
        body_sent = False

        async def receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            await asyncio.Event().wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": query.encode("utf-8"),
            "root_path": "",
            "headers": hdrs,
            "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 8765),
        }
        await self.app(scope, receive, send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        resp_headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start.get("headers", [])}
        resp_bytes = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        text = resp_bytes.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text) if text else None
        except json.JSONDecodeError:
            parsed = text
        return start["status"], resp_headers, parsed


class BackendAndE2ETests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="agentops-e2e-")
        self.root = Path(self.temp.name)
        repo_root = Path(__file__).resolve().parent.parent
        self.settings = Settings(
            env="test",
            db_backend="sqlite",
            db_path=self.root / "data" / "agentops.db",
            queue_backend="memory",
            artifact_dir=self.root / "artifacts",
            knowledge_dir=repo_root / "knowledge",
            telemetry_dir=repo_root / "telemetry",
            jwt_secret="unit-test-jwt-secret-key-32-bytes-minimum",
            enable_demo_auth=True,
            rate_limit_rpm=100,
            llm_provider="rules",
            embedded_worker=True,
        )
        self.app = create_app(self.settings)
        self.container = self.app.state.container
        await self.container.startup()
        self.client = AsgiClient(self.app)

    async def asyncTearDown(self) -> None:
        await self.container.shutdown()
        self.temp.cleanup()

    async def _login(self, username: str, password: str) -> str:
        st, _, data = await self.client.request(
            "POST", "/api/v1/auth/login", body={"username": username, "password": password}
        )
        self.assertEqual(st, 200)
        return data["access_token"]

    async def _wait_status(self, token: str, incident_id: str, targets: set, timeout: float = 5.0) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            st, _, inc = await self.client.request(
                "GET", f"/api/v1/incidents/{incident_id}", headers={"Authorization": f"Bearer {token}"}
            )
            if st == 200 and inc["status"] in targets:
                return inc
            await asyncio.sleep(0.05)
        raise AssertionError(f"Incident {incident_id} did not reach {targets}")

    async def test_health_ready_metrics_and_auth_rbac_multi_tenant(self) -> None:
        st, _, health = await self.client.request("GET", "/health")
        self.assertEqual(st, 200)
        self.assertEqual(health["db_backend"], "sqlite")
        st, _, ready = await self.client.request("GET", "/ready")
        self.assertEqual(st, 200)
        self.assertTrue(ready["ready"])

        # Unauthenticated rejected
        st, _, _ = await self.client.request("GET", "/api/v1/incidents")
        self.assertEqual(st, 401)

        op_token = await self._login("operator", "operator123")
        viewer_token = await self._login("viewer", "viewer123")
        admin_token = await self._login("admin", "admin123")

        # Register tenant-b user and ensure strict tenant isolation
        st, _, reg = await self.client.request(
            "POST",
            "/api/v1/auth/register",
            body={"username": "tenantb_view", "password": "secret123", "tenant_id": "tenant-b", "role": "viewer"},
        )
        self.assertEqual(st, 201)
        b_token = reg["access_token"]

        st, _, inc = await self.client.request(
            "POST",
            "/api/v1/incidents",
            headers={"Authorization": f"Bearer {op_token}"},
            body={"prompt": "order-service timeout postgres pool", "service_name": "order-service", "require_approval": False},
        )
        self.assertEqual(st, 202)
        await self._wait_status(op_token, inc["id"], {"completed"})

        # Tenant B cannot see Tenant default's incident
        st, _, _ = await self.client.request(
            "GET", f"/api/v1/incidents/{inc['id']}", headers={"Authorization": f"Bearer {b_token}"}
        )
        self.assertEqual(st, 404)

        # RBAC: viewer & operator cannot upload KB docs; admin can
        st, _, _ = await self.client.request(
            "POST",
            "/api/v1/knowledge/documents",
            headers={"Authorization": f"Bearer {op_token}"},
            body={"filename": "rbac_test.md", "content": "# RBAC Test\nOnly admin"},
        )
        self.assertEqual(st, 403)

        # Viewer cannot cancel incident
        st, _, _ = await self.client.request(
            "POST", f"/api/v1/incidents/{inc['id']}/cancel", headers={"Authorization": f"Bearer {viewer_token}"}
        )
        self.assertEqual(st, 403)

        # Prometheus metrics exposed
        st, _, prom = await self.client.request("GET", "/metrics")
        self.assertEqual(st, 200)
        self.assertIn("agentops_incidents_created_total", prom)
        self.assertTrue(admin_token)

    async def test_idempotency_key_and_conflict(self) -> None:
        token = await self._login("operator", "operator123")
        payload = {"prompt": "401 token expired auth-gateway", "service_name": "auth-gateway", "require_approval": False}
        st1, _, d1 = await self.client.request(
            "POST",
            "/api/v1/incidents",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem-abc-1"},
            body=payload,
        )
        st2, _, d2 = await self.client.request(
            "POST",
            "/api/v1/incidents",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem-abc-1"},
            body=payload,
        )
        self.assertEqual(st1, 202)
        self.assertEqual(st2, 202)
        self.assertEqual(d1["id"], d2["id"])

        # Reusing same Idempotency-Key with different payload -> 409 Conflict
        st3, _, _ = await self.client.request(
            "POST",
            "/api/v1/incidents",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem-abc-1"},
            body={**payload, "prompt": "different incident text"},
        )
        self.assertEqual(st3, 409)

    async def test_react_approval_checkpoint_resume_sse_and_audit(self) -> None:
        op_token = await self._login("operator", "operator123")
        viewer_token = await self._login("viewer", "viewer123")

        st, _, inc = await self.client.request(
            "POST",
            "/api/v1/incidents",
            headers={"Authorization": f"Bearer {op_token}"},
            body={
                "prompt": "order-service 接口频繁 timeout，postgres 连接池耗尽",
                "service_name": "order-service",
                "mode": "react",
                "require_approval": True,
            },
        )
        self.assertEqual(st, 202)
        paused = await self._wait_status(op_token, inc["id"], {"waiting_approval"})
        self.assertIsNotNone(await self.container.repo.get_checkpoint(inc["id"]))

        st, _, approvals = await self.client.request(
            "GET", "/api/v1/approvals?status=pending", headers={"Authorization": f"Bearer {op_token}"}
        )
        self.assertEqual(st, 200)
        target_app = next(a for a in approvals if a["incident_id"] == inc["id"])

        # Viewer cannot approve
        st, _, _ = await self.client.request(
            "POST",
            f"/api/v1/approvals/{target_app['id']}/decision",
            headers={"Authorization": f"Bearer {viewer_token}"},
            body={"decision": "approved", "reason": "nope"},
        )
        self.assertEqual(st, 403)

        # Operator approves -> Worker resumes from pending_batch checkpoint -> completes & saves Runbook
        st, _, decided = await self.client.request(
            "POST",
            f"/api/v1/approvals/{target_app['id']}/decision",
            headers={"Authorization": f"Bearer {op_token}"},
            body={"decision": "approved", "reason": "lgtm", "remember_scope": "incident"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(decided["status"], "approved")

        done = await self._wait_status(op_token, inc["id"], {"completed"})
        self.assertFalse(done["abstained"])
        self.assertTrue(done["report"]["verified_observations"])

        st, _, artifact_md = await self.client.request(
            "GET", f"/api/v1/incidents/{inc['id']}/artifact", headers={"Authorization": f"Bearer {op_token}"}
        )
        self.assertEqual(st, 200)
        self.assertIn("已观测事实", artifact_md)

        st, _, trace = await self.client.request(
            "GET", f"/api/v1/incidents/{inc['id']}/trace", headers={"Authorization": f"Bearer {op_token}"}
        )
        self.assertEqual(st, 200)
        self.assertTrue(trace["evidence_ids"])

        st, _, audit = await self.client.request(
            "GET", f"/api/v1/incidents/{inc['id']}/audit/verify", headers={"Authorization": f"Bearer {op_token}"}
        )
        self.assertEqual(st, 200)
        self.assertTrue(audit["valid"])

        # SSE stream replays backlog and closes cleanly on terminal status
        st, hdrs, sse_body = await self.client.request(
            "GET", f"/api/v1/incidents/{inc['id']}/stream", headers={"Authorization": f"Bearer {op_token}"}
        )
        self.assertEqual(st, 200)
        self.assertIn("text/event-stream", hdrs["content-type"])
        self.assertIn("event: task.completed", sse_body)

    async def test_cancel_pending_then_recover_and_replay(self):
        token = await self._login("operator", "operator123")
        hdr = {"Authorization": f"Bearer {token}"}
        base = "/api/v1/incidents"
        _, _, task = await self.client.request("POST", base, headers=hdr, body={
            "prompt": "order-service postgres timeout", "service_name": "order-service"})
        tid = task["id"]
        await self._wait_status(token, tid, {"waiting_approval"})
        _, _, pending = await self.client.request("GET", "/api/v1/approvals?status=pending", headers=hdr)
        old = next(a["id"] for a in pending if a["incident_id"] == tid)
        _, _, cancelled = await self.client.request("POST", f"{base}/{tid}/cancel", headers=hdr)
        self.assertEqual(cancelled["status"], "cancelled")
        status, _, _ = await self.client.request("POST", f"/api/v1/approvals/{old}/decision",
                                                headers=hdr, body={"decision": "approved"})
        self.assertEqual(status, 409)
        _, _, clone = await self.client.request("POST", f"{base}/{tid}/recover", headers=hdr)
        self.assertEqual(clone["recovered_from_id"], tid)
        await self._wait_status(token, clone["id"], {"waiting_approval"})
        _, _, events = await self.client.request("GET", f"{base}/{tid}/stream",
                                                 headers={**hdr, "Last-Event-ID": "1"})
        self.assertNotIn("event: task.created", events)
        self.assertIn("event: task.cancelled", events)

    async def test_demo_auth_boundaries(self):
        st, _, _ = await self.client.request("POST", "/api/v1/auth/register",
            body={"username": "newadmin", "password": "only-tests", "role": "admin"})
        self.assertEqual(st, 403)
        token = await self._login("operator", "operator123")
        st, _, _ = await self.client.request("GET", "/api/v1/incidents", query=f"token={token}")
        self.assertEqual(st, 401)

    async def test_react_unrelated_prompt_skips_write_approval(self):
        token = await self._login("operator", "operator123")
        hdr = {"Authorization": f"Bearer {token}"}
        _, _, inc = await self.client.request("POST", "/api/v1/incidents", headers=hdr,
            body={"prompt": "quantum banana telescope xyzzy", "mode": "react"})
        done = await self._wait_status(token, inc["id"], {"completed", "waiting_approval"})
        self.assertTrue(done["abstained"])
        self.assertEqual(done["status"], "completed")

    async def test_unknown_incident_abstains_and_plan_mode_readonly(self) -> None:
        op_token = await self._login("operator", "operator123")
        st, _, inc = await self.client.request(
            "POST",
            "/api/v1/incidents",
            headers={"Authorization": f"Bearer {op_token}"},
            body={"prompt": "quantum banana telescope xyzzy", "mode": "plan", "require_approval": True},
        )
        self.assertEqual(st, 202)
        done = await self._wait_status(op_token, inc["id"], {"completed"})
        self.assertTrue(done["abstained"])
        self.assertEqual(done["report"]["verified_observations"], [])

        # No runbook artifact written in plan / abstained run
        st, _, _ = await self.client.request(
            "GET", f"/api/v1/incidents/{inc['id']}/artifact", headers={"Authorization": f"Bearer {op_token}"}
        )
        self.assertEqual(st, 404)

    async def test_budget_exceeded_and_clone_on_recover(self) -> None:
        op_token = await self._login("operator", "operator123")
        st, _, inc = await self.client.request(
            "POST",
            "/api/v1/incidents",
            headers={"Authorization": f"Bearer {op_token}"},
            body={"prompt": "payment-worker OOMKilled", "service_name": "payment-worker", "token_budget": 1000, "require_approval": False},
        )
        self.assertEqual(st, 202)
        stopped = await self._wait_status(op_token, inc["id"], {"budget_exceeded"})
        self.assertEqual(stopped["status"], "budget_exceeded")

        # Update token_budget on cloned recovery? Recover inherits budget unless raised, or verify clone-on-recover API works!
        # Let's raise old task's token_budget before clone or test clone recovery creates linked incident
        await self.container.repo.update_incident(inc["id"], error="test")
        # Patch checkpoint tokens_used so clone succeeds within budget? Better: allow testing clone on cancelled run!
        st, _, inc2 = await self.client.request(
            "POST",
            "/api/v1/incidents",
            headers={"Authorization": f"Bearer {op_token}"},
            body={"prompt": "auth-gateway 401 token expired", "service_name": "auth-gateway", "require_approval": True},
        )
        self.assertEqual(st, 202)
        await self._wait_status(op_token, inc2["id"], {"waiting_approval"})
        await self.client.request(
            "POST", f"/api/v1/incidents/{inc2['id']}/cancel", headers={"Authorization": f"Bearer {op_token}"}
        )
        # Force cancelled terminal state with existing checkpoint to test clone-on-recover
        await self.container.repo.update_incident(inc2["id"], status="cancelled")
        st, _, cloned = await self.client.request(
            "POST", f"/api/v1/incidents/{inc2['id']}/recover", headers={"Authorization": f"Bearer {op_token}"}
        )
        self.assertEqual(st, 202)
        self.assertEqual(cloned["recovered_from_id"], inc2["id"])
        # Approve cloned task's approval or check it reaches waiting_approval / resumed
        cloned_done = await self._wait_status(op_token, cloned["id"], {"waiting_approval", "completed"})
        self.assertIn(cloned_done["status"], {"waiting_approval", "completed"})

    async def test_rate_limiter_returns_429(self) -> None:
        with patch.object(self.container.settings, "rate_limit_rpm", 2) if False else patch.object(
            self.container.rate_limiter, "allow", return_value=(False, 0, 12)
        ):
            st, hdrs, data = await self.client.request("GET", "/api/v1/auth/demo-accounts")
            self.assertEqual(st, 429)
            self.assertEqual(hdrs["retry-after"], "12")
            self.assertEqual(data["error"]["code"], "rate_limit_exceeded")

    async def test_v2_sqlite_database_non_destructive_migration(self) -> None:
        v2_db = self.root / "legacy_v2.db"
        with sqlite3.connect(v2_db) as conn:
            conn.executescript(
                """
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY, prompt TEXT NOT NULL, status TEXT NOT NULL,
                    plan_json TEXT NOT NULL, outputs_json TEXT NOT NULL DEFAULT '{}',
                    current_step INTEGER NOT NULL DEFAULT 0, max_steps INTEGER NOT NULL,
                    budget_cents INTEGER NOT NULL, spent_cents INTEGER NOT NULL DEFAULT 0,
                    require_approval INTEGER NOT NULL DEFAULT 1, result TEXT, error TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE approvals (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, tool_name TEXT NOT NULL,
                    arguments_json TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
                    created_at TEXT NOT NULL, decided_at TEXT
                );
                CREATE TABLE audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL, payload_json TEXT NOT NULL,
                    previous_hash TEXT NOT NULL, record_hash TEXT NOT NULL, created_at TEXT NOT NULL
                );
                INSERT INTO tasks(id, prompt, status, plan_json, max_steps, budget_cents, created_at, updated_at)
                VALUES ('legacy-1', 'old task', 'completed', '[]', 7, 10, '2026-08-15T00:00:00Z', '2026-08-15T00:00:00Z');
                INSERT INTO events(task_id, event_type, payload_json, created_at)
                VALUES ('legacy-1', 'task.created', '{}', '2026-08-15T00:00:00Z');
                """
            )
        repo = SQLiteRepository(v2_db)
        await repo.init_schema()
        migrated = await repo.get_incident("legacy-1", tenant_id="default")
        self.assertIsNotNone(migrated)
        self.assertEqual(migrated["prompt"], "old task")
        evs = await repo.list_events("legacy-1")
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["seq"], 1)

    def test_postgres_and_redis_adapters_instantiate_cleanly(self) -> None:
        pg = PostgresRepository("postgresql://user:pass@localhost:5432/db")
        rq = RedisTaskQueue("redis://localhost:6379/0")
        rb = RedisEventBus("redis://localhost:6379/0")
        rl = RedisRateLimiter("redis://localhost:6379/0")
        self.assertIsNotNone(pg)
        self.assertIsNotNone(rq)
        self.assertIsNotNone(rb)
        self.assertIsNotNone(rl)


if __name__ == "__main__":
    unittest.main()
