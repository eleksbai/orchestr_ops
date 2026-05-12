from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from .logs import build_execution_log
from orchestr_ops.operations import execute_operation
from orchestr_ops.security import PrivateAgentSecurity


async def run_private_agent(
    node_id: str,
    relay_url: str,
    commands_config_path: str = "config/commands.json",
    security_config_path: str = "config/security.json",
) -> None:
    import websockets

    ws_url = relay_url.rstrip("/").replace("http://", "ws://").replace("https://", "wss://")
    ws_url = f"{ws_url}/ws/private/{node_id}"
    pending_logs: dict[str, dict[str, Any]] = {}
    while True:
        try:
            async with websockets.connect(ws_url, proxy=None) as websocket:
                send_lock = asyncio.Lock()
                security = PrivateAgentSecurity(security_config_path)

                async def send_json(payload: dict[str, Any]) -> None:
                    if security.enabled:
                        payload = security.encrypt_message(payload)
                    async with send_lock:
                        await websocket.send(json.dumps(payload))

                async def send_heartbeats() -> None:
                    while True:
                        await asyncio.sleep(15.0)
                        await send_json({"type": "heartbeat", "node_id": node_id})

                async def flush_logs() -> None:
                    if pending_logs:
                        await send_json({"type": "log_batch", "logs": list(pending_logs.values())})

                async def retry_logs() -> None:
                    while True:
                        await asyncio.sleep(5.0)
                        await flush_logs()

                retry_task = asyncio.create_task(retry_logs())
                heartbeat_task = asyncio.create_task(send_heartbeats())
                if security.enabled:
                    await websocket.send(json.dumps(security.create_peer_handshake()))
                    response = json.loads(await websocket.recv())
                    security.accept_peer_handshake(response)
                await send_json({"type": "heartbeat", "node_id": node_id})
                await flush_logs()
                try:
                    while True:
                        raw = await websocket.recv()
                        message = json.loads(raw)
                        if security.enabled:
                            message = security.decrypt_message(message)
                        if message.get("type") == "task":
                            received_at = time.time()
                            started_at = time.time()
                            params = message.get("params") or {}
                            try:
                                if security.enabled:
                                    security.verify_task(message)
                                result = await execute_operation(node_id, message["operation"], params, commands_config_path)
                            except ValueError as exc:
                                result = {"ok": False, "node_id": node_id, "operation": message.get("operation"), "error": str(exc)}
                            finished_at = time.time()
                            log = build_execution_log(
                                node_id=node_id,
                                task_id=message["task_id"],
                                operation=message["operation"],
                                params=params,
                                result=result,
                                received_at=received_at,
                                started_at=started_at,
                                finished_at=finished_at,
                                conversation_id=message.get("conversation_id"),
                            )
                            pending_logs[log["log_id"]] = log
                            await send_json({"type": "task_result", "task_id": message["task_id"], "result": result})
                            await flush_logs()
                        elif message.get("type") == "log_ack":
                            for log_id in message.get("log_ids") or []:
                                pending_logs.pop(log_id, None)
                finally:
                    retry_task.cancel()
                    heartbeat_task.cancel()
                    try:
                        await retry_task
                    except asyncio.CancelledError:
                        pass
                    try:
                        await heartbeat_task
                    except asyncio.CancelledError:
                        pass
        except Exception:
            await asyncio.sleep(1.0)
