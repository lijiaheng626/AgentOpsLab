import json
import tempfile
import unittest
from pathlib import Path

from app.knowledge.retriever import RunbookIndex, chunk_markdown, tokenize
from app.core.exceptions import PolicyViolationError
from app.agent.citation import validate_diagnostic_report
from app.domain.schemas import DiagnosticReport
from app.agent.llm import ModelClient
from app.core.config import Settings


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_interleaved_fragments_keep_tool_order(self):
        async def lines():
            for idx, fragment in [(1, '{"limit":'), (0, '{}'), (1, '3}')]:
                tool = {"index": idx, "function": {"arguments": fragment}}
                if fragment != "3}":
                    tool["id"] = str(idx)
                    tool["function"]["name"] = "read"
                payload = {"choices": [{"delta": {"tool_calls": [tool]}}]}
                yield b"data: " + json.dumps(payload).encode()
            yield b"data: [DONE]"
        reply = await ModelClient(Settings())._read_stream(lines())
        self.assertEqual([c["id"] for c in reply.tool_calls], ["0", "1"])
        self.assertEqual(reply.tool_calls[1]["arguments"], {"limit": 3})

    async def test_incomplete_stream_is_not_an_empty_success(self):
        async def interrupted():
            yield b'data: {"choices":[]}'
        with self.assertRaisesRegex(ValueError, "completion marker"):
            await ModelClient(Settings())._read_stream(interrupted())


class ReleaseChecks(unittest.TestCase):
    def test_change_cap_reindexes_same_corpus(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "sample.md"
            source.write_text("# PostgreSQL\n" + "连接池" * 30 + "\n" + "慢查询" * 30, encoding="utf-8")
            self.assertEqual(tokenize("SQL 连接池"), ["sql", "连接", "接池"])
            small = RunbookIndex(root / "index.db", root, max_chars=120)
            version = small.ensure()
            hit = small.search("慢查询")["matches"][0]
            self.assertEqual((hit["start_line"], hit["end_line"]), (3, 3))
            large = RunbookIndex(root / "index.db", root)
            self.assertNotEqual(version, large.ensure())
            self.assertEqual(large.search("慢查询")["matches"][0]["start_line"], 1)
            with self.assertRaises(ValueError):
                chunk_markdown(source, source.name, 80)

    def test_abstention_cannot_smuggle_unfounded_recommendation(self):
        report = DiagnosticReport(severity="info", categories=["other"], summary="none",
            abstained=True, recommended_steps=[{"action": "inspect", "citation_ids": ["missing"]}])
        with self.assertRaises(PolicyViolationError):
            validate_diagnostic_report(report, set())
