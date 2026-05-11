from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from .logs import build_execution_log
from orchestr_ops.operations import execute_operation


async def run_private_agent(node_id: str, relay_url: str, commands_config_path: str = "config/commands.json") -> None:
    import websockets

    ws_url = relay_url.rstrip("/").replace("http://", "ws://").replace("https://", "wss://")
    ws_url = f"{ws_url}/ws/private/{node_id}"
    pending_logs: dict[str, dict[str, Any]] = {}
    while True:
        try:
            async with websockets.connect(ws_url, proxy=None) as websocket:
                send_lock = asyncio.Lock()

                async def send_json(payload: dict[str, Any]) -> None:
                    async with send_lock:
                        await websocket.send(json.dumps(payload))

                async def flush_logs() -> None:
                    if pending_logs:
                        await send_json({"type": "log_batch", "logs": list(pending_logs.values())})

                async def retry_logs() -> None:
                    while True:
                        await asyncio.sleep(5.0)
                        await flush_logs()

                retry_task = asyncio.create_task(retry_logs())
                await websocket.send(json.dumps({"type": "heartbeat", "node_id": node_id}))
                await flush_logs()
                try:
                    while True:
                        raw = await websocket.recv()
                        message = json.loads(raw)
                        if message.get("type") == "task":
                            received_at = time.time()
                            started_at = time.time()
                            params = message.get("params") or {}
                            result = await execute_operation(node_id, message["operation"], params, commands_config_path)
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
                    try:
                        await retry_task
                    except asyncio.CancelledError:
                        pass
        except Exception:
            await asyncio.sleep(1.0)
