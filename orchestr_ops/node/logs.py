from __future__ import annotations

import time
import uuid
from typing import Any


class NodeLogBuffer:
    def __init__(self) -> None:
        self._logs: list[dict[str, Any]] = []
        self._log_ids: set[str] = set()

    def add(self, log: dict[str, Any]) -> None:
        log_id = str(log["log_id"])
        if log_id in self._log_ids:
            return
        self._logs.append(log)
        self._log_ids.add(log_id)

    def extend(self, logs: list[dict[str, Any]]) -> list[str]:
        accepted: list[str] = []
        for log in logs:
            log_id = str(log.get("log_id") or "")
            if not log_id:
                continue
            self.add(log)
            accepted.append(log_id)
        return accepted

    def query(self, *, since_id: str | None = None, limit: int = 500, node_id: str | None = None) -> list[dict[str, Any]]:
        logs = self._logs
        if since_id:
            for index, log in enumerate(logs):
                if log.get("log_id") == since_id:
                    logs = logs[index + 1 :]
                    break
        if node_id:
            logs = [log for log in logs if log.get("node_id") == node_id]
        return logs[-limit:]


def build_execution_log(
    *,
    node_id: str,
    task_id: str,
    operation: str,
    params: dict[str, Any],
    result: dict[str, Any],
    received_at: float,
    started_at: float,
    finished_at: float,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    return {
        "log_id": str(uuid.uuid4()),
        "node_id": node_id,
        "task_id": task_id,
        "conversation_id": conversation_id,
        "operation": operation,
        "params": params,
        "result": result,
        "received_at": received_at,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": round((finished_at - started_at) * 1000, 3),
        "ok": bool(result.get("ok")),
        "error": result.get("error"),
        "created_at": time.time(),
    }
