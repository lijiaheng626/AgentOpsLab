# Architecture / 代码地图

一个明确的边界：模型可以提议工具，执行权限、审批、预算和引用检查由服务端控制。默认使用可重复的 rules 规划器，不假装它是模型推理。

```mermaid
sequenceDiagram
    actor U as Operator
    participant A as FastAPI
    participant D as State store
    participant Q as Queue
    participant W as Worker
    participant T as Tools
    U->>A: Create incident
    A->>D: Store task and event
    A->>Q: Enqueue ID
    A-->>U: 202 and incident ID
    Q->>W: Claim job
    W->>D: Lease and checkpoint
    W->>T: Read knowledge, logs, metrics, releases
    T->>D: Record evidence IDs
    W->>D: Pause pending tool batch
    W-->>Q: Release slot / acknowledge
    U->>A: Approve once
    A->>D: Compare pending status, record decision
    A->>Q: Requeue ID
    Q->>W: Resume batch
    W->>T: Verify references and write runbook
    W->>D: Report, audit and terminal event
    A-->>U: Replay and live updates via SSE
```

## 从哪读起

| 阶段 | 源码 | 观察点 |
|---|---|---|
| 入口 | [main](../app/main.py) · [依赖组装](../app/api/deps.py) | lifespan 初始化、鉴权、限流、容器选择 |
| 受理 | [IncidentService](../app/services/incident_service.py) | 按租户、用户及键查重，比较请求摘要，持久化并入队 |
| 消费 | [Worker](../app/worker.py) · [队列](../app/infra/queue.py) | 并发槽、消费组、认领超时消息、ACK |
| 决策 | [runtime](../app/agent/runtime.py) · [模型接口](../app/agent/llm.py) | 多轮工具返回、检查点、预算、剩余工具批次 |
| 工具 | [tools](../app/agent/tools.py) · [审批](../app/services/approval_service.py) | 读写边界、参数签名、批准一次与记忆授权 |
| 证据 | [检索](../app/knowledge/retriever.py) · [报告](../app/agent/citation.py) | 版本、行号、结构化输出和引用集合 |
| 回放 | [流接口](../app/api/v1_incidents.py) · [事件总线](../app/infra/event_bus.py) | 已落库序号可补发，临时流式片段不承诺重放 |

## 两条容易混淆的恢复路径

- **继续**：Pending 的写操作会把尚未执行的调用连同 messages、步数和预算状态写入检查点；批准后，同一 ID 重入队。恢复时先处理 pending_batch，再继续推理。拒绝不会授予写权限。
- **克隆**：已有检查点的 failed、cancelled 或 budget_exceeded 可生出新 ID，复制检查点及证据，保留原历史。克隆不意味着问题自行修复，原预算不足仍可能再次碰到上限。暂停时取消与审批竞争同一 pending 行；先成功者生效，另一方收到状态冲突。

## 配置路径

| 场景 | 命令 | 范围 |
|---|---|---|
| 日常演示 | `python lab.py serve` | 忽略 .env 和所有 AGENTOPS_ 覆盖，SQLite + 内存，单进程 |
| 自定义配置 | `python -m uvicorn app.main:app --host 127.0.0.1 --port 8765` | 读取 .env，默认 rules；数据目录不同 |
| 分离式实验 | `docker compose up --build` | PostgreSQL + Redis + API + Worker，仅本机实验配置，未纳入默认验证；`docker compose down` 停止 |

显式调用外部模型时，复制 `.env.example` 为 `.env`，仅在本机填写 `AGENTOPS_LLM_PROVIDER=compatible`、`AGENTOPS_LLM_MODEL`、`AGENTOPS_LLM_BASE_URL`（HTTPS API 根地址，不含 /chat/completions）及 `AGENTOPS_LLM_API_KEY`。使用第二条命令；先在 /health 确认模式。流接口要求 OpenAI 风格的工具调用和 [DONE] 结束标记；不完整参数会报错。外部调用可能计费，不要输入生产数据。未验证具体在线供应商。

Embedding 独立可选，需 AGENTOPS_EMBEDDING_MODEL、AGENTOPS_EMBEDDING_BASE_URL 和 AGENTOPS_EMBEDDING_API_KEY；可能外发文档和查询。默认不开。启用向量时在本地遍历向量，余弦分数过滤后与词法名次以 RRF 合并；异常回退词法。MCP 默认关闭，仅对可信的本地只读工具做扩展实验。

## 还未解决的工程问题

1. 幂等记录在创建和入队之后保存，能处理顺序重试，不能声称并发 exactly-once。任务落库与消息投递也并非原子。可考虑唯一占位、同事务 outbox 和消费者去重。
2. 租约和心跳缩短失联后的无人处理时间，不是写入围栏。外部副作用需单独的幂等键与 fencing；真实多机失联未验证。
3. 任务按 tenant_id 过滤，知识库、遥测、演示账号及部分统计为共享实验资源。Docker 中知识目录是镜像副本，运行时更新不会自动同步给其他容器；分离模式应先使用固定只读语料。
4. 引用 ID 校验解决不存在的引用，不证明逻辑蕴含；同源哈希链不抵抗持有数据库写权限者重写整条历史。
5. SSE 持久事件走按序补读，事件总线负责唤醒，空闲时心跳后重新核对。临时片段不补。大规模使用前需测连接数、DB 读放大、慢消费者与断线风暴。
