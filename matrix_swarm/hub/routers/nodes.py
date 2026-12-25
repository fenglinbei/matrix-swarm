from __future__ import annotations

import time
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Request

from ..auth import require_proxy_user
from ..config import Settings
from ..db import acquire_db_write_lock, generate_node_token, write_local_node_token_file
from ..models import NodeCreateRequest, NodeUpdateRequest
from ..state import HubState

router = APIRouter(prefix="/api/v1/nodes", tags=["nodes"])


def _serialize_node(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "slot_code": str(row["slot_code"]),
        "display_name": str(row["display_name"]),
        "role": str(row["role"]),
        "os": str(row["os"]),
        "arch": str(row["arch"]),
        "hostname": row["hostname"],
        "ip": row["ip"],
        "agent_version": row["agent_version"],
        "status": str(row["status"]),
        "last_seen_at": row["last_seen_at"],
        "last_event": row["last_event"],
        "last_event_at": row["last_event_at"],
        "sleep_alert_hours": row["sleep_alert_hours"],
        "token_prefix": str(row["token_prefix"]),
        "created_at": int(row["created_at"]),
    }


@router.get("")
async def list_nodes(
    request: Request,
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    db = request.app.state.db
    async with db.execute("SELECT * FROM nodes ORDER BY sort_order, id") as cur:
        rows = await cur.fetchall()
    return {"nodes": [_serialize_node(r) for r in rows]}


@router.post("")
async def create_node(
    body: NodeCreateRequest,
    request: Request,
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    db = request.app.state.db
    async with acquire_db_write_lock(db):
        async with db.execute("SELECT id FROM nodes WHERE id = ?", (body.id,)) as cur:
            if await cur.fetchone() is not None:
                raise HTTPException(status_code=409, detail="Node ID already exists")

        async with db.execute("SELECT MAX(sort_order) AS max_ord, COUNT(*) AS cnt FROM nodes") as cur:
            meta = await cur.fetchone()
        next_ord = int((meta["max_ord"] or 0) + 1) if meta else 1
        next_slot_num = int((meta["cnt"] or 0) + 1) if meta else 1
        slot_code = f"N{next_slot_num:02d}"

        token, token_hash, token_prefix = generate_node_token()
        now = int(time.time())

        await db.execute(
            """
            INSERT INTO nodes (
                id, slot_code, display_name, role, os, arch,
                token_hash, token_prefix, status, sleep_alert_hours, sort_order, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unknown', ?, ?, ?)
            """,
            (
                body.id,
                slot_code,
                body.display_name,
                body.role,
                body.os,
                body.arch,
                token_hash,
                token_prefix,
                body.sleep_alert_hours,
                next_ord,
                now,
            ),
        )
        await db.commit()
        settings: Settings = request.app.state.settings
        local_id = (settings.local_node_id or "local").strip() or "local"
        if body.id == local_id:
            write_local_node_token_file(settings, token)

        async with db.execute("SELECT * FROM nodes WHERE id = ?", (body.id,)) as cur:
            created = await cur.fetchone()
    return {"node": _serialize_node(created), "token": token}


@router.patch("/{node_id}")
async def update_node(
    node_id: str,
    body: NodeUpdateRequest,
    request: Request,
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    db = request.app.state.db
    async with acquire_db_write_lock(db):
        async with db.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)) as cur:
            existing = await cur.fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Node not found")

        updates: list[str] = []
        params: list[Any] = []
        fields_set = body.model_fields_set

        if "display_name" in fields_set and body.display_name is not None:
            updates.append("display_name = ?")
            params.append(body.display_name)
        if "role" in fields_set and body.role is not None:
            updates.append("role = ?")
            params.append(body.role)
        if "os" in fields_set and body.os is not None:
            updates.append("os = ?")
            params.append(body.os)
        if "arch" in fields_set and body.arch is not None:
            updates.append("arch = ?")
            params.append(body.arch)
        if "sleep_alert_hours" in fields_set:
            updates.append("sleep_alert_hours = ?")
            params.append(body.sleep_alert_hours)

        if updates:
            params.append(node_id)
            await db.execute(
                f"UPDATE nodes SET {', '.join(updates)} WHERE id = ?",
                tuple(params),
            )
            await db.commit()

        async with db.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)) as cur:
            updated = await cur.fetchone()
    return {"node": _serialize_node(updated)}


@router.post("/{node_id}/rotate-token")
async def rotate_node_token(
    node_id: str,
    request: Request,
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    db = request.app.state.db
    async with acquire_db_write_lock(db):
        async with db.execute("SELECT id FROM nodes WHERE id = ?", (node_id,)) as cur:
            if await cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="Node not found")

        token, token_hash, token_prefix = generate_node_token()
        await db.execute(
            "UPDATE nodes SET token_hash = ?, token_prefix = ? WHERE id = ?",
            (token_hash, token_prefix, node_id),
        )
        await db.commit()
        settings: Settings = request.app.state.settings
        local_id = (settings.local_node_id or "local").strip() or "local"
        if node_id == local_id:
            write_local_node_token_file(settings, token)
    return {
        "node_id": node_id,
        "token": token,
        "token_prefix": token_prefix,
    }


@router.delete("/{node_id}")
async def delete_node(
    node_id: str,
    request: Request,
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    db = request.app.state.db
    hub_state: HubState = request.app.state.hub_state

    async with acquire_db_write_lock(db):
        async with db.execute("SELECT id FROM nodes WHERE id = ?", (node_id,)) as cur:
            if await cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="Node not found")

        await db.execute("DELETE FROM nodes WHERE id = ?", (node_id,))
        await db.commit()
    hub_state.remove_node(node_id)
    return {"ok": True, "node_id": node_id}
