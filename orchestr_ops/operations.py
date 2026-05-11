from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shutil
import socket
import time
from pathlib import Path
from typing import Any


BUILTIN_OPERATIONS = {
    "health_check",
    "system_info",
    "metrics_snapshot",
    "disk_usage",
    "memory_usage",
    "uptime_info",
    "service_status",
    "log_tail_mock",
}

DEFAULT_COMMANDS_CONFIG: dict[str, Any] = {
    "operations": {
        "process_list": {
            "description": "List top processes by CPU and memory",
            "argv": ["ps", "-eo", "pid,ppid,comm,%cpu,%mem,etime", "--sort=-%cpu"],
            "timeout_seconds": 8,
            "max_output_chars": 12000,
        },
        "service_status_shell": {
            "description": "Read service status through systemctl",
            "argv": ["systemctl", "status", "{service}"],
            "timeout_seconds": 8,
            "max_output_chars": 4000,
            "params": {"service": {"pattern": r"^[A-Za-z0-9_.@:-]+$", "required": False}},
        },
        "journal_tail": {
            "description": "Read recent journal lines for a service",
            "argv": ["journalctl", "-u", "{service}", "-n", "{lines}", "--no-pager"],
            "timeout_seconds": 10,
            "max_output_chars": 12000,
            "params": {
                "service": {"pattern": r"^[A-Za-z0-9_.@:-]+$", "required": True},
                "lines": {"type": "int", "min": 1, "max": 200, "default": 50},
            },
        },
        "service_reload": {
            "description": "Reload a service through systemctl",
            "argv": ["systemctl", "reload", "{service}"],
            "timeout_seconds": 15,
            "max_output_chars": 4000,
            "params": {"service": {"pattern": r"^[A-Za-z0-9_.@:-]+$", "required": True}},
        },
        "service_restart": {
            "description": "Restart a service through systemctl",
            "argv": ["systemctl", "restart", "{service}"],
            "timeout_seconds": 30,
            "max_output_chars": 4000,
            "params": {"service": {"pattern": r"^[A-Za-z0-9_.@:-]+$", "required": True}},
        },
    }
}

COMMANDS_CONFIG_PATH = Path(os.getenv("ORCHESTR_OPS_COMMANDS_CONFIG", "config/commands.json"))
ALLOWED_OPERATIONS = BUILTIN_OPERATIONS | set(DEFAULT_COMMANDS_CONFIG["operations"])
PARAM_ALIASES = {
    "service": ("service", "service_name", "unit", "unit_name"),
    "lines": ("lines", "line_count", "limit"),
}


async def execute_operation(
    node_id: str,
    operation: str,
    params: dict[str, Any] | None = None,
    commands_config_path: str | Path | None = None,
) -> dict[str, Any]:
    commands_config = load_commands_config(commands_config_path or COMMANDS_CONFIG_PATH)
    allowed_operations = BUILTIN_OPERATIONS | set(commands_config.get("operations") or {})
    if operation not in allowed_operations:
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
    if operation == "metrics_snapshot":
        return {
            "ok": True,
            "node_id": node_id,
            "cpu": cpu_snapshot(),
            "memory": memory_snapshot(),
            "disk": disk_snapshot(params.get("path") or "/"),
            "uptime": uptime_snapshot(),
        }
    if operation == "disk_usage":
        return {"ok": True, "node_id": node_id, "disk": disk_snapshot(params.get("path") or "/")}
    if operation == "memory_usage":
        return {"ok": True, "node_id": node_id, "memory": memory_snapshot()}
    if operation == "uptime_info":
        return {"ok": True, "node_id": node_id, "uptime": uptime_snapshot()}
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
    if operation in (commands_config.get("operations") or {}):
        return await execute_configured_command(node_id, operation, params, commands_config["operations"][operation])

    return {"ok": False, "error": "unhandled operation"}


def load_commands_config(path: str | Path) -> dict[str, Any]:
    config_path = Path(path)
    if not config_path.exists():
        return DEFAULT_COMMANDS_CONFIG
    loaded = json.loads(config_path.read_text())
    operations = dict(DEFAULT_COMMANDS_CONFIG["operations"])
    operations.update(loaded.get("operations") or {})
    return {"operations": operations}


def write_default_commands_config(path: str | Path, *, force: bool = False) -> Path:
    config_path = Path(path)
    if config_path.exists() and not force:
        raise FileExistsError(f"commands config already exists: {config_path}")
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(DEFAULT_COMMANDS_CONFIG, ensure_ascii=False, indent=2) + "\n")
    return config_path


