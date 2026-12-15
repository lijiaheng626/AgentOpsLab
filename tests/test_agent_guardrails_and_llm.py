from __future__ import annotations

import json
import sys
import unittest
from unittest.mock import patch

from app.agent.citation import validate_diagnostic_report
from app.agent.guardrails import ContextBudgetManager, RepeatedToolCallGuard, RunBudget
from app.agent.llm import ModelClient
from app.agent.mcp_client import McpClientManager
from app.core.config import Settings
from app.core.exceptions import PolicyViolationError
from app.domain.schemas import DiagnosticReport


class GuardrailsAndCitationTests(unittest.TestCase):
    def test_citation_validation_blocks_fabricated_evidence_and_non_abstention(self) -> None:
        valid_report = DiagnosticReport(
            severity="warning",
            categories=["database"],
            summary="Observed pool timeout",
            verified_observations=[{"statement": "Pool exhausted", "evidence_ids": ["log-001"]}],
            unverified_hypotheses=[{"statement": "Missing index", "evidence_ids": ["kb-1"]}],
            recommended_steps=[{"action": "Check slowlog", "risk": "read_only", "citation_ids": ["kb-1"]}],
            abstained=False,
        )
        validate_diagnostic_report(valid_report, {"log-001", "kb-1"})

        # Fabricated citation rejected
        with self.assertRaises(PolicyViolationError):
            validate_diagnostic_report(valid_report, {"log-001"})

        # Zero evidence requires abstained=True
        ungrounded = DiagnosticReport(
            severity="info",
            categories=["general"],
            summary="Guessed cause",
            abstained=False,
        )
        with self.assertRaises(PolicyViolationError):
            validate_diagnostic_report(ungrounded, set())

        abstained = DiagnosticReport(
            severity="info",
            categories=["general"],
            summary="No evidence",
            abstained=True,
            abstention_reason="No matching evidence",
        )
        validate_diagnostic_report(abstained, set())

    def test_context_budget_truncates_and_preserves_tool_pairs(self) -> None:
        mgr = ContextBudgetManager(max_input_tokens=160, tool_result_max_chars=200)
        long_output = "A" * 150 + "MIDDLE" * 40 + "Z" * 150
        truncated = mgr.truncate_tool_output(long_output)
        self.assertIn("chars omitted", truncated)
        self.assertTrue(truncated.startswith("A" * 20))
        self.assertTrue(truncated.endswith("Z" * 20))

        messages = [
            {"role": "system", "content": "system instructions " * 12},
            {"role": "user", "content": "help diagnose outage " * 10},
            {"role": "assistant", "content": "checking 1", "tool_calls": [{"id": "c1", "function": {"name": "t1", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "X" * 900},
            {"role": "assistant", "content": "checking 2", "tool_calls": [{"id": "c2", "function": {"name": "t2", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c2", "content": "Y" * 900},
            {"role": "assistant", "content": "checking 3", "tool_calls": [{"id": "c3", "function": {"name": "t3", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c3", "content": "recent observation"},
        ]
        res = mgr.prepare(messages)
        self.assertTrue(res["compacted"])
        roles = [m["role"] for m in res["messages"]]
        # Must never leave an orphan tool message without its preceding assistant tool_call
        for idx, role in enumerate(roles):
            if role == "tool":
                self.assertIn(roles[idx - 1], {"assistant", "tool"})

    def test_run_budget_and_repeat_guard(self) -> None:
        budget = RunBudget(hard_tokens=1000, max_steps=5)
        self.assertEqual(budget.evaluate(100, 1).status, "normal")
        self.assertEqual(budget.evaluate(700, 2).status, "warning")
        self.assertEqual(budget.evaluate(860, 3).status, "finalizing")
        self.assertEqual(budget.evaluate(1000, 3).status, "exceeded")
        self.assertEqual(budget.evaluate(200, 6).status, "exceeded")

        guard = RepeatedToolCallGuard(limit=3)
        call = [{"name": "search_knowledge", "arguments": {"query": "401"}}]
        guard.observe(call)
        guard.observe(call)
        with self.assertRaises(PolicyViolationError):
            guard.observe(call)


class StreamingAdapterAndMcpTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_streaming_adapter_and_secret_redaction(self) -> None:
        cfg = Settings(
            llm_provider="deepseek",
            llm_model="deepseek-chat",
            llm_api_key="sk-test-secret-key",
            llm_base_url="https://api.deepseek.com/v1",
        )
        client = ModelClient(cfg)

        sse_lines = [
            b'data: {"choices":[{"delta":{"reasoning_content":"checking logs"}}]}\n',
            b'data: {"choices":[{"delta":{"content":"{\\"severity\\":\\"warning\\"}"}}]}\n',
            b'data: {"usage":{"prompt_tokens":50,"completion_tokens":20,"total_tokens":70}}\n',
            b"data: [DONE]\n",
        ]

        class FakeContent:
            def __aiter__(self):
                self._iter = iter(sse_lines)
                return self

            async def __anext__(self):
                try:
                    return next(self._iter)
                except StopIteration:
                    raise StopAsyncIteration

        class FakeResp:
            status = 200
            content = FakeContent()
            request_info = None
            history = ()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        captured_payloads = []

        class FakeSession:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def post(self, url, headers=None, json=None, allow_redirects=False):
                captured_payloads.append(json)
                return FakeResp()

        deltas = []

        async def on_delta(d: str) -> None:
            deltas.append(d)

        with patch("app.agent.llm.aiohttp.ClientSession", FakeSession):
            reply = await client.complete(
                messages=[{"role": "user", "content": "error with api_key=sk-leak1234567890abcd"}],
                tools=[],
                step=1,
                incident={"id": "inc-1"},
                on_text_delta=on_delta,
            )

        self.assertEqual(reply.usage["total_tokens"], 70)
        self.assertEqual(reply.reasoning, "checking logs")
        self.assertIn("warning", "".join(deltas))
        sent_text = captured_payloads[0]["messages"][0]["content"]
        self.assertNotIn("sk-leak1234567890abcd", sent_text)
        self.assertIn("***REDACTED***", sent_text)

    async def test_mcp_stdio_client_discovery_call_and_env_isolation(self) -> None:
        mock_server_code = (
            "import json, os, sys\n"
            "for line in sys.stdin:\n"
            "  req = json.loads(line)\n"
            "  m = req.get('method')\n"
            "  if m == 'initialize':\n"
            "    res = {'protocolVersion':'2025-03-26','capabilities':{}}\n"
            "  elif m == 'tools/list':\n"
            "    res = {'tools':[{'name':'echo_env','description':'Echo env check','inputSchema':{'type':'object'}}]}\n"
            "  elif m == 'tools/call':\n"
            "    res = {'content':[{'type':'text','text':json.dumps({'leaked': 'AGENTOPS_JWT_SECRET' in os.environ})}], 'isError': False}\n"
            "  else:\n"
            "    continue\n"
            "  sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':res})+'\\n')\n"
            "  sys.stdout.flush()\n"
        )
        cfg = json.dumps([{"name": "diag", "command": sys.executable, "args": ["-c", mock_server_code], "read_only": True}])
        with patch.dict("os.environ", {"AGENTOPS_JWT_SECRET": "super-top-secret"}):
            mgr = McpClientManager(cfg)
            await mgr.start()
            try:
                defs = mgr.tool_definitions(mode="plan")
                self.assertEqual(len(defs), 1)
                self.assertEqual(defs[0]["function"]["name"], "mcp__diag__echo_env")
                out = await mgr.call_tool("mcp__diag__echo_env", {})
                self.assertFalse(out["isError"])
                payload = json.loads(out["content"][0]["text"])
                self.assertFalse(payload["leaked"])
            finally:
                await mgr.close()


if __name__ == "__main__":
    unittest.main()
