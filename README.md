# AgentOpsLab

**从一条订单超时告警，生成一份能逐条核对证据的排查手册。**

A FastAPI incident investigation agent with cited reports, approval checkpoints and resumable tool calls. Run the local demo without a model key, Docker or a dataset download.

[快速开始](#快速开始) · [示例报告](docs/examples/order-runbook.md) · [交互演示](#手动演示) · [工作原理](#工作原理) · [切片实验](#切片实验) · [评测](#评测与复现) · [API](docs/API.md) · [CI](https://github.com/lijiaheng626/AgentOpsLab/actions/workflows/checks.yml)

> **值班场景**：`order-service` 发布后频繁超时。日志里既有连接池耗尽，又有慢查询。能直接认定新版本是根因吗？如果还不能，下一步该查什么？

AgentOpsLab 把日志、指标、发布记录和运维手册放进同一次排查，区分**已观测事实、待验证假设、建议操作**。你可以沿引用回到原始记录，也可以在保存报告前暂停任务、检查参数，再决定是否批准。

![订单服务排查轨迹：连接池占用 50/50，保存 Runbook 前等待审批](docs/incident.svg)

**默认演示的范围**：输入是合成故障，`rules` 规划器决定工具调用顺序，不调用大模型。HTTP 请求、工具执行、数据库写入、审批和事件回放都在本机实际运行。批准的是写入 Markdown 排查手册（Runbook），不会重启服务、变更数据库或回滚版本。

## 快速开始

使用 Python 3.11 或 3.12，SQLite 需支持 FTS5 全文检索。首次安装依赖需要网络或本地包缓存。已有源码的读者直接进入包含 `lab.py` 的目录；从 GitHub 克隆私有仓库需要访问权限。

```bash
git clone https://github.com/lijiaheng626/AgentOpsLab.git
cd AgentOpsLab
```

**macOS / Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python lab.py demo
```

<details>
<summary>Windows PowerShell（无需激活虚拟环境）</summary>

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe lab.py demo
```

后文的 `python` 也可以替换为 `.venv\Scripts\python.exe`。

</details>

### 怎样判断跑通了？

`demo` 会启动临时 HTTP 服务，创建一条订单故障，确认审批前取不到文件，再对**这条任务**的 `save_runbook` 自动批准一次。最后它会提交一个无关问题，检查系统是否拒绝编造结论。正常输出节选：

```text
2/5  waiting_approval · no Runbook written yet
4/5  audit valid · SSE replay after event 1 OK
5/5  no evidence → abstained · no artifact
PASS  artifacts/demo/runbook.md · artifacts/demo/trace.json
```

| 本地输出 | 建议先看什么 |
| --- | --- |
| `artifacts/demo/runbook.md` | 从“已观测事实”里的 `log-001` 找到末尾对应的证据，再对照[原始日志](telemetry/service_logs.jsonl)。 |
| `artifacts/demo/trace.json` | `llm_steps` 记录各轮决策及提供方，`tool_steps` 记录调用及耗时，`evidence_ids` 列出本次实际收集的证据。 |

试着从终端读一次轨迹，不需要额外的 JSON 工具：

```bash
python -c "
import json
from pathlib import Path
trace = json.loads(Path('artifacts/demo/trace.json').read_text(encoding='utf-8'))
print(trace['status'], len(trace['evidence_ids']))
print(' -> '.join(step['tool'] for step in trace['tool_steps']))
"
```

```text
completed 7
search_knowledge -> query_service_logs -> query_service_metrics -> list_recent_deployments -> save_runbook
```

这 7 条证据由 **3 段手册、2 条日志、1 组指标、1 条发布记录**组成。重跑演示会覆盖两个输出文件。临时服务随后退出；要自己操作，请启动下方控制台。

## 手动演示

```bash
python lab.py serve
```

打开 [本机控制台](http://127.0.0.1:8765/)，一键登录 `operator`。保持终端运行，结束时按 `Ctrl+C`。网页使用 `data/local/` 保存任务，与自动演示的临时数据库相互独立。

| 场景 | 操作 | 应看到的结果 |
| --- | --- | --- |
| 写前暂停 | 选「DB 连接池」和 ReAct，保持「写操作前人工审批」勾选，提交异步诊断 | 状态变为 `waiting_approval`。此时可以查看证据，报告文件尚不可用。 |
| 继续原任务 | 进入「审批中心」，核对任务 ID、`save_runbook` 和参数，点「批准一次」 | 相同 ID 继续执行。完成后可点「查看 Runbook」「校验审计链」。 |
| 只读对照 | 对同一订单问题改用 Plan 提交 | 仍可检索和生成结构化报告，但不写 Runbook。 |
| 证据不足 | 选「零证据弃答测试」，目标服务保持「自动识别 / 全局」，用 Plan 提交 | `completed` 与 `abstained=true` 同时出现：流程正常结束，但没有支持结论的证据。 |
| 取消后恢复 | 另起一条需审批的订单任务，在待审批时取消，再点「Clone 恢复」 | 旧 ID 保留 `cancelled`，新 ID 继承检查点及证据。在默认的一次性审批场景下，新任务需重新批准。 |

**为什么不能看到慢查询就建议回滚？** 打开[示例 Runbook](docs/examples/order-runbook.md)，把事实和推断分开：

| 来源 | 能确认的事实 | 还需要什么证据 |
| --- | --- | --- |
| [log-001、log-002](telemetry/service_logs.jsonl) | 连接池已占用 50/50，另有 34 个等待；一条查询耗时 4,820 ms | 该查询是否长期占用连接？还需事务时长、活跃连接及等待分布。 |
| [metric-order-01](telemetry/service_metrics.json) | 样例中 15 分钟窗口的 P99 为 4,650 ms | 与正常时段相比恶化了多少？需要历史基线和相近的流量条件。 |
| [deploy-20261128-02](telemetry/deployments.json) | v4.9.1 新增了订单导出查询 | 发布与超时在时间上相邻。要验证因果，还需比较新旧版本及具体请求路径。 |

[数据库手册](knowledge/database.md)能告诉你**接下来查什么**，不能证明本次故障的根因。这里的 P99 也是样例服务的输入数据，不是 AgentOpsLab 的接口性能。

## 工作原理

一条任务只有一个 `incident_id`。API 负责接收请求、查询状态和记录审批；Worker 从队列领取 ID 后执行工具。下图只画默认演示中“批准一次”的路径。

```mermaid
sequenceDiagram
    actor U as Operator
    participant A as FastAPI
    participant Q as Queue
    participant W as Worker
    participant S as State store
    U->>A: POST /api/v1/incidents
    A->>S: Save incident and first event
    A->>Q: Enqueue ID
    A-->>U: 202 Accepted + ID
    Q->>W: Claim job
    W->>S: Record evidence and pending tool calls
    W-->>Q: Release worker slot
    U->>A: Approve save_runbook
    A->>S: Record decision
    A->>Q: Enqueue same ID
    Q->>W: Resume pending calls
    W->>W: Validate citations and write Markdown
    W->>S: Record result and completion event
    A-->>U: Stream persisted events via SSE
```

### 哪些决定交给 Agent？

[规划器](app/agent/llm.py)提议下一批工具或给出最终报告。[运行时](app/agent/runtime.py)执行“决策 → 调工具 → 读取结果 → 再决策”的循环。默认由规则模拟决策，接入兼容的模型后，工具选择才由模型生成。两种路径共用同一套执行检查。

| 阶段 | 后端怎样处理 | 对应源码 |
| --- | --- | --- |
| 提交 | 校验请求、用户角色和任务归属。返回 `202` 表示已受理，客户端用 ID 查询后续结果。 | [路由](app/api/v1_incidents.py) · [任务服务](app/services/incident_service.py) |
| 取证 | 检索手册，按服务读取合成日志、指标及发布记录。工具返回内容和证据 ID，证据与当前任务关联。 | [工具执行器](app/agent/tools.py) · [遥测](app/knowledge/telemetry.py) |
| 写入 | Plan 模式不提供内置写工具，执行时也会再次拦截。开启审批后，服务端按工具名和参数计算 HMAC，检查对应授权。 | [工具分类](app/domain/models.py) · [审批服务](app/services/approval_service.py) |
| 收尾 | 先用 Pydantic 校验 `DiagnosticReport`，再检查事实、假设和建议引用的 ID 是否属于当前证据集。 | [报告结构](app/domain/schemas.py) · [引用校验](app/agent/citation.py) |
| 回放 | 任务事件按序号持久化，SSE 负责推送。日志可用 `trace_id` 关联；审计接口校验事件哈希链。 | [事件流](app/api/v1_incidents.py) · [事件总线](app/infra/event_bus.py) |

**校验能拦什么？** 如果只收集到 `log-001`，报告引用 `log-999` 会被拒绝；若引用 `log-001` 却写成“已确认部署导致故障”，仅检查 ID 不能发现这个推断错误。证据集为空时，报告必须弃答，且事实、假设和建议列表必须为空。

### 三种“继续”有什么区别？

| 中断点 | 恢复方式 | 保留什么 |
| --- | --- | --- |
| 人还没审批 | `waiting_approval → queued → running` | 同一任务。检查点保存消息、步数、用量和 `pending_batch`。审批后先处理未执行的调用，不用重新生成整批工具。 |
| 任务已取消、失败或超预算 | 有检查点时调用 `POST /api/v1/incidents/{id}/recover` | 新建任务和 Trace，复制检查点与证据，用 `recovered_from_id` 关联旧任务。原始失败记录保留，预算也不会自动增加。 |
| 浏览器断线 | 携带 `Last-Event-ID` 重新连接 `/stream` | 只补发游标后的持久事件，不重跑任务。临时文本片段不补发；数据库是事件来源，总线通知用于唤醒读取。 |

### 如果客户端重试，或模型一直调用同一个工具呢？

- **请求重试**：同一租户和用户使用相同 `Idempotency-Key` 顺序重发相同参数，会拿到原始创建回执。换参数复用该键返回 `409`。回执可能过时，应另查任务状态。当前先创建和入队、再存幂等记录，不能保证并发请求只执行一次。
- **重复调用**：[循环检查](app/agent/guardrails.py)对工具名和规范化参数组成的整批调用计算签名。连续三轮相同就中止；若参数一直变化，则仍需步数和用量限制。
- **预算不足**：请求默认上限为 8 步、40,000 Token。按累计用量在 65% 预警、85% 进入收尾，达到上限停止。最后一步也只允许输出报告。单轮输入过长时另行截断工具输出、压缩历史；这与整次任务的累计预算是两件事。

要复现这些行为，可直接看 [API 操作示例](docs/API.md) 和 [端到端测试](tests/test_backend_api_and_e2e.py)。详细的部署路径、租约和进程边界见[架构说明](docs/ARCHITECTURE.md)。

## 切片实验

**为什么正确文档排第一，回答仍可能漏掉关键限制？** 仓库里有一个只改变切片长度的对照实验。无需修改默认索引，也不使用向量服务。

```bash
python -m app.chunk_lab --caps 120 800 --query "数据库连接池耗尽，SQL 执行很慢"
```

| 单块字符上限 | 总片段数 | 正例文档 Hit@1 | 示例问题的第一条结果 | 正例 Top 3 平均正文字符数 |
| ---: | ---: | ---: | --- | ---: |
| 120 | 19 | 8/8 | [database.md 第 4–5 行](knowledge/database.md?plain=1#L4-L5)：现象及初步检查 | 231.2 |
| 800（默认） | 13 | 8/8 | [database.md 第 4–8 行](knowledge/database.md?plain=1#L4-L8)：还包括只读检查和操作限制 | 342.8 |

在 120 字符组中，“禁止仅凭超时文本直接修改连接上限”落到了**第二块**。如果只取第一块，两组都会被记为文档命中，只有后者带回这条限制。短块在这个样例里节省了上下文，但需要多取一块才能看全。

[检索器](app/knowledge/retriever.py)的具体做法：

1. 按 Markdown 标题分段，在段内按整行累加到字符上限，不重叠；超长单行会报错。文件名、起始行和正文用于计算片段 ID，另存行号范围及内容哈希。语料或切片配置变化会影响索引版本。
2. 英文转小写，中文拆成相邻双字词，例如 `SQL 连接池` 变成 `sql / 连接 / 接池`。默认用 SQLite FTS5 全文索引和 BM25 排序。
3. 配置 Embedding 后，可用余弦相似度召回，再用 RRF 合并两路**名次**。每路排名第 `r` 的片段贡献 `1 / (60 + r)`，不直接相加两种量纲不同的原始分数。向量服务异常时回退到词法检索。

`--query` 只改变展示的例子，统计仍使用[固定的 10 个问题](app/evaluate_retrieval.py)。下一步可以为每题同时标注“支持结论的行”和“操作限制所在的行”，再比较两类内容都被召回的比例。这比单看文件名更接近排查需求。

## 评测与复现

```bash
python lab.py test
python lab.py demo
python lab.py eval
python -m app.chunk_lab
```

[GitHub Actions](.github/workflows/checks.yml) 在 Python 3.11 和 3.12 上执行上述四步。以下是内置合成样例的参考结果，便于修改代码后做回归对比。

| 检查 | 参考结果 | 统计口径 |
| --- | --- | --- |
| [自动化测试](tests/) | 27 项通过 | 含权限、审批、事件回放、检索、流式工具调用解析和异常分支。 |
| [克隆恢复](app/benchmark_harness.py) | 10/10 | 同一个订单案例重复 10 次：审批时取消 → 克隆 → 批准 → 完成。没有模拟机器宕机。 |
| 上下文裁剪 | 5,238 → 1,708，减少 67.4% | 5 轮合成长日志的**估算**输入 Token。本例以截断工具输出为主，未丢弃整条消息。 |
| 运行约束和引用 | 20/20 | 预设的探针、知识输入、权限及引文检查，不代表对任意输入的拦截率。 |
| 词法检索 | 8/8 正例命中，2/2 负例为空 | 前 3 个片段包含目标文档。不测线上模型的诊断准确率。 |

`eval` 生成 `benchmarks/harness.json` 和 `benchmarks/retrieval.json`。如果结果变化，先检查原始手册、样例和检索配置，再看哪条用例不一致。详见[实验方法与限制](docs/EVALUATION.md)。

## 运行模式与配置

| 目的 | 启动方式 | 行为 |
| --- | --- | --- |
| 本地交互 | `python lab.py serve` | SQLite WAL、内存队列、内嵌 Worker；忽略 `.env` 和 `AGENTOPS_` 覆盖，固定使用规则规划器。 |
| 切换模型 | `python -m uvicorn app.main:app --host 127.0.0.1 --port 8765` | 读取环境配置，默认仍为规则。与 `serve` 的默认数据目录不同。 |
| 分离 API 和 Worker | `docker compose up --build` | [实验配置](compose.yaml)：PostgreSQL 16 存任务，Redis 7 Streams 分发任务。停止用 `docker compose down`。 |

<details>
<summary>如何接入真实模型？</summary>

先停止占用同一端口的服务。参照 [.env.example](.env.example) 在本地单独创建 `.env`，保留已有配置，不要把密钥写进示例文件。

| 变量 | 填什么 |
| --- | --- |
| `AGENTOPS_LLM_PROVIDER` | `compatible` |
| `AGENTOPS_LLM_MODEL` | 服务商提供的、支持流式工具调用的模型名 |
| `AGENTOPS_LLM_BASE_URL` | HTTPS API 根地址，不带 `/chat/completions` |
| `AGENTOPS_LLM_API_KEY` | 仅保存在本地的服务密钥 |

使用上表的 Uvicorn 命令，查看 [健康信息](http://127.0.0.1:8765/health) 中的 `llm_provider` 与 `llm_model`。这只能确认配置已读取，不能证明远端调用成功。先用合成订单问题和 Plan 模式试跑，再检查 Trace 中的实际提供方和工具返回。

[模型适配器](app/agent/llm.py)要求兼容的流式工具调用和 `[DONE]` 结束标记。模型与向量服务独立配置。外部请求可能计费，并可能传出提示、日志、检索片段或历史消息；请只使用合成数据。

</details>

本地回归没有覆盖真实在线模型或多机故障。分离部署中的知识索引仍使用本地 SQLite，容器间的手册更新不会自动同步。任务落库与入队也不是同一个事务。不要将演示账号、指标端点或实验配置暴露到公网。详见[安全边界](SECURITY.md)。

## 常见问题

| 遇到的现象 | 先检查这里 |
| --- | --- |
| 网页里没有刚才脚本创建的任务 | `demo` 使用临时库。运行 `python lab.py serve`，在网页里重新提交。 |
| 8765 端口被占用 | 用 `python lab.py serve --port 8877`，浏览器也改为 `http://127.0.0.1:8877/`。 |
| `no such module: fts5` | 换用包含 SQLite FTS5 的 Python 发行版，再重建虚拟环境。 |
| 获取报告返回 `404` | 先查任务 ID 和状态，再看是否仍在审批、是否为 Plan、是否弃答。不要凭文件不存在就重复提交。 |
| 界面长时间不更新 | 查 [就绪检查](http://127.0.0.1:8765/ready) 中的数据库、队列和事件总线，再按任务 ID 查 `/trace` 与 `/events`。 |

继续阅读：[演示步骤与排错](docs/DEMO.md) · [API 请求示例](docs/API.md) · [代码地图](docs/ARCHITECTURE.md) · [贡献指南](CONTRIBUTING.md)
