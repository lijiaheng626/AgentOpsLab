"""Small handwritten retrieval regression set, not a production effectiveness benchmark."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile

from app.knowledge.retriever import RunbookIndex

KB_DIR = Path(__file__).resolve().parent.parent / "knowledge"

CASES = [
    ("database connection pool exhausted", "database.md"),
    ("数据库连接池耗尽，SQL 执行很慢", "database.md"),
    ("401 token expired", "authentication.md"),
    ("403 permission denied，检查权限", "authentication.md"),
    ("部署 connection refused 端口", "deployment.md"),
    ("OOM memory 内存告警", "deployment.md"),
    ("Redis bigkey timeout 缓存击穿", "redis_cache.md"),
    ("网关 429 限流 502", "gateway_rate_limit.md"),
    ("quantum banana telescope", None),
    ("galaxy watermelon violin", None),
]


def evaluate() -> dict:
    rows = []
    with tempfile.TemporaryDirectory(prefix="agentops-retrieval-eval-") as folder:
        index = RunbookIndex(Path(folder) / "retrieval.db", KB_DIR)
        version = index.ensure()
        for query, expected in CASES:
            matches = index.search(query, limit=3)["matches"]
            passed = expected in {row["source"] for row in matches} if expected else not matches
            rows.append(
                {
                    "query": query,
                    "expected_source": expected,
                    "passed": passed,
                    "returned_sources": [row["source"] for row in matches],
                    "chunk_ids": [row["id"] for row in matches],
                }
            )
    return {
        "knowledge_version": version,
        "cases": rows,
        "passed": sum(row["passed"] for row in rows),
        "total": len(rows),
        "notes": [
            "10 条人工构造检索回归用例；不是独立留出集，不代表线上检索准确率。",
            "有答案样本只验证预期来源是否出现在 top-3；无答案样本验证无结果。",
            "未调用真实模型，也不评估根因诊断正确性或运维修复效果。",
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = evaluate()
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
