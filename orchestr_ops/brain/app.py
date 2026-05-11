from __future__ import annotations

from pathlib import Path
import time
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

from orchestr_ops.llm import ConfiguredLLMPlanner

from .client import node_get, node_post
from .log_store import LogStore


def create_brain_app(
    entry_node: str,
    db_path: str | Path = "var/orchestr_ops.sqlite3",
    llm_config_path: str | Path = "config/llm.json",
) -> FastAPI:
    app = FastAPI(title="orchestr-ops brain")
    llm = ConfiguredLLMPlanner(llm_config_path)
    app.state.entry_node = entry_node.rstrip("/")
    app.state.log_store = LogStore(db_path)

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return Path(__file__).parents[1].joinpath("static", "index.html").read_text()

    @app.get("/api/nodes")
    async def nodes() -> dict[str, Any]:
        return await sync_nodes(app.state.entry_node, app.state.log_store)

    @app.patch("/api/nodes/{node_id}")
    async def update_node(node_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        node = app.state.log_store.update_node_display_name(node_id, payload.get("display_name"))
        return {"ok": True, "node": node}

    @app.post("/api/intent")
    async def intent(payload: dict[str, Any]) -> dict[str, Any]:
        prompt = str(payload.get("prompt") or "")
        app.state.log_store.add_chat_message(
            role="user", content=prompt, payload={"prompt": prompt}, created_at=time.time()
        )
        nodes_payload = await sync_nodes(app.state.entry_node, app.state.log_store)
        available_nodes = nodes_payload.get("members", [])
        try:
            result = llm.plan(prompt, available_nodes)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        target_node_ids = map_target_names_to_node_ids(result.target_names, available_nodes)
        response = {
            "operation": result.operation,
            "target": ", ".join(result.target_names),
            "target_names": result.target_names,
            "target_node_ids": target_node_ids,
            "explanation": result.explanation,
            "provider": result.provider,
            "model": result.model,
        }
        app.state.log_store.add_chat_message(
            role="assistant",
            content=f"{result.explanation} 目标: {result.target} 操作: {result.operation}",
            payload=response,
            created_at=time.time(),
        )
        return response

    @app.post("/api/tasks")
    async def tasks(payload: dict[str, Any]) -> dict[str, Any]:
        operation = payload.get("operation")
        targets = payload.get("target_node_ids") or ["all"]
        params = payload.get("params") or {}
        result = await node_post(
            app.state.entry_node,
            "/node/tasks",
            {"operation": operation, "target_node_ids": targets, "params": params},
        )
        app.state.log_store.add_chat_message(
            role="system",
            content=f"已确认执行操作 {operation}，目标 {', '.join(targets)}。",
            payload={"operation": operation, "target_node_ids": targets, "params": params},
            created_at=time.time(),
        )
        app.state.log_store.add_chat_message(
            role="assistant",
            content="执行完成。",
            payload=result,
            created_at=time.time(),
        )
        return result

    @app.get("/api/chat/messages")
    async def chat_messages(limit: int = 100) -> dict[str, Any]:
        safe_limit = max(1, min(limit, 500))
        return {"messages": app.state.log_store.chat_messages(limit=safe_limit)}

    @app.get("/api/logs")
    async def logs(
        node_id: str | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        q: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        await sync_node_logs(app.state.entry_node, app.state.log_store)
        safe_limit = max(1, min(limit, 500))
        return {
            "logs": app.state.log_store.query(
                node_id=node_id,
                start_time=start_time,
                end_time=end_time,
                q=q,
                limit=safe_limit,
            )
        }

    return app


async def sync_node_logs(entry_node: str, store: LogStore) -> int:
    query = urlencode({"limit": 1000})
    payload = await node_get(entry_node, f"/node/logs?{query}")
    return store.insert_many(payload.get("logs") or [])


async def sync_nodes(entry_node: str, store: LogStore) -> dict[str, Any]:
    payload = await node_get(entry_node, "/node/peers")
    store.upsert_nodes(payload.get("members") or [])
    return {"self": payload.get("self"), "members": store.list_nodes()}


def map_target_names_to_node_ids(target_names: list[str], available_nodes: list[dict[str, Any]]) -> list[str]:
    if not target_names or any(name == "all" for name in target_names):
        return ["all"]

    by_name = {
        str(node.get("display_name")): str(node["node_id"])
        for node in available_nodes
        if node.get("display_name") and node.get("node_id")
    }
    by_id = {str(node["node_id"]): str(node["node_id"]) for node in available_nodes if node.get("node_id")}

    mapped: list[str] = []
    for name in target_names:
        node_id = by_name.get(name) or by_id.get(name)
        if node_id and node_id not in mapped:
            mapped.append(node_id)
    return mapped or ["all"]
