# orchestr-ops

智能运维原型：Brain 服务提供前端页面和基于 LangChain 的大模型规划能力；Node 服务支持公网 Relay 节点和私网节点反向 WebSocket 接入。Brain 访问任意公网 Relay 节点即可发现并操控该 Relay 管理的分布式节点。

## 快速启动

```bash
uv sync
.venv/bin/python run_brain.py init-config
.venv/bin/python run_brain.py init-blacklist
.venv/bin/python run_brain.py init-security
.venv/bin/python run_node.py init-commands
.venv/bin/python run_node.py --id relay-a --port 9001
```

另开一个终端启动私网节点：

```bash
.venv/bin/python run_node.py --private --id private-b --relay http://127.0.0.1:9001
```

再另开一个终端启动 Brain：

```bash
.venv/bin/python run_brain.py --entry http://127.0.0.1:9001 --port 8000
```

打开：

- Brain 页面：http://127.0.0.1:8000
- Relay API：http://127.0.0.1:9001/node/peers

## 常用命令

```bash
.venv/bin/python run_brain.py --entry http://127.0.0.1:9001
.venv/bin/python run_node.py --id relay-a --port 9001
.venv/bin/python run_node.py --private --id private-b --relay http://127.0.0.1:9001
.venv/bin/python run_brain.py init-blacklist --path config/blacklist.json
.venv/bin/python run_brain.py init-security --path config/security.json
.venv/bin/python run_node.py init-commands --path config/commands.json
```

安装为 editable 后也可以使用自动生成的包装器：

```bash
.venv/bin/orchestr-brain --entry http://127.0.0.1:9001
.venv/bin/orchestr-node --id relay-a --port 9001
.venv/bin/orchestr-node --private --id private-b --relay http://127.0.0.1:9001
```

`run_node.py` 的 `--id` 可以省略；省略时会根据本机机器 ID 生成稳定的 `node-<12位hash>`。需要同时在一台机器上启动多个节点时，仍建议手动指定不同 ID。

## 当前能力

- 节点发现：`GET /api/nodes`
- 节点命名：`PATCH /api/nodes/{node_id}`
- 基于 LangChain 的多步意图规划：`POST /api/intent`
- 计划确认执行：`POST /api/plans/{plan_id}/execute`
- 兼容单任务下发：`POST /api/tasks`
- 聊天记录查询：`GET /api/chat/messages`
- 执行日志查询：`GET /api/logs`
- 知识库：`GET/POST /api/kb`、预览、下载、删除 Markdown 文件
- 内置只读操作：`health_check`、`system_info`、`metrics_snapshot`、`disk_usage`、`memory_usage`、`uptime_info`
- 固定 argv 模板操作：`process_list`、`service_status_shell`、`journal_tail`、`service_reload`、`service_restart`

大模型配置默认生成到 `config/llm.json`，只包含平台、模型和对应 API Key，不写入 URL。也可以用 `api_key_env` 改为从环境变量读取。`config/llm.json` 已加入忽略列表，避免误提交密钥。

安全配置默认生成到 `config/security.json`，同时生成 Brain Ed25519 公私钥。默认 `enabled: false`，本地开发仍走明文；启用后 Brain 与 Node 先握手协商动态会话密钥，POST 请求体、所有响应体和私网 WebSocket 消息体会加密，GET query 参数保持明文。

Brain 负责所有安全边界：规划后由大模型审计是否可自动放行，黑名单防火墙命中时必须人工确认。黑名单配置默认路径为 `config/blacklist.json`。没有白名单配置；一般指令是否自动执行由大模型审计决定，审计失败默认转人工确认。

对话接口只返回计划、审计状态、执行摘要、日志查询条件和 AI 聚合分析，不返回节点群原始执行 JSON。节点收到的指令、执行命令、输出结果、执行时间和耗时通过日志链路入库，在执行日志页面查看。

运维对话输入框支持 `Enter` 发送、`Shift+Enter` 换行。请求处理中发送按钮会切换为停止按钮；停止不会强杀已经下发到节点的当前步骤，只会阻止 Brain 继续下发后续步骤，并返回已完成和已跳过的操作清单。

Brain 采用渐进式诊断链路：先执行解决问题所需的必要操作，再根据结果重新规划下一轮采集，默认最多 3 轮。服务诊断直接使用 `service_status_shell` 获取真实 systemd 状态，不再混用 mock 的 `service_status`；指定服务名时执行 `systemctl status <service>`，未指定具体服务时执行 `systemctl status` 查看整体服务状态。如果服务不存在会停止并解释，如果服务异常再继续采集日志。大模型分析基于命令证据，包括输入参数、实际 argv、returncode、stdout/stderr 摘要和耗时；完整原始输出仍只在日志页面查看。

Node 不做审计或防火墙，只按预定义操作执行。Shell 类操作来自 `config/commands.json` 的固定 argv 模板，不使用 `shell=True`，也不接受任意命令字符串。

知识库使用 Chroma，默认数据目录为 `data/kb`，源 Markdown 文件保存在 `data/kb/sources`，向量库保存在 `data/kb/chroma`。Qwen 配置会使用 DashScope embeddings；`mock` provider 使用本地哈希 embedding，便于开发测试。

Node 和 Relay 的任务状态、待上报日志保存在内存中；Brain 会从公网 Relay 拉取执行日志并写入本地 SQLite，默认路径为 `var/orchestr_ops.sqlite3`。
