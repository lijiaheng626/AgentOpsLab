# 鉴权 authentication token 401 403
人工编写的教学示例，不包含真实凭证。

## 401 token expired 令牌过期
当请求返回 401 且日志包含 token expired，核对令牌过期时间、服务端时钟偏移与凭证轮换时间。
只记录脱敏后的错误类型和时间，不记录原始 token。认证失败不等同于权限不足。

## 403 permission denied 权限不足
当请求返回 403 permission denied，核对用户角色、路由权限与最近策略变更。
没有服务端鉴权日志时保留不确定性，禁止建议跳过权限校验作为修复。
