# 部署 deployment release connection refused
人工编写的教学排查资料，不是真实生产 Runbook。

## connection refused 启动与端口
部署后出现 connection refused，检查进程是否启动、监听端口是否正确、容器端口映射是否一致。
健康检查失败只能说明探测请求失败，不能单独确认服务进程崩溃。结合启动日志与监听状态验证。

## OOM 内存 memory resource
当进程出现 OOM 或内存告警，收集退出码、容器内存限制、内存趋势与最近版本变化。
没有 heap 或进程指标时不能断言内存泄漏。重启、扩容、回滚都需要人工决定，平台不会自动执行。
