from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

NODE_STALE_SECONDS = 5 * 60
_UNSET = object()


class LogStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        return connection

    def _init_db(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS execution_logs (
                    log_id TEXT PRIMARY KEY,
                    node_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    conversation_id TEXT,
                    operation TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    received_at REAL NOT NULL,
                    started_at REAL NOT NULL,
                    finished_at REAL NOT NULL,
                    duration_ms REAL NOT NULL,
                    ok INTEGER NOT NULL,
                    error TEXT,
                    created_at REAL NOT NULL
                )
                """
            )
            connection.execute("CREATE INDEX IF NOT EXISTS idx_execution_logs_node_id ON execution_logs(node_id)")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_execution_logs_conversation_id ON execution_logs(conversation_id)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_execution_logs_started_at ON execution_logs(started_at)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_messages (
                    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            connection.execute("CREATE INDEX IF NOT EXISTS idx_chat_messages_created_at ON chat_messages(created_at)")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_chat_messages_conversation_id ON chat_messages(conversation_id)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS nodes (
                    node_id TEXT PRIMARY KEY,
                    display_name TEXT,
                    address TEXT,
                    public_enabled INTEGER NOT NULL,
                    relay_id TEXT,
                    online INTEGER NOT NULL,
                    favorite INTEGER NOT NULL DEFAULT 0,
                    first_seen REAL NOT NULL,
                    last_seen REAL NOT NULL
                )
                """
            )
            connection.execute("CREATE INDEX IF NOT EXISTS idx_nodes_display_name ON nodes(display_name)")

    def upsert_nodes(self, nodes: list[dict[str, Any]]) -> None:
        now = time.time()
        with self._connect() as connection:
            for node in nodes:
                node_id = str(node.get("node_id") or "")
                if not node_id:
                    continue
                existing = connection.execute(
                    "SELECT first_seen, display_name, favorite FROM nodes WHERE node_id = ?",
                    (node_id,),
                ).fetchone()
                first_seen = existing["first_seen"] if existing else now
                display_name = existing["display_name"] if existing else None
                favorite = existing["favorite"] if existing else 0
                connection.execute(
                    """
                    INSERT INTO nodes (
                        node_id, display_name, address, public_enabled, relay_id,
                        online, favorite, first_seen, last_seen
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(node_id) DO UPDATE SET
                        address = excluded.address,
                        public_enabled = excluded.public_enabled,
                        relay_id = excluded.relay_id,
                        online = excluded.online,
                        last_seen = excluded.last_seen
                    """,
                    (
                        node_id,
                        display_name,
                        node.get("address"),
                        1 if node.get("public_enabled") else 0,
                        node.get("relay_id"),
                        1 if node.get("online") else 0,
                        favorite,
                        first_seen,
                        float(node.get("last_seen") or now),
                    ),
                )

    def update_node_settings(
        self,
        node_id: str,
        *,
        display_name: Any = _UNSET,
        favorite: Any = _UNSET,
    ) -> dict[str, Any]:
        now = time.time()
        updates: list[str] = []
        values: list[Any] = []
        if display_name is not _UNSET:
            clean_name = (str(display_name) if display_name is not None else "").strip() or None
            updates.append("display_name = ?")
            values.append(clean_name)
        if favorite is not _UNSET:
            updates.append("favorite = ?")
            values.append(1 if favorite else 0)
        with self._connect() as connection:
            existing = connection.execute("SELECT node_id FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
            if existing:
                if updates:
                    connection.execute(f"UPDATE nodes SET {', '.join(updates)} WHERE node_id = ?", (*values, node_id))
            else:
                clean_name = None
                if display_name is not _UNSET:
                    clean_name = (str(display_name) if display_name is not None else "").strip() or None
                clean_favorite = 1 if favorite else 0 if favorite is not _UNSET else 0
                connection.execute(
                    """
                    INSERT INTO nodes (
                        node_id, display_name, address, public_enabled, relay_id,
                        online, favorite, first_seen, last_seen
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (node_id, clean_name, None, 0, None, 0, clean_favorite, now, now),
                )
        return self.get_node(node_id)

    def update_node_display_name(self, node_id: str, display_name: str | None) -> dict[str, Any]:
        return self.update_node_settings(node_id, display_name=display_name)

    def list_nodes(self) -> list[dict[str, Any]]:
        cutoff = time.time() - NODE_STALE_SECONDS
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM nodes
                WHERE favorite = 1 OR last_seen >= ?
                ORDER BY favorite DESC, CASE WHEN last_seen >= ? THEN 1 ELSE 0 END DESC,
                         COALESCE(NULLIF(display_name, ''), node_id) COLLATE NOCASE, node_id
                """,
                (cutoff, cutoff),
            ).fetchall()
        return [self._row_to_node(row, cutoff=cutoff) for row in rows]

    def get_node(self, node_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
        if row is None:
            raise KeyError(node_id)
        return self._row_to_node(row, cutoff=time.time() - NODE_STALE_SECONDS)

    def insert_many(self, logs: list[dict[str, Any]]) -> int:
        rows = [
            (
                log["log_id"],
                log["node_id"],
                log["task_id"],
                log.get("conversation_id"),
                log["operation"],
                json.dumps(log.get("params") or {}, ensure_ascii=False),
                json.dumps(log.get("result") or {}, ensure_ascii=False),
                float(log["received_at"]),
                float(log["started_at"]),
                float(log["finished_at"]),
                float(log["duration_ms"]),
                1 if log.get("ok") else 0,
                log.get("error"),
                float(log.get("created_at") or log["finished_at"]),
            )
            for log in logs
        ]
        with self._connect() as connection:
            before = connection.total_changes
            connection.executemany(
                """
                INSERT OR IGNORE INTO execution_logs (
                    log_id, node_id, task_id, conversation_id, operation, params_json, result_json,
                    received_at, started_at, finished_at, duration_ms, ok, error, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            return connection.total_changes - before

    def query(
        self,
        *,
        node_id: str | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        q: str | None = None,
        conversation_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if node_id:
            clauses.append("(l.node_id LIKE ? OR n.display_name LIKE ?)")
            pattern = f"%{node_id}%"
            values.extend([pattern, pattern])
        if start_time is not None:
            clauses.append("l.started_at >= ?")
            values.append(start_time)
        if end_time is not None:
            clauses.append("l.started_at <= ?")
            values.append(end_time)
        if conversation_id:
            clauses.append("l.conversation_id = ?")
            values.append(conversation_id)
        if q:
            clauses.append(
                """
                (
                    l.node_id LIKE ? OR n.display_name LIKE ? OR l.task_id LIKE ? OR l.conversation_id LIKE ? OR
                    l.operation LIKE ? OR l.params_json LIKE ? OR l.result_json LIKE ? OR l.error LIKE ?
                )
                """
            )
            pattern = f"%{q}%"
            values.extend([pattern, pattern, pattern, pattern, pattern, pattern, pattern, pattern])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(limit)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT
                    l.log_id,
                    l.node_id,
                    n.display_name,
                    l.task_id,
                    l.conversation_id,
                    l.operation,
                    l.params_json,
                    l.result_json,
                    l.received_at,
                    l.started_at,
                    l.finished_at,
                    l.duration_ms,
                    l.ok,
                    l.error,
                    l.created_at
                FROM execution_logs l
                LEFT JOIN nodes n ON n.node_id = l.node_id
                {where}
                ORDER BY l.started_at DESC
                LIMIT ?
                """,
                values,
            ).fetchall()
        return [self._row_to_log(row) for row in rows]

    def add_chat_message(
        self, *, conversation_id: str, role: str, content: str, payload: dict[str, Any], created_at: float
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO chat_messages (conversation_id, role, content, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (conversation_id, role, content, json.dumps(payload, ensure_ascii=False), created_at),
            )

    def chat_messages(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM chat_messages
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "message_id": row["message_id"],
                "conversation_id": row["conversation_id"],
                "role": row["role"],
                "content": row["content"],
                "payload": json.loads(row["payload_json"]),
                "created_at": row["created_at"],
            }
            for row in reversed(rows)
        ]

    @staticmethod
    def _row_to_log(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "log_id": row["log_id"],
            "node_id": row["node_id"],
            "display_name": row["display_name"],
            "task_id": row["task_id"],
            "conversation_id": row["conversation_id"],
            "operation": row["operation"],
            "params": json.loads(row["params_json"]),
            "result": json.loads(row["result_json"]),
            "received_at": row["received_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "duration_ms": row["duration_ms"],
            "ok": bool(row["ok"]),
            "error": row["error"],
            "created_at": row["created_at"],
        }

    @staticmethod
    def _row_to_node(row: sqlite3.Row, *, cutoff: float | None = None) -> dict[str, Any]:
        online = bool(row["online"])
        if cutoff is not None:
            online = float(row["last_seen"]) >= cutoff
        return {
            "node_id": row["node_id"],
            "display_name": row["display_name"],
            "address": row["address"],
            "public_enabled": bool(row["public_enabled"]),
            "relay_id": row["relay_id"],
            "online": online,
            "favorite": bool(row["favorite"]),
            "first_seen": row["first_seen"],
            "last_seen": row["last_seen"],
        }
