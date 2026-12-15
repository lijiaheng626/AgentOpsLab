# 数据库连接池 database mysql postgres
人工编写的教学示例，非企业事故记录，不代表当前事故已经证实。

## 连接池耗尽与 database timeout
当日志同时出现 database timeout、connection pool exhausted 或获取连接超时，优先核对连接池活跃连接数、等待队列与数据库连接上限。
只读检查：收集 SQL 执行时长、慢查询、事务持续时间与线程等待证据。没有这些指标，不能确认连接池耗尽。
禁止仅凭超时文本直接修改连接上限、杀事务或重启数据库；任何变更应单独审批与验证。

## MySQL 慢查询 slow query
当 mysql 接口延迟上升且有 slow query，检查慢日志和 EXPLAIN 执行计划，核对索引使用、扫描行数和最近 SQL 变化。
先对比变更前后指标，不能把检索到的历史排查建议当成本次根因证据。