async def execute_configured_command(
    node_id: str, operation: str, params: dict[str, Any], spec: dict[str, Any]
) -> dict[str, Any]:
    try:
        argv = render_argv(spec.get("argv") or [], params, spec.get("params") or {})
    except ValueError as exc:
        return {"ok": False, "node_id": node_id, "operation": operation, "error": str(exc)}
    if not argv:
        return {"ok": False, "node_id": node_id, "operation": operation, "error": "empty argv template"}

    started_at = time.time()
    timeout = float(spec.get("timeout_seconds") or 10)
    max_output_chars = int(spec.get("max_output_chars") or 12000)
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        return {
            "ok": False,
            "node_id": node_id,
            "operation": operation,
            "argv": argv,
            "error": f"command timed out after {timeout:g}s",
            "duration_ms": round((time.time() - started_at) * 1000, 2),
        }
    except FileNotFoundError as exc:
        return {"ok": False, "node_id": node_id, "operation": operation, "argv": argv, "error": str(exc)}

    stdout = stdout_bytes.decode(errors="replace")[:max_output_chars]
    stderr = stderr_bytes.decode(errors="replace")[:max_output_chars]
    return {
        "ok": process.returncode == 0,
        "node_id": node_id,
        "operation": operation,
        "argv": argv,
        "returncode": process.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "duration_ms": round((time.time() - started_at) * 1000, 2),
    }


def render_argv(argv_template: list[Any], params: dict[str, Any], param_specs: dict[str, Any]) -> list[str]:
    values = {
        name: normalize_command_param(name, get_param_value(params, name), spec)
        for name, spec in param_specs.items()
    }
    rendered: list[str] = []
    for item in argv_template:
        text = str(item)
        for name, value in values.items():
            if value == "" and text == "{" + name + "}":
                text = ""
                continue
            text = text.replace("{" + name + "}", value)
        if text == "":
            continue
        if "{" in text or "}" in text:
            raise ValueError(f"unresolved argv placeholder: {text}")
        rendered.append(text)
    return rendered


def get_param_value(params: dict[str, Any], name: str) -> Any:
    for key in PARAM_ALIASES.get(name, (name,)):
        if key in params and params[key] not in (None, ""):
            return params[key]
    return None


def normalize_command_param(name: str, value: Any, spec: dict[str, Any]) -> str:
    if value is None or value == "":
        if spec.get("required"):
            raise ValueError(f"param '{name}' is required")
        value = spec.get("default")
    if value is None:
        return ""
    if spec.get("type") == "int":
        try:
            int_value = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"param '{name}' must be an integer") from exc
        min_value = spec.get("min")
        max_value = spec.get("max")
        if min_value is not None and int_value < int(min_value):
            raise ValueError(f"param '{name}' must be >= {min_value}")
        if max_value is not None and int_value > int(max_value):
            raise ValueError(f"param '{name}' must be <= {max_value}")
        return str(int_value)

    text = str(value or "")
    pattern = spec.get("pattern")
    if pattern and not re.fullmatch(str(pattern), text):
        raise ValueError(f"param '{name}' has invalid value")
    return text


def cpu_snapshot() -> dict[str, Any]:
    load_avg = os.getloadavg() if hasattr(os, "getloadavg") else (None, None, None)
    cpu_count = os.cpu_count() or 1
    return {
        "count": cpu_count,
        "load_1m": load_avg[0],
        "load_5m": load_avg[1],
        "load_15m": load_avg[2],
        "load_1m_per_cpu": round(load_avg[0] / cpu_count, 4) if load_avg[0] is not None else None,
    }


def memory_snapshot() -> dict[str, Any]:
    info = parse_meminfo()
    total = info.get("MemTotal", 0)
    available = info.get("MemAvailable", 0)
    used = max(total - available, 0)
    return {
        "total_bytes": total,
        "available_bytes": available,
        "used_bytes": used,
        "used_percent": round((used / total) * 100, 2) if total else None,
    }


def disk_snapshot(path: str = "/") -> dict[str, Any]:
    usage = shutil.disk_usage(path)
    return {
        "path": path,
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "used_percent": round((usage.used / usage.total) * 100, 2) if usage.total else None,
    }


def uptime_snapshot() -> dict[str, Any]:
    uptime_path = Path("/proc/uptime")
    if not uptime_path.exists():
        return {"seconds": None}
    seconds = float(uptime_path.read_text().split()[0])
    return {"seconds": seconds, "days": round(seconds / 86400, 2)}


def parse_meminfo() -> dict[str, int]:
    path = Path("/proc/meminfo")
    if not path.exists():
        return {}
    result: dict[str, int] = {}
    for line in path.read_text().splitlines():
        key, _, rest = line.partition(":")
        value = rest.strip().split()[0]
        if value.isdigit():
            result[key] = int(value) * 1024
    return result
