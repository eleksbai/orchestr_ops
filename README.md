# orchestr-ops

智能运维原型：本地“大脑”提供前端页面和 Mock 大模型推理能力；云端节点采用公网 Relay + 私网节点反向 WebSocket 接入。大脑访问任意公网 Relay 节点即可发现并操控该 Relay 管理的分布式节点。

## 快速启动

```bash
uv sync
.venv/bin/python main.py demo
```

打开：

- Brain 页面：http://127.0.0.1:8000
- Relay API：http://127.0.0.1:9001/node/peers

demo 会启动：

- `relay-a`：公网 Relay 节点，同时可执行本机任务。
- `private-b`、`private-c`：无公网入口的私网节点，主动连入 Relay。

## 常用命令

```bash
.venv/bin/python main.py brain --entry http://127.0.0.1:9001
.venv/bin/python main.py node --id relay-a --port 9001
.venv/bin/python main.py node --private --id private-b --relay http://127.0.0.1:9001
```

安装为 editable 后也可以使用：

```bash
orchestr-ops demo
```

## 首版能力

- 节点发现：`GET /api/nodes`
- 意图规划：`POST /api/intent`
- 任务下发：`POST /api/tasks`
- 白名单操作：`health_check`、`system_info`、`service_status`、`log_tail_mock`

首版不执行任意 Shell 命令，所有节点和任务状态都保存在内存中。
