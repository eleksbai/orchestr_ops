from __future__ import annotations

import hashlib
import uuid
from pathlib import Path


def default_node_id() -> str:
    raw_id = read_machine_id()
    digest = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:12]
    return f"node-{digest}"


def read_machine_id() -> str:
    for path in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
        try:
            value = path.read_text().strip()
        except OSError:
            continue
        if value:
            return value
    return str(uuid.getnode())
