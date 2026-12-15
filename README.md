# AgentOpsLab

**An incident investigation agent with evidence-backed reports, human approval and resumable tool calls.**
从订单超时告警到可追溯的排查手册。默认使用合成数据与确定性规划器，无需模型密钥、Docker 或外部数据集。

[上手与演示](docs/DEMO.md) · [示例报告](docs/examples/order-runbook.md) · [架构与实现](docs/ARCHITECTURE.md) · [评测及复现](docs/EVALUATION.md) · [安全边界](SECURITY.md)

![Example incident trace: 50 of 50 connections in use, approval required before saving a runbook](docs/incident.svg)

## Try it locally

From the repository root, use Python 3.11 or 3.12 with SQLite FTS5. Dependency installation needs an internet connection or a local wheel cache. After installation the demo runs entirely on loopback.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python lab.py demo
```

On Windows PowerShell use `py -3.11 -m venv .venv` and `.venv\Scripts\Activate.ps1`. See the [walkthrough](docs/DEMO.md) for a no-activation alternative.

`demo` boots an isolated HTTP server and embedded worker, submits a synthetic incident, verifies that the file does not exist before approval, approves **only this demo's** `save_runbook`, then checks the audit chain, event replay and a negative control. Look for `PASS`. Open `artifacts/demo/runbook.md` and `artifacts/demo/trace.json`. No real remediation is performed.

```bash
python lab.py serve          # interactive UI at http://127.0.0.1:8765
python lab.py test           # unit + ASGI integration suite
python lab.py eval           # recovery, context, guardrails, retrieval
python -m app.chunk_lab      # 120 vs 800 characters, separate temporary indexes
```

## 一次订单超时，能知道什么？

| 证据 | 能说什么 | 还不能说什么 |
|---|---|---|
| [log-001 / log-002](telemetry/service_logs.jsonl) | 连满 50/50，34 个请求等待；出现耗时 4,820 ms 的查询 | 慢查询一定是唯一根因 |
| [metric-order-01](telemetry/service_metrics.json) | 样例窗口 P99 为 4,650 ms | 这是本系统的接口压测结果 |
| [最近部署](telemetry/deployments.json) | v4.9.1 增加了导出查询 | 回滚一定能解决问题 |
| [运维手册](knowledge/database.md) | 建议检查慢查询、活跃连接及事务持续时间 | 文档命中就代表故障已证实 |

**交互演示**：在本机首页一键登录 `operator` → 选择「DB 连接池」→ 提交异步诊断 → 「审批中心」核对动作并批准一次 → 回到「故障诊断」查看 Runbook 和审计。再选择「零证据弃答测试」观察对照结果。

## What is implemented?

- **Execution.** FastAPI accepts incidents; a Worker runs a bounded tool loop. A pending approval saves the remaining tool batch, releases the worker and resumes via a new queue entry. Failed or cancelled runs with a checkpoint can be cloned.
- **Grounding.** SQLite FTS5/BM25 over bilingual Markdown, optional vector ranking via RRF, synthetic telemetry, typed claims and evidence-ID checks. Citation membership is not semantic verification.
- **Operations.** JWT roles, tenant-scoped incidents, sequential request deduplication, rate limiting, replayable SSE and audit verification. See [API recipes](docs/API.md).
- **Deployment.** The verified local path uses SQLite WAL and an in-memory queue. PostgreSQL and Redis Streams adapters plus a Compose profile are included for integration work. This is a lab, not a production service.

## Evidence, not a leaderboard

| Local check | Result on the included fixtures |
|---|---|
| Automated suite | 27 tests passed |
| Cancel at approval → clone → approve → finish | 10/10 trials |
| Five synthetic verbose log turns | 5,238 → 1,708 estimated input tokens (−67.4%) |
| Policy / citation expectations | 20/20 checks |
| Lexical retrieval | 8/8 expected documents in top 3; 2/2 unrelated queries empty |

[Reproduce the checks](docs/EVALUATION.md) before quoting results. These are small deterministic regression cases, not live-model accuracy, real outages or cluster throughput.

## Scope

`lab.py` ignores local provider settings. Its rules planner uses the actual tool runtime but **does not call an LLM**. Optional model adapters require explicit configuration. Use only synthetic data and keep demo accounts on loopback. See [configuration and limits](docs/ARCHITECTURE.md) and [contributing](CONTRIBUTING.md).
