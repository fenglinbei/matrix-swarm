from __future__ import annotations

import json
from typing import Any
import aiosqlite

from .db import acquire_db_write_lock


def serialize_command(row: aiosqlite.Row | dict[str, Any]) -> dict[str, Any]:
    """Convert an agent_commands DB row into the CONTRACT AuditCommand JSON shape."""
    try:
        params = json.loads(row["params_json"] or "{}")
        if not isinstance(params, dict):
            params = {}
    except (ValueError, TypeError):
        params = {}

    raw_result = row["result_json"]
    if raw_result:
        try:
            result = json.loads(raw_result)
        except (ValueError, TypeError):
            result = {"raw": str(raw_result)}
    else:
        result = None

    return {
        "id": int(row["id"]),
        "target_type": str(row["target_type"]),
        "node_id": row["node_id"],
        "action": str(row["action"]),
        "params": params,
        "status": str(row["status"]),
        "actor_email": str(row["actor_email"]),
        "result": result,
        "created_at": int(row["created_at"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "expires_at": row["expires_at"],
    }


async def insert_audit_command(
    db: aiosqlite.Connection,
    *,
    target_type: str,
    node_id: str | None,
    action: str,
    params: dict[str, Any],
    status: str,
    actor_email: str,
    created_at: int,
    result: dict[str, Any] | None = None,
    started_at: int | None = None,
    finished_at: int | None = None,
    expires_at: int | None = None,
) -> dict[str, Any]:
    """Insert an agent_commands audit/queue record and return its serialized representation."""
    async with acquire_db_write_lock(db):
        cur = await db.execute(
            """
            INSERT INTO agent_commands (
                target_type, node_id, action, params_json, status, actor_email,
                result_json, created_at, started_at, finished_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                target_type,
                node_id,
                action,
                json.dumps(params),
                status,
                actor_email,
                json.dumps(result) if result is not None else None,
                created_at,
                started_at,
                finished_at,
                expires_at,
            ),
        )
        cmd_id = cur.lastrowid
        await db.commit()
        async with db.execute("SELECT * FROM agent_commands WHERE id = ?", (cmd_id,)) as c:
            row = await c.fetchone()
    assert row is not None
    return serialize_command(row)
