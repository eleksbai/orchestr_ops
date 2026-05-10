from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

from .operations import ALLOWED_OPERATIONS, execute_operation


@dataclass
class NodeState:
    node_id: str
    public_url: str
    public_enabled: bool = True
    members: dict[str, dict[str, Any]] = field(default_factory=dict)
    private_sockets: dict[str, WebSocket] = field(default_factory=dict)
    pending_private: dict[str, asyncio.Future] = field(default_factory=dict)
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)

    def upsert_self(self) -> None:
        self.members[self.node_id] = {
            "node_id": self.node_id,
            "address": self.public_url if self.public_enabled else None,
            "public_enabled": self.public_enabled,
            "relay_id": self.node_id if self.public_enabled else None,
            "online": True,
            "last_seen": time.time(),
        }

    def upsert_private(self, node_id: str) -> None:
        self.members[node_id] = {
            "node_id": node_id,
            "address": None,
            "public_enabled": False,
            "relay_id": self.node_id,
            "online": True,
            "last_seen": time.time(),
        }


def create_node_app(node_id: str, public_url: str, public_enabled: bool = True) -> FastAPI:
    state = NodeState(node_id=node_id, public_url=public_url.rstrip("/"), public_enabled=public_enabled)
    state.upsert_self()
    app = FastAPI(title=f"orchestr-ops node {node_id}")
    app.state.node_state = state

    @app.get("/node/info")
    async def info() -> dict[str, Any]:
        state.upsert_self()
        return state.members[state.node_id]

    @app.get("/node/peers")
    async def peers() -> dict[str, Any]:
        return {"self": state.node_id, "members": sorted(state.members.values(), key=lambda item: item["node_id"])}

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
        if operation not in ALLOWED_OPERATIONS:
            raise HTTPException(status_code=400, detail=f"operation '{operation}' is not allowed")
        targets = payload.get("target_node_ids") or [state.node_id]
        if targets == ["all"]:
            targets = list(state.members)

        task_id = payload.get("task_id") or str(uuid.uuid4())
        params = payload.get("params") or {}
        results: dict[str, Any] = {}
        for target in targets:
            results[target] = await run_on_target(state, target, operation, params, task_id)

        task = {
            "task_id": task_id,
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
        except WebSocketDisconnect:
            state.private_sockets.pop(private_node_id, None)
            if private_node_id in state.members:
                state.members[private_node_id]["online"] = False

    return app


async def run_on_target(
    state: NodeState, target: str, operation: str, params: dict[str, Any], task_id: str
) -> dict[str, Any]:
    if target == state.node_id:
        return await execute_operation(state.node_id, operation, params)

    if target in state.private_sockets:
        websocket = state.private_sockets[target]
        future = asyncio.get_running_loop().create_future()
        state.pending_private[task_id] = future
        await websocket.send_json({"type": "task", "task_id": task_id, "operation": operation, "params": params})
        try:
            return await asyncio.wait_for(future, timeout=10)
        except TimeoutError:
            state.pending_private.pop(task_id, None)
            return {"ok": False, "error": "private node timed out"}

    member = state.members.get(target)
    if not member:
        return {"ok": False, "error": "unknown node"}

    relay_id = member.get("relay_id")
    relay = state.members.get(relay_id) if relay_id else member
    relay_address = relay.get("address") if relay else None
    if not relay_address:
        return {"ok": False, "error": "target has no reachable relay"}

    async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
        response = await client.post(
            f"{relay_address.rstrip('/')}/node/tasks",
            json={"task_id": task_id, "operation": operation, "target_node_ids": [target], "params": params},
        )
        response.raise_for_status()
        forwarded = response.json()
    return forwarded["results"].get(target, {"ok": False, "error": "missing forwarded result"})


async def run_private_agent(node_id: str, relay_url: str) -> None:
    import websockets

    ws_url = relay_url.rstrip("/").replace("http://", "ws://").replace("https://", "wss://")
    ws_url = f"{ws_url}/ws/private/{node_id}"
    while True:
        try:
            async with websockets.connect(ws_url, proxy=None) as websocket:
                await websocket.send(json.dumps({"type": "heartbeat", "node_id": node_id}))
                while True:
                    raw = await websocket.recv()
                    message = json.loads(raw)
                    if message.get("type") == "task":
                        result = await execute_operation(node_id, message["operation"], message.get("params") or {})
                        await websocket.send(
                            json.dumps({"type": "task_result", "task_id": message["task_id"], "result": result})
                        )
        except Exception:
            await asyncio.sleep(1.0)
