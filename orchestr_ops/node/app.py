from __future__ import annotations

import time
import uuid
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

from orchestr_ops.operations import BUILTIN_OPERATIONS, load_commands_config

from .state import NodeState
from .tasks import run_on_target


def create_node_app(
    node_id: str,
    public_url: str,
    public_enabled: bool = True,
    commands_config_path: str = "config/commands.json",
) -> FastAPI:
    state = NodeState(
        node_id=node_id,
        public_url=public_url.rstrip("/"),
        public_enabled=public_enabled,
        commands_config_path=commands_config_path,
    )
    state.upsert_self()
    app = FastAPI(title=f"orchestr-ops node {node_id}")
    app.state.node_state = state

    @app.get("/node/info")
    async def info() -> dict[str, Any]:
        state.upsert_self()
        return state.members[state.node_id]

    @app.get("/node/operations")
    async def operations() -> dict[str, Any]:
        command_config = load_commands_config(state.commands_config_path)
        configured = command_config.get("operations") or {}
        return {
            "operations": sorted(BUILTIN_OPERATIONS | set(configured)),
            "configured": {
                name: {"description": spec.get("description"), "params": spec.get("params") or {}}
                for name, spec in configured.items()
            },
        }

    @app.get("/node/peers")
    async def peers() -> dict[str, Any]:
        return {"self": state.node_id, "members": sorted(state.members.values(), key=lambda item: item["node_id"])}

    @app.get("/node/logs")
    async def logs(since_id: str | None = None, limit: int = 500, node_id: str | None = None) -> dict[str, Any]:
        safe_limit = max(1, min(limit, 1000))
        return {"self": state.node_id, "logs": state.logs.query(since_id=since_id, limit=safe_limit, node_id=node_id)}

    @app.post("/node/peers")
    async def add_peer(payload: dict[str, Any]) -> dict[str, Any]:
        url = str(payload["address"]).rstrip("/")
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            remote = (await client.get(f"{url}/node/peers")).json()
        for member in remote.get("members", []):
            state.members[member["node_id"]] = member
        return {"ok": True, "members": len(state.members)}

    @app.post("/node/tasks")
    async def create_task(payload: dict[str, Any]) -> dict[str, Any]:
        operation = payload.get("operation")
        command_config = load_commands_config(state.commands_config_path)
        allowed_operations = BUILTIN_OPERATIONS | set(command_config.get("operations") or {})
        if operation not in allowed_operations:
            raise HTTPException(status_code=400, detail=f"operation '{operation}' is not allowed")
        targets = payload.get("target_node_ids") or [state.node_id]
        if targets == ["all"]:
            targets = list(state.members)

        task_id = payload.get("task_id") or str(uuid.uuid4())
        conversation_id = payload.get("conversation_id")
        params = payload.get("params") or {}
        results: dict[str, Any] = {}
        for target in targets:
            results[target] = await run_on_target(state, target, operation, params, task_id, conversation_id)

        task = {
            "task_id": task_id,
            "conversation_id": conversation_id,
            "operation": operation,
            "target_node_ids": targets,
            "status": "completed",
            "created_at": time.time(),
            "results": results,
        }
        state.tasks[task_id] = task
        return task

    @app.get("/node/tasks/{task_id}")
    async def get_task(task_id: str) -> dict[str, Any]:
        if task_id not in state.tasks:
            raise HTTPException(status_code=404, detail="task not found")
        return state.tasks[task_id]

    @app.websocket("/ws/private/{private_node_id}")
    async def private_agent_socket(websocket: WebSocket, private_node_id: str) -> None:
        await websocket.accept()
        state.private_sockets[private_node_id] = websocket
        state.upsert_private(private_node_id)
        try:
            while True:
                message = await websocket.receive_json()
                if message.get("type") == "heartbeat":
                    state.upsert_private(private_node_id)
                elif message.get("type") == "task_result":
                    future = state.pending_private.pop(message["task_id"], None)
                    if future and not future.done():
                        future.set_result(message.get("result"))
                elif message.get("type") == "log_batch":
                    accepted = state.logs.extend(message.get("logs") or [])
                    await websocket.send_json({"type": "log_ack", "log_ids": accepted})
        except WebSocketDisconnect:
            state.private_sockets.pop(private_node_id, None)
            if private_node_id in state.members:
                state.members[private_node_id]["online"] = False

    return app
