"""Versioned bilingual Markdown retrieval using SQLite FTS5/BM25 + optional Vector RRF."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
import urllib.request

from app.core.security import scan_risk_flags


def tokenize(text: str) -> List[str]:
    tokens = re.findall(r"[a-z0-9_]+", text.lower())
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        tokens.extend(run[i : i + 2] for i in range(max(0, len(run) - 1)))
    return tokens


def chunk_markdown(path: Path, source: str, max_chars: int = 800) -> List[Dict[str, Any]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    result: List[Dict[str, Any]] = []
    title = path.stem
    current: List[str] = []
    start = 1

    def flush(end: int) -> None:
        text = "\n".join(current).strip()
        if not text:
            return
        digest = hashlib.sha256((source + "\n" + str(start) + "\n" + text).encode("utf-8")).hexdigest()
        result.append(
            {
                "id": digest[:20],
                "source": source,
                "title": title,
                "start_line": start,
                "end_line": end,
                "content": text,
                "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            }
        )

    for number, line in enumerate(lines, 1):
        if len(line) > max_chars:
            raise ValueError(f"Knowledge line exceeds {max_chars} characters")
        if line.startswith("#") or sum(len(item) + 1 for item in current) + len(line) > max_chars:
            flush(number - 1)
            current, start = [], number
            if line.startswith("#"):
                title = line.lstrip("# ").strip() or path.stem
        current.append(line)
    flush(len(lines))
    return result


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    norm_l = math.sqrt(sum(v * v for v in left))
    norm_r = math.sqrt(sum(v * v for v in right))
    if not norm_l or not norm_r:
        return 0.0
    return sum(a * b for a, b in zip(left, right)) / (norm_l * norm_r)


class EmbeddingProvider:
    """OpenAI-compatible embedding client; fails gracefully without blocking lexical retrieval."""

    def __init__(self, *, base_url: str, api_key: str, model: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        req = urllib.request.Request(
            f"{self.base_url}/embeddings",
            data=json.dumps({"model": self.model, "input": list(texts)}).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read(2 * 1024 * 1024))
        items = sorted(payload["data"], key=lambda x: x["index"])
        if len(items) != len(texts):
            raise ValueError("Embedding count mismatch")
        return [[float(x) for x in item["embedding"]] for item in items]


class RunbookIndex:
    """Versioned local Markdown index supporting FTS5 BM25 + optional Vector RRF hybrid search."""

    def __init__(
        self,
        path: Path,
        corpus: Path,
        *,
        embedding: Optional[EmbeddingProvider] = None,
        max_chars: int = 800,
    ) -> None:
        if not 1 <= max_chars <= 800:
            raise ValueError("max_chars must be 1..800")
        self.max_chars = max_chars
        self.path = Path(path)
        self.corpus = Path(corpus)
        self.embedding = embedding
        self._lock = threading.Lock()
        self._last_stat_sig: Optional[Tuple[Tuple[str, int, int], ...]] = None
        self._cached_version: Optional[str] = None

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def ensure(self, *, force: bool = False) -> str:
        self.corpus.mkdir(parents=True, exist_ok=True)
        files = sorted(self.corpus.glob("*.md"))
        if len(files) > 50:
            raise ValueError("At most 50 knowledge documents")
        stat_sig = tuple((f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in files if not f.is_symlink())
        if not force and self._cached_version and stat_sig == self._last_stat_sig and len(stat_sig) == len(files):
            return self._cached_version

        snapshot: List[List[str]] = []
        records: List[Dict[str, Any]] = []
        for file in files:
            if file.is_symlink() or file.stat().st_size > 65536:
                raise ValueError("Knowledge files must be local regular files <=64 KiB")
            raw_bytes = file.read_bytes()
            snapshot.append([file.name, hashlib.sha256(raw_bytes).hexdigest()])
            records.extend(chunk_markdown(file, file.name, self.max_chars))

        version = hashlib.sha256(
            json.dumps(["fts5-bigram-chunks-v2", self.max_chars, snapshot], ensure_ascii=False).encode("utf-8")
        ).hexdigest()

        with self._lock, self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kb_meta(version TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS kb_chunks(
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(chunk_id UNINDEXED, terms);
                CREATE TABLE IF NOT EXISTS kb_vectors(
                    chunk_id TEXT PRIMARY KEY,
                    model TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    vector_json TEXT NOT NULL
                );
                """
            )
            current = conn.execute("SELECT version FROM kb_meta LIMIT 1").fetchone()
            if not current or current["version"] != version:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM kb_chunks")
                conn.execute("DELETE FROM kb_fts")
                conn.execute("DELETE FROM kb_meta")
                for rec in records:
                    conn.execute(
                        "INSERT INTO kb_chunks(id, source, title, start_line, end_line, content, content_hash) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            rec["id"],
                            rec["source"],
                            rec["title"],
                            rec["start_line"],
                            rec["end_line"],
                            rec["content"],
                            rec["content_hash"],
                        ),
                    )
                    terms = " ".join(tokenize(rec["title"] + " " + rec["content"]))
                    conn.execute("INSERT INTO kb_fts(chunk_id, terms) VALUES (?, ?)", (rec["id"], terms))
                conn.execute("DELETE FROM kb_vectors WHERE chunk_id NOT IN (SELECT id FROM kb_chunks)")
                conn.execute("INSERT INTO kb_meta(version) VALUES (?)", (version,))
        self._last_stat_sig = stat_sig
        self._cached_version = version
        return version

    def _sync_vectors(self, conn: sqlite3.Connection) -> None:
        if self.embedding is None:
            return
        rows = conn.execute("SELECT id, title, content, content_hash FROM kb_chunks").fetchall()
        stored = {
            r["chunk_id"]: r for r in conn.execute("SELECT chunk_id, model, content_hash FROM kb_vectors").fetchall()
        }
        pending = []
        for row in rows:
            prev = stored.get(row["id"])
            if not prev or prev["model"] != self.embedding.model or prev["content_hash"] != row["content_hash"]:
                pending.append((row["id"], f"{row['title']}\n{row['content']}", row["content_hash"]))
        if not pending:
            return
        vectors = self.embedding.embed([item[1] for item in pending])
        if len(vectors) != len(pending):
            return
        for idx, (cid, _, chash) in enumerate(pending):
            conn.execute(
                """
                INSERT INTO kb_vectors(chunk_id, model, content_hash, vector_json) VALUES (?, ?, ?, ?)
                ON CONFLICT(chunk_id) DO UPDATE SET
                    model = excluded.model,
                    content_hash = excluded.content_hash,
                    vector_json = excluded.vector_json
                """,
                (cid, self.embedding.model, chash, json.dumps(vectors[idx])),
            )

    def search(self, query: str, limit: int = 3) -> Dict[str, Any]:
        if not 1 <= limit <= 10 or len(query) > 12000:
            raise ValueError("Invalid search limit or query length")
        self.ensure()
        tokens = list(dict.fromkeys(tokenize(query)))[:64]
        with self.connect() as conn:
            conn.execute("BEGIN")
            meta = conn.execute("SELECT version FROM kb_meta LIMIT 1").fetchone()
            version = meta["version"] if meta else "empty"
            if not tokens and self.embedding is None:
                return {"version": version, "matches": [], "retriever": "fts5-bm25-bilingual-v2"}

            lexical_rows: List[sqlite3.Row] = []
            if tokens:
                expression = " OR ".join('"' + token + '"' for token in tokens)
                lexical_rows = conn.execute(
                    """
                    SELECT c.*, bm25(kb_fts) AS rank FROM kb_fts
                    JOIN kb_chunks c ON c.id = kb_fts.chunk_id
                    WHERE kb_fts MATCH ? ORDER BY rank, c.id LIMIT ?
                    """,
                    (expression, max(limit * 3, 10)),
                ).fetchall()

            vector_ids: List[str] = []
            retriever_name = "fts5-bm25-bilingual-v2"
            if self.embedding is not None and query.strip():
                try:
                    self._sync_vectors(conn)
                    q_vec = self.embedding.embed([query.strip()[:2000]])[0]
                    v_rows = conn.execute(
                        "SELECT chunk_id, vector_json FROM kb_vectors WHERE model = ?",
                        (self.embedding.model,),
                    ).fetchall()
                    scored = sorted(
                        ((r["chunk_id"], _cosine(q_vec, json.loads(r["vector_json"]))) for r in v_rows),
                        key=lambda x: x[1],
                        reverse=True,
                    )
                    vector_ids = [cid for cid, score in scored[: max(limit * 3, 10)] if score >= 0.25]
                    if vector_ids:
                        retriever_name = "hybrid-fts5-vector-rrf-v2"
                except Exception:
                    vector_ids = []

            if not vector_ids:
                matches = [dict(r) for r in lexical_rows[:limit]]
                return {"version": version, "matches": matches, "retriever": retriever_name}

            # Reciprocal Rank Fusion (RRF) combining lexical and semantic rankings
            rrf_scores: Dict[str, float] = {}
            lex_ids = [r["id"] for r in lexical_rows]
            for rank_idx, cid in enumerate(lex_ids, 1):
                rrf_scores[cid] = rrf_scores.get(cid, 0.0) + 1.0 / (60 + rank_idx)
            for rank_idx, cid in enumerate(vector_ids, 1):
                rrf_scores[cid] = rrf_scores.get(cid, 0.0) + 1.0 / (60 + rank_idx)

            ranked_ids = sorted(rrf_scores, key=lambda cid: (-rrf_scores[cid], cid))[:limit]
            if not ranked_ids:
                return {"version": version, "matches": [], "retriever": retriever_name}
            placeholders = ",".join("?" for _ in ranked_ids)
            chunk_rows = conn.execute(
                f"SELECT * FROM kb_chunks WHERE id IN ({placeholders})", ranked_ids
            ).fetchall()
            by_id = {r["id"]: dict(r) for r in chunk_rows}
            matches = []
            for cid in ranked_ids:
                if cid in by_id:
                    item = by_id[cid]
                    item["rrf_score"] = round(rrf_scores[cid], 6)
                    matches.append(item)
            return {"version": version, "matches": matches, "retriever": retriever_name}

    def get_chunk(self, chunk_id: str) -> Optional[Dict[str, Any]]:
        self.ensure()
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM kb_chunks WHERE id = ?", (chunk_id,)).fetchone()
            return dict(row) if row else None

    def list_documents(self) -> List[Dict[str, Any]]:
        self.ensure()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT source, COUNT(*) AS chunk_count, MIN(start_line) AS first_line, MAX(end_line) AS last_line
                FROM kb_chunks GROUP BY source ORDER BY source ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_document(self, filename: str, content: str) -> Dict[str, Any]:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+\.md", filename):
            raise ValueError("Invalid runbook filename")
        flags = scan_risk_flags(content)
        if flags["sensitive_information"] or flags["prompt_injection"]:
            raise ValueError(f"Runbook rejected by security scan: {flags}")
        for line in content.splitlines():
            if len(line) > self.max_chars:
                raise ValueError(f"Knowledge line exceeds {self.max_chars} characters")
        target = (self.corpus / filename).resolve()
        if target.parent != self.corpus.resolve():
            raise ValueError("Invalid knowledge path")
        target.write_text(content, encoding="utf-8")
        version = self.ensure(force=True)
        return {"filename": filename, "version": version, "stats": self.stats()}

    def delete_document(self, filename: str) -> Dict[str, Any]:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+\.md", filename):
            raise ValueError("Invalid runbook filename")
        target = (self.corpus / filename).resolve()
        if target.parent != self.corpus.resolve() or not target.is_file():
            raise FileNotFoundError(filename)
        target.unlink()
        version = self.ensure(force=True)
        return {"deleted": filename, "version": version, "stats": self.stats()}

    def stats(self) -> Dict[str, Any]:
        self.ensure()
        with self.connect() as conn:
            meta = conn.execute("SELECT version FROM kb_meta LIMIT 1").fetchone()
            return {
                "version": meta["version"] if meta else "empty",
                "chunks": conn.execute("SELECT COUNT(*) FROM kb_chunks").fetchone()[0],
                "documents": conn.execute("SELECT COUNT(DISTINCT source) FROM kb_chunks").fetchone()[0],
                "hybrid_enabled": self.embedding is not None,
            }
