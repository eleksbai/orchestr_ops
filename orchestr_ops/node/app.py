from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import time
import uuid
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect

from orchestr_ops.operations import BUILTIN_OPERATIONS, load_commands_config
from orchestr_ops.security import NodeSecurity, PeerClientSecurity

from .state import NodeState
from .tasks import run_on_target


def create_node_app(
    node_id: str,
    public_url: str,
    public_enabled: bool = True,
    commands_config_path: str = "config/commands.json",
    security_config_path: str = "config/security.json",
) -> FastAPI:
    state = NodeState(
        node_id=node_id,
        public_url=public_url.rstrip("/"),
        public_enabled=public_enabled,
        commands_config_path=commands_config_path,
        security_config_path=security_config_path,
    )
    security = NodeSecurity(security_config_path)
    state.upsert_self()
    async def heartbeat_loop() -> None:
        while True:
            state.upsert_self()
            await asyncio.sleep(15)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.node_state = state
        app.state.heartbeat_task = asyncio.create_task(heartbeat_loop())
        try:
            yield
        finally:
            task = app.state.heartbeat_task
            app.state.heartbeat_task = None
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(title=f"orchestr-ops node {node_id}", lifespan=lifespan)
    app.state.node_state = state
    app.state.security = security
    app.state.heartbeat_task = None

    def decrypt_request(payload: dict[str, Any]) -> dict[str, Any]:
        if not security.enabled:
            return payload
        try:
            return security.decrypt_envelope(payload)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    def encrypt_response(payload: dict[str, Any], session_id: str | None) -> dict[str, Any]:
        if not security.enabled:
            return payload
        if not session_id:
            raise HTTPException(status_code=401, detail="secure session required")
        try:
            return security.encrypt_for_session(session_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    def peer_payload() -> dict[str, Any]:
        state.upsert_self()
        return {"self": state.node_id, "members": sorted(state.members.values(), key=lambda item: item["node_id"])}

    def operations_payload() -> dict[str, Any]:
        command_config = load_commands_config(state.commands_config_path)
        configured = command_config.get("operations") or {}
        return {
            "operations": sorted(BUILTIN_OPERATIONS | set(configured)),
            "configured": {
                name: {"description": spec.get("description"), "params": spec.get("params") or {}}
                for name, spec in configured.items()
            },
        }

    async def task_payload(payload: dict[str, Any]) -> dict[str, Any]:
        if security.enabled:
            try:
                security.verify_task(payload)
            except ValueError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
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
            results[target] = await run_on_target(
                state,
                target,
                operation,
                params,
                task_id,
                conversation_id,
                auth=payload.get("auth"),
                security=security,
            )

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

    @app.get("/node/info")
    async def info(x_orchestr_session: str | None = Header(default=None)) -> dict[str, Any]:
        state.upsert_self()
        return encrypt_response(state.members[state.node_id], x_orchestr_session)

    @app.post("/node/security/handshake")
    async def security_handshake(payload: dict[str, Any]) -> dict[str, Any]:
        if not security.enabled:
            raise HTTPException(status_code=404, detail="security is disabled")
        try:
            return security.accept_handshake(payload)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    @app.post("/node/security/peer-handshake")
    async def security_peer_handshake(payload: dict[str, Any]) -> dict[str, Any]:
        if not security.enabled:
            raise HTTPException(status_code=404, detail="security is disabled")
        try:
            return security.accept_peer_handshake(payload)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    @app.get("/node/operations")
    async def operations(x_orchestr_session: str | None = Header(default=None)) -> dict[str, Any]:
        return encrypt_response(operations_payload(), x_orchestr_session)

    @app.get("/node/peers")
    async def peers(x_orchestr_session: str | None = Header(default=None)) -> dict[str, Any]:
        return encrypt_response(peer_payload(), x_orchestr_session)

    @app.get("/node/logs")
    async def logs(
        since_id: str | None = None,
        limit: int = 500,
        node_id: str | None = None,
        x_orchestr_session: str | None = Header(default=None),
    ) -> dict[str, Any]:
        safe_limit = max(1, min(limit, 1000))
        return encrypt_response(
            {"self": state.node_id, "logs": state.logs.query(since_id=since_id, limit=safe_limit, node_id=node_id)},
            x_orchestr_session,
        )

    @app.post("/node/peers")
    async def add_peer(payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id") or "") if security.enabled else None
        decrypted = decrypt_request(payload)
        url = str(decrypted["address"]).rstrip("/")
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            if security.enabled:
                peer = PeerClientSecurity(security_config_path)
                handshake = await client.post(f"{url}/node/security/peer-handshake", json=peer.create_handshake())
                handshake.raise_for_status()
                peer.accept_handshake(handshake.json())
                response = await client.get(f"{url}/node/peers", headers={"X-Orchestr-Session": str(peer.session_id)})
                response.raise_for_status()
                remote = peer.decrypt_response(response.json())
            else:
                remote = (await client.get(f"{url}/node/peers")).json()
        for member in remote.get("members", []):
            state.members[member["node_id"]] = member
        return encrypt_response({"ok": True, "members": len(state.members)}, session_id)

    @app.post("/node/tasks")
    async def create_task(payload: dict[str, Any]) -> dict[str, Any]:
        session_id = str(payload.get("session_id") or "") if security.enabled else None
        decrypted = decrypt_request(payload)
        return encrypt_response(await task_payload(decrypted), session_id)

    @app.get("/node/tasks/{task_id}")
    async def get_task(task_id: str, x_orchestr_session: str | None = Header(default=None)) -> dict[str, Any]:
        if task_id not in state.tasks:
            raise HTTPException(status_code=404, detail="task not found")
        return encrypt_response(state.tasks[task_id], x_orchestr_session)

    @app.websocket("/ws/private/{private_node_id}")
    async def private_agent_socket(websocket: WebSocket, private_node_id: str) -> None:
        await websocket.accept()
        state.private_sockets[private_node_id] = websocket
        state.upsert_private(private_node_id)
        try:
            while True:
                message = await websocket.receive_json()
                if security.enabled and message.get("type") == "secure_peer_handshake":
                    response = security.accept_peer_handshake(message)
                    state.private_secure_sessions[private_node_id] = str(response["session_id"])
                    await websocket.send_json(response)
                    continue
                if security.enabled:
                    if "secure" not in message:
                        await websocket.close(code=1008)
                        break
                    message = security.decrypt_envelope(message["secure"])
                if message.get("type") == "heartbeat":
                    state.upsert_private(private_node_id)
                elif message.get("type") == "task_result":
                    future = state.pending_private.pop(message["task_id"], None)
                    if future and not future.done():
                        future.set_result(message.get("result"))
                elif message.get("type") == "log_batch":
                    accepted = state.logs.extend(message.get("logs") or [])
                    response = {"type": "log_ack", "log_ids": accepted}
                    if security.enabled:
                        session_id = state.private_secure_sessions.get(private_node_id)
                        if not session_id:
                            await websocket.close(code=1008)
                            break
                        response = {"secure": security.encrypt_for_session(session_id, response)}
                    await websocket.send_json(response)
        except WebSocketDisconnect:
            state.private_sockets.pop(private_node_id, None)
            state.private_secure_sessions.pop(private_node_id, None)
            if private_node_id in state.members:
                state.members[private_node_id]["online"] = False

    return app
