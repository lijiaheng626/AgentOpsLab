# 本机演示｜一个订单超时，两种结局

## 1. 安装一次

在含 `lab.py` 的项目根目录打开终端。不要复制其他机器的 .venv。建议 Python 3.11/3.12，需 SQLite FTS5；无模型账号也可以完成所有步骤。首次下载安装依赖需要联网。

macOS / Linux：

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python lab.py demo
```

Windows PowerShell（无需修改脚本执行策略）：

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe lab.py demo
```

看到 `PASS` 后打开 `artifacts/demo/runbook.md`。自动演示只对自己创建的合成任务批准一次，退出后临时数据库销毁；每次重跑覆盖这两个 demo 输出。它不会向下一个网页会话塞入历史任务。

## 2. 自己点一遍

运行 `python lab.py serve`，保持终端打开。Windows 可把下文 python 替换成 `.venv\Scripts\python.exe`。浏览器访问 [本机控制台](http://127.0.0.1:8765/)，选择一键登录 operator。只在本机使用演示账号。

| 动作 | 观察点 | 如何判断 |
|---|---|---|
| 选「DB 连接池」，勾选写前审批，ReAct 模式，提交 | 页面出现 waiting_approval | 此时能读到证据，但没有 Runbook 文件 |
| 审批中心 → 确认是本任务的 save_runbook → 批准一次 | 返回故障诊断，等待 completed | 详情有已观测事实、待验证假设和建议；不要选长期允许 |
| 点「查看 Runbook」「校验审计链」 | 参考 [示例](examples/order-runbook.md) | 从 log-001 回到 [日志](../telemetry/service_logs.jsonl)，辨别事实和假设 |
| 选择「零证据弃答测试」，确保目标服务选择自动，改成 Plan，再提交 | completed 但报告已弃答 | 完成的是排查流程，并没有得到根因或写文件 |
| 另开一条需审批的 DB 任务，等到挂起，再取消并点 Clone 恢复 | 新旧 ID 不同，原任务保留 cancelled | 新任务重新请求审批；批准新任务，检查旧任务没有复活 |

默认演示只写本机的 Markdown 文件。数据库与报告位于 `data/local/`；重新打开服务保留记录。停止请在终端按 Ctrl+C。想重置可在停止后将该目录重命名备份，再启动。知识库文件是共享的，网页管理员修改会改变随附的测试语料，实验请在副本进行。

## 3. 90 秒技术走查

1. **0–20 秒**：打开订单任务；指出请求先返回 202，长任务继续执行。展示连接池 50/50 和慢 SQL 两条不同证据。
2. **20–45 秒**：指向待审批的工具名称。此处保存未完成工具批次，不占着执行槽等人。批准一次，观察恢复事件。
3. **45–65 秒**：把报告中的 log-001 和原始日志对照。提问：发布在前、告警在后，就能认定是发布导致的吗？还缺历史基线和对照。
4. **65–90 秒**：提交未知问题，展示弃答。最后解释 rules 只替换决策端；证据、审批、写文件和回放都实际执行。

## 4. 排错

- 找不到模块：确认终端位于根目录，执行 `python -m pip show fastapi`；安装和运行须使用同一解释器。
- 端口占用：`python lab.py serve --port 8877`，浏览器也改到 8877。`/health` 看配置，`/ready` 看依赖可用性。
- SQLite 提示无 FTS5：换用带 FTS5 的 Python 发行版，重建虚拟环境；不要尝试用 pip 安装 sqlite3。
- 等不到报告：检查登录角色、审批中心、任务 ID、是否 Plan 或弃答、是否超预算；若仅错过通知，刷新任务详情核对状态。
- 示例与本地不同：先确认 rules 模式和原始 knowledge、telemetry 文件。切换了数据库后重新登录。
- 网页演示与 `lab.py demo` 相互独立；后者使用临时端口和数据库。合成记录的时间与系统当前时间无关。
