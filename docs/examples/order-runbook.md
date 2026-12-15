# AgentOpsLab 故障诊断与处置 Runbook

- **Incident ID**: `ab69b323-9857-4b95-94b6-bd3d9d6b6aef`
- **Trace ID**: `fe63e807-dffd-43a4-ade9-f8adccccd487`
- **Service**: `order-service`
- **Severity**: `warning`
- **Categories**: `database`
- **Abstained**: `False`

## 问题描述
order-service 接口 timeout，postgres 连接池耗尽，检查慢查询并生成 Runbook

## 诊断摘要
已基于 7 条可追溯证据完成阶段排查（知识库 3 条，遥测/探针 4 条）。

## 已观测事实（Verified Observations）
- service_log(order-service@2026-11-28T14:50:11Z): [ERROR] DB_POOL_TIMEOUT: Timeout acquiring connection from postgres-primary pool (active=50/50, waiting=34) [log-001]
- service_log(order-service@2026-11-28T14:50:18Z): [WARN] SLOW_SQL: SELECT * FROM order_items took 4820ms without index filter on tenant_id [log-002]
- service_metric(order-service(last_15m)): p99=4650ms, err=18.4%, cpu=74.0%, mem=63.5% [metric-order-01]
- deployment(order-service@v4.9.1): 2026-11-28T14:20:00Z: Added tenant export report query on order_items [deploy-20261128-02]

## 待验证根因假设（Unverified Hypotheses）
- 基于 order-service@2026-11-28T14:50:11Z 的线索，需重点核查最近变更与对应组件瓶颈（尚未证实为唯一根因） [log-001]
- 基于 order-service@2026-11-28T14:50:18Z 的线索，需重点核查最近变更与对应组件瓶颈（尚未证实为唯一根因） [log-002]

## 建议排查与处置步骤
1. [read_only] 查阅 database.md#L4-L8，核对只读排查项：连接池耗尽与 database timeout [b9065caa5e0107144664]
2. [read_only] 查阅 database.md#L9-L11，核对只读排查项：MySQL 慢查询 slow query [6463c1ff3edb2234241b]
3. [read_only] 查阅 database.md#L1-L3，核对只读排查项：数据库连接池 database mysql postgres [6e628db656c37174c857]
4. [requires_approval] 结合遥测证据 order-service@2026-11-28T14:50:11Z 制定并人工审批处置 Runbook/变更工单 [log-001]

## 回滚与止损条件
- 变更后若 5xx 错误率或 P99 延迟持续上升超过 2 分钟，立即回滚到上一个稳定版本。

## 证据溯源索引
- `[b9065caa5e0107144664]` (knowledge) `database.md#L4-L8` — ## 连接池耗尽与 database timeout
当日志同时出现 database timeout、connection pool exhausted 或获取连接超时，优先核对连接池活跃连接数、等待队列与数据库连接上限。
只读检查：收集 SQL 执行时长、慢查询、事务持续时间与线程等待证据。没有这些指标，不能确认连接池耗尽。
禁止仅凭超时文本直接修改连接上限、杀事务或重启数据库；任何变更应单独审批与验证。 (sha256: `c78b3007f52e`)
- `[6463c1ff3edb2234241b]` (knowledge) `database.md#L9-L11` — ## MySQL 慢查询 slow query
当 mysql 接口延迟上升且有 slow query，检查慢日志和 EXPLAIN 执行计划，核对索引使用、扫描行数和最近 SQL 变化。
先对比变更前后指标，不能把检索到的历史排查建议当成本次根因证据。 (sha256: `ed7a5c124215`)
- `[6e628db656c37174c857]` (knowledge) `database.md#L1-L3` — # 数据库连接池 database mysql postgres
人工编写的教学示例，非企业事故记录，不代表当前事故已经证实。 (sha256: `717262bf6f5c`)
- `[log-001]` (service_log) `order-service@2026-11-28T14:50:11Z` — [ERROR] DB_POOL_TIMEOUT: Timeout acquiring connection from postgres-primary pool (active=50/50, waiting=34) (sha256: `6ed916514c12`)
- `[log-002]` (service_log) `order-service@2026-11-28T14:50:18Z` — [WARN] SLOW_SQL: SELECT * FROM order_items took 4820ms without index filter on tenant_id (sha256: `8a9cb7011e74`)
- `[metric-order-01]` (service_metric) `order-service(last_15m)` — p99=4650ms, err=18.4%, cpu=74.0%, mem=63.5% (sha256: `16eec5ed1d39`)
- `[deploy-20261128-02]` (deployment) `order-service@v4.9.1` — 2026-11-28T14:20:00Z: Added tenant export report query on order_items (sha256: `9eda46cee2c3`)
