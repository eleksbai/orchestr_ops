from __future__ import annotations

import time
from typing import Any

import httpx
from fastapi import HTTPException

from orchestr_ops.security import BrainSecurity


async def node_get(base_url: str, path: str, security: BrainSecurity | None = None) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            if security and security.enabled:
                session_id = await ensure_session(client, base_url, security)
                response = await client.get(f"{base_url}{path}", headers={"X-Orchestr-Session": session_id})
                response.raise_for_status()
                return security.decrypt(security.active_sessions[base_url], response.json(), session_id)
            response = await client.get(f"{base_url}{path}")
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"entry node unavailable: {exc}") from exc


async def node_post(
    base_url: str, path: str, payload: dict[str, Any], security: BrainSecurity | None = None
) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
            if security and security.enabled:
                if path == "/node/tasks":
                    payload = security.sign_task(payload)
                session_id = await ensure_session(client, base_url, security)
                envelope = security.encrypt(security.active_sessions[base_url], payload, session_id)
                response = await client.post(f"{base_url}{path}", json=envelope)
                response.raise_for_status()
                return security.decrypt(security.active_sessions[base_url], response.json(), session_id)
            response = await client.post(f"{base_url}{path}", json=payload)
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"entry node unavailable: {exc}") from exc


async def ensure_session(client: httpx.AsyncClient, base_url: str, security: BrainSecurity) -> str:
    session = security.active_sessions.get(base_url)
    session_id = security.session_ids.get(base_url)
    if session is None or session_id is None or session.expires_at < time.time():
        handshake = security.create_handshake(base_url)
        response = await client.post(f"{base_url}/node/security/handshake", json=handshake)
        response.raise_for_status()
        session_id = security.accept_handshake(base_url, response.json())
    return session_id
