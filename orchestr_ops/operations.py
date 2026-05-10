from __future__ import annotations

import platform
import socket
import time
from typing import Any


ALLOWED_OPERATIONS = {"health_check", "system_info", "service_status", "log_tail_mock"}


async def execute_operation(node_id: str, operation: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    if operation not in ALLOWED_OPERATIONS:
        return {"ok": False, "error": f"operation '{operation}' is not allowed"}

    params = params or {}
    if operation == "health_check":
        return {"ok": True, "node_id": node_id, "status": "healthy", "timestamp": time.time()}
    if operation == "system_info":
        return {
            "ok": True,
            "node_id": node_id,
            "hostname": socket.gethostname(),
            "platform": platform.platform(),
            "python": platform.python_version(),
        }
    if operation == "service_status":
        service = params.get("service", "demo-service")
        return {"ok": True, "node_id": node_id, "service": service, "status": "running"}
    if operation == "log_tail_mock":
        return {
            "ok": True,
            "node_id": node_id,
            "lines": [
                "INFO demo worker heartbeat accepted",
                "INFO task queue idle",
                "INFO mesh link stable",
            ],
        }

    return {"ok": False, "error": "unhandled operation"}

