# orchestr-ops

智能运维原型：Brain 服务提供前端页面和基于 LangChain 的大模型规划能力；Node 服务支持公网 Relay 节点和私网节点反向 WebSocket 接入。Brain 访问任意公网 Relay 节点即可发现并操控该 Relay 管理的分布式节点。

## 快速启动

```bash
uv sync
.venv/bin/python run_brain.py init-config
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
```

安装为 editable 后也可以使用自动生成的包装器：

```bash
.venv/bin/orchestr-brain --entry http://127.0.0.1:9001
.venv/bin/orchestr-node --id relay-a --port 9001
.venv/bin/orchestr-node --private --id private-b --relay http://127.0.0.1:9001
```

`run_node.py` 的 `--id` 可以省略；省略时会根据本机机器 ID 生成稳定的 `node-<12位hash>`。需要同时在一台机器上启动多个节点时，仍建议手动指定不同 ID。

## 首版能力

- 节点发现：`GET /api/nodes`
- 节点命名：`PATCH /api/nodes/{node_id}`
- 基于 LangChain 的意图规划：`POST /api/intent`
- 确认后任务下发：`POST /api/tasks`
- 聊天记录查询：`GET /api/chat/messages`
- 执行日志查询：`GET /api/logs`
- 白名单操作：`health_check`、`system_info`、`service_status`、`log_tail_mock`

大模型配置默认生成到 `config/llm.json`，只包含平台、模型和对应 API Key，不写入 URL。也可以用 `api_key_env` 改为从环境变量读取。`config/llm.json` 已加入忽略列表，避免误提交密钥。

首版不执行任意 Shell 命令。Node 和 Relay 的任务状态、待上报日志保存在内存中；Brain 会从公网 Relay 拉取执行日志并写入本地 SQLite，默认路径为 `var/orchestr_ops.sqlite3`。
