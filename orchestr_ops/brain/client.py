from __future__ import annotations

from typing import Any

import httpx
from fastapi import HTTPException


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
