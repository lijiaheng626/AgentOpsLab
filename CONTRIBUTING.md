# Reproducing a change

Start with a small synthetic failing case. Explain the expected behavior, code path and trade-off. When changing retrieval, record the corpus version, sample split and output of `python -m app.chunk_lab`. Distinguish document hit rate from evidence coverage.

Run `python lab.py test`, `python lab.py demo` and `python lab.py eval` from a clean working tree. Check `git diff --check`. Keep generated DBs, reports, local paths, real tickets, credentials and proprietary code out of patches. For changes to Redis or PostgreSQL, separately describe which live services were exercised. See [security notes](SECURITY.md) for private disclosures.
