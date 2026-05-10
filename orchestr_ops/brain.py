from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

from .llm import MockLLMProvider


def create_brain_app(entry_node: str) -> FastAPI:
    app = FastAPI(title="orchestr-ops brain")
    llm = MockLLMProvider()
    app.state.entry_node = entry_node.rstrip("/")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return Path(__file__).with_name("static").joinpath("index.html").read_text()

    @app.get("/api/nodes")
    async def nodes() -> dict[str, Any]:
        return await node_get(app.state.entry_node, "/node/peers")

    @app.post("/api/intent")
    async def intent(payload: dict[str, Any]) -> dict[str, Any]:
        prompt = str(payload.get("prompt") or "")
        result = llm.plan(prompt)
        return {"operation": result.operation, "target": result.target, "explanation": result.explanation}

    @app.post("/api/tasks")
    async def tasks(payload: dict[str, Any]) -> dict[str, Any]:
        operation = payload.get("operation")
        targets = payload.get("target_node_ids") or ["all"]
        params = payload.get("params") or {}
        return await node_post(
            app.state.entry_node,
            "/node/tasks",
            {"operation": operation, "target_node_ids": targets, "params": params},
        )

    return app


async def node_get(base_url: str, path: str) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            response = await client.get(f"{base_url}{path}")
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"entry node unavailable: {exc}") from exc


async def node_post(base_url: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
            response = await client.post(f"{base_url}{path}", json=payload)
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"entry node unavailable: {exc}") from exc
