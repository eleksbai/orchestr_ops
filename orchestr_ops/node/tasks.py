from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from orchestr_ops.operations import execute_operation

from .logs import build_execution_log
from .state import NodeState


async def run_on_target(
    state: NodeState,
    target: str,
    operation: str,
    params: dict[str, Any],
    task_id: str,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    if target == state.node_id:
        received_at = time.time()
        started_at = time.time()
        result = await execute_operation(state.node_id, operation, params, state.commands_config_path)
        finished_at = time.time()
        state.logs.add(
            build_execution_log(
                node_id=state.node_id,
                task_id=task_id,
                operation=operation,
                params=params,
                result=result,
                received_at=received_at,
                started_at=started_at,
                finished_at=finished_at,
                conversation_id=conversation_id,
            )
        )
        return result

    if target in state.private_sockets:
        websocket = state.private_sockets[target]
        future = asyncio.get_running_loop().create_future()
        state.pending_private[task_id] = future
        await websocket.send_json(
            {
                "type": "task",
                "task_id": task_id,
                "conversation_id": conversation_id,
                "operation": operation,
                "params": params,
            }
        )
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
            json={
                "task_id": task_id,
                "conversation_id": conversation_id,
                "operation": operation,
                "target_node_ids": [target],
                "params": params,
            },
        )
        response.raise_for_status()
        forwarded = response.json()
    return forwarded["results"].get(target, {"ok": False, "error": "missing forwarded result"})
