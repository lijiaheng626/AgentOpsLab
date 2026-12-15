# Redis 缓存与热点 key 排查 redis cache
人工编写的教学示例，非企业真实事故记录。

## Redis 连接超时与热 Key 击穿
当应用日志出现 redis timeout、connection pool exhausted 或缓存穿透告警时，核对 Redis 慢日志 slowlog、客户端连接数和命中率。
只读排查：检查是否存在大 key（bigkey）或集中失效导致的缓存雪崩，核对最近缓存 TTL 配置变更。
禁止未经评审直接执行 FLUSHALL 或重启 Redis 主节点。
