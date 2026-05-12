from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket

from .logs import NodeLogBuffer


@dataclass
class NodeState:
    node_id: str
    public_url: str
    public_enabled: bool = True
    commands_config_path: str = "config/commands.json"
    security_config_path: str = "config/security.json"
    members: dict[str, dict[str, Any]] = field(default_factory=dict)
    private_sockets: dict[str, WebSocket] = field(default_factory=dict)
    private_secure_sessions: dict[str, str] = field(default_factory=dict)
    pending_private: dict[str, asyncio.Future] = field(default_factory=dict)
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    logs: NodeLogBuffer = field(default_factory=NodeLogBuffer)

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
