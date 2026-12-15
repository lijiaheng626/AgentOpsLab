"""Local, credential-free entry point. No implicit model calls, MCP or .env."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "artifacts" / "demo"


def configure(folder):
    # Only the launcher process is modified. Do this before importing app modules.
    for key in list(os.environ):
        if key.startswith("AGENTOPS_"):
            del os.environ[key]
    os.environ.update(AGENTOPS_IGNORE_DOTENV="1", AGENTOPS_LLM_PROVIDER="rules",
                      AGENTOPS_DB_PATH=str(folder / "agentops.db"),
                      AGENTOPS_ARTIFACT_DIR=str(folder / "reports"))


async def walkthrough(port):
    import aiohttp
    async with aiohttp.ClientSession(base_url=f"http://127.0.0.1:{port}",
                                     timeout=aiohttp.ClientTimeout(total=12)) as client:
        async def request(method, route, expected=200, **kwargs):
            async with client.request(method, route, **kwargs) as response:
                if response.status != expected:
                    raise RuntimeError(f"{method} {route}: {response.status} != {expected}")
                if response.content_type == "application/json":
                    return await response.json()
                return await response.text()

        async def wait(tid, target):
            for _ in range(100):
                task = await request("GET", f"/api/v1/incidents/{tid}")
                if task["status"] == target:
                    return task
                if task["status"] in {"failed", "cancelled", "budget_exceeded"}:
                    raise RuntimeError(f"{tid}: {task['status']} / {task.get('stop_reason')}")
                await asyncio.sleep(.08)
            raise TimeoutError(target)

        prefix = "/api/v1/incidents"
        auth = await request("POST", "/api/v1/auth/login",
                             json={"username": "operator", "password": "operator123"})
        client.headers["Authorization"] = "Bearer " + auth["access_token"]
        print("1/5  Login OK · rules / SQLite / synthetic telemetry")
        data = {"prompt": "order-service 接口 timeout，postgres 连接池耗尽，检查慢查询并生成 Runbook",
                "service_name": "order-service", "mode": "react", "require_approval": True}
        new = await request("POST", prefix, 202, json=data, headers={"Idempotency-Key": "demo-order"})
        tid = new["id"]
        path = f"{prefix}/{tid}"
        await wait(tid, "waiting_approval")
        rows = await request("GET", "/api/v1/approvals?status=pending")
        approval = next(a for a in rows if a["incident_id"] == tid)
        if approval["tool_name"] != "save_runbook":
            raise RuntimeError("Unexpected tool; refusing approval")
        await request("GET", path + "/artifact", 404)
        print("2/5  waiting_approval · no Runbook written yet")
        await request("POST", f"/api/v1/approvals/{approval['id']}/decision",
                      json={"decision": "approved", "reason": "Synthetic demo", "remember_scope": "once"})
        task = await wait(tid, "completed")
        text = await request("GET", path + "/artifact")
        trace = await request("GET", path + "/trace")
        if not trace["evidence_ids"] or task["abstained"] or "已观测事实" not in text:
            raise RuntimeError("Missing evidence or artifact")
        print("3/5  approved once → completed · evidence:", ", ".join(trace["evidence_ids"]))
        events = await request("GET", path + "/stream", headers={"Last-Event-ID": "1"})
        audit = await request("GET", path + "/audit/verify")
        if not audit["valid"] or "event: task.completed" not in events or "event: task.created" in events:
            raise RuntimeError("Audit or replay failed")
        print("4/5  audit valid · SSE replay after event 1 OK")
        unknown = await request("POST", prefix, 202,
                                json={"prompt": "quantum banana telescope xyzzy", "mode": "plan"})
        empty = await wait(unknown["id"], "completed")
        await request("GET", prefix + "/" + unknown["id"] + "/artifact", 404)
        if not empty["abstained"] or empty["report"]["verified_observations"]:
            raise RuntimeError("Negative control did not abstain")
        print("5/5  no evidence → abstained · no artifact")
        OUTPUT.mkdir(parents=True, exist_ok=True)
        (OUTPUT / "runbook.md").write_text(text, encoding="utf-8")
        (OUTPUT / "trace.json").write_text(json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8")
        print("PASS  artifacts/demo/runbook.md · artifacts/demo/trace.json")


async def run_demo():
    import uvicorn
    from app.main import app
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if serving.done():
                    await serving
                    raise RuntimeError("Server failed to start")
                await asyncio.sleep(.03)
            await walkthrough(port)
        finally:
            server.should_exit = True
            await serving


def evaluate():
    from app.evaluate_retrieval import evaluate as retrieve
    from app.benchmark_harness import run_benchmark
    report = asyncio.run(run_benchmark())
    retrieval = retrieve()
    target = ROOT / "benchmarks"
    target.mkdir(exist_ok=True)
    for name, result in [("harness", report), ("retrieval", retrieval)]:
        (target / f"{name}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("Retrieval:", retrieval["passed"], "/", retrieval["total"])
    rec = report["recovery_benchmark"]
    guards = report["guardrail_matrix_benchmark"]
    if (rec["passed"] != rec["trials"] or guards["passed"] != guards["total"]
            or retrieval["passed"] != retrieval["total"]):
        raise SystemExit("Regression failed: see benchmarks/")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["serve", "demo", "test", "eval"])
    parser.add_argument("--port", type=int, default=8765, help="local UI port for serve")
    args = parser.parse_args()
    os.chdir(ROOT)
    if args.command == "serve":
        configure(ROOT / "data" / "local")
        import uvicorn
        uvicorn.run("app.main:app", host="127.0.0.1", port=args.port, access_log=False)
        return
    with tempfile.TemporaryDirectory(prefix="agentops-local-") as folder:
        configure(Path(folder))
        if args.command == "demo":
            asyncio.run(asyncio.wait_for(run_demo(), timeout=45))
        elif args.command == "eval":
            evaluate()
        else:
            import unittest
            suite = unittest.defaultTestLoader.discover("tests")
            if not suite.countTestCases() or not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
                sys.exit(1)


if __name__ == "__main__":
    main()
