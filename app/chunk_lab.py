"""Compare two chunking configurations on the same local corpus. No API required."""
import argparse
import tempfile
from pathlib import Path

from app.evaluate_retrieval import CASES, KB_DIR
from app.knowledge.retriever import RunbookIndex, chunk_markdown, tokenize


def measure(root, cap, query):
    index = RunbookIndex(root / f"kb-{cap}.db", KB_DIR, max_chars=cap)
    version = index.ensure()
    hits = [0, 0]
    rr = 0.0
    positives = negatives = rejected = volume = 0
    for question, expected in CASES:
        rows = index.search(question, 3)["matches"]
        if expected is None:
            negatives += 1
            rejected += int(not rows)
            continue
        positives += 1
        volume += sum(len(r["content"]) for r in rows)
        position = next((n for n, r in enumerate(rows, 1) if r["source"] == expected), None)
        if position:
            hits[0] += position == 1
            hits[1] += 1
            rr += 1 / position
    count = sum(len(chunk_markdown(path, path.name, cap)) for path in KB_DIR.glob("*.md"))
    print(f"\ncap={cap} chars | {count} chunks | version={version[:10]}")
    print(f"Hit@1={hits[0]}/{positives}  Hit@3={hits[1]}/{positives}  MRR@3={rr/positives:.3f}"
          f"  empty negatives={rejected}/{negatives}  mean top-3 chars={volume/positives:.1f}")
    for rank, item in enumerate(index.search(query, 3)["matches"], 1):
        print(f"  {rank}. {item['source']}:{item['start_line']}-{item['end_line']}"
              f" [{item['id']}] {item['title']}\n     {item['content'][:85].replace(chr(10), ' ')}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query", default="数据库连接池耗尽，SQL 执行很慢")
    parser.add_argument("--caps", nargs="+", type=int, default=[120, 800])
    args = parser.parse_args()
    print("Query tokens:", tokenize(args.query))
    with tempfile.TemporaryDirectory() as tmp:
        for size in args.caps:
            try:
                measure(Path(tmp), size, args.query)
            except ValueError as err:
                parser.error(str(err))
