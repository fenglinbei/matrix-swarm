from __future__ import annotations

import json
import time
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Request

from .auth import require_agent_node
from .commands import serialize_command
from .config import Settings
from .db import acquire_db_write_lock
from .models import (
    CommandResultPayload,
    EventPayload,
    MetricsPayload,
    RunLogsIngestPayload,
    RunMetricsIngestPayload,
    RunUpsertPayload,
)
from .state import (
    HubState,
    build_cluster_summary_enriched,
    build_node_active_runs_map,
    build_overview_node,
    emit_alert_event,
    row_to_alert_summary,
    update_cluster_sparkline,
)
from .ws import ConnectionManager

router = APIRouter(prefix="/ingest/v1", tags=["ingest"])


def _scope_run_key(node_id: str, raw_key: str) -> str:
    """Enforce node_id prefix scoping on run_key so agents cannot spoof other nodes."""
    cleaned = raw_key.strip()
    prefix = f"{node_id}:"
    return cleaned if cleaned.startswith(prefix) else f"{prefix}{cleaned}"


async def _collect_cluster_snapshot(
    request: Request,
    *,
    target_node_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build updated ClusterSummary and per-node OverviewNode mapping."""
    db = request.app.state.db
    hub_state: HubState = request.app.state.hub_state

    async with db.execute("SELECT * FROM nodes ORDER BY sort_order, id") as cur:
        node_rows = await cur.fetchall()

    node_meta = {
        str(r["id"]): (str(r["display_name"]), str(r["slot_code"]))
        for r in node_rows
    }

    async with db.execute(
        "SELECT * FROM alert_events WHERE status != 'resolved' ORDER BY started_at DESC"
    ) as cur:
        alert_rows = await cur.fetchall()

    alerts_by_node: dict[str, list[Any]] = {}
    for ar in alert_rows:
        nid = str(ar["node_id"])
        nname, scode = node_meta.get(nid, (nid, ""))
        alerts_by_node.setdefault(nid, []).append(row_to_alert_summary(ar, nname, scode))

    active_runs_map, total_active_runs = await build_node_active_runs_map(db, node_rows)

    nodes = []
    for row in node_rows:
        nid = str(row["id"])
        include_forecast = True if target_node_id is None else (nid == target_node_id)
        nodes.append(
            await build_overview_node(
                db,
                hub_state,
                row,
                alerts_by_node.get(nid, []),
                include_forecast=include_forecast,
                active_runs=active_runs_map.get(nid, []),
            )
        )

    cluster = build_cluster_summary_enriched(
        nodes,
        hub_state,
        total_native_and_discovered_active=total_active_runs,
    )
    node_map = {n.id: n.model_dump() for n in nodes}
    return cluster.model_dump(), node_map


@router.post("/metrics")
async def ingest_metrics(
    payload: MetricsPayload,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    db = request.app.state.db
    hub_state: HubState = request.app.state.hub_state
    ws_manager: ConnectionManager = request.app.state.ws_manager
    settings: Settings = request.app.state.settings

    node_id = str(node_row["id"])
    prev_status = str(node_row["status"])
    now = int(time.time())
    sample_ts = int(payload.timestamp) if payload.timestamp else now

    # Resolve primary IP (tailscale > lan > public)
    ips = payload.host.ips
    primary_ip = ips.tailscale or ips.lan or ips.public

    # Total power estimation: explicit sensor power_w or sum of GPU power_w
    power_w = payload.sensors.power_w if payload.sensors else None
    if power_w is None and payload.gpus:
        gpu_powers = [g.power_w for g in payload.gpus if g.power_w is not None]
        if gpu_powers:
            power_w = round(sum(gpu_powers), 1)

    battery_pct = (
        payload.battery.percent
        if payload.battery is not None and payload.battery.present
        else None
    )
    battery_charging = (
        (1 if payload.battery.ac_plugged else 0)
        if payload.battery is not None and payload.battery.present
        else None
    )

    gpus_compact = [
        {
            "index": g.index,
            "util_pct": g.util_pct,
            "mem_used_mb": g.mem_used_mb,
            "mem_total_mb": g.mem_total_mb,
            "temp_c": g.temp_c,
            "power_w": g.power_w,
        }
        for g in payload.gpus
    ]
    disks_compact = [
        {
            "mount": d.mount,
            "used_bytes": d.used_bytes,
            "total_bytes": d.total_bytes,
            "usage_pct": d.usage_pct,
        }
        for d in payload.disks
    ]
    sensors_compact = (
        {
            "power_w": payload.sensors.power_w,
            "thermal_state": payload.sensors.thermal_state,
        }
        if payload.sensors is not None
        else None
    )

    async with acquire_db_write_lock(db):
        await db.execute(
            """
            INSERT INTO metrics_raw (
                node_id, ts, cpu_pct, load_1,
                mem_used_bytes, mem_cached_bytes, mem_total_bytes, swap_used_bytes,
                net_rx_bps, net_tx_bps, cpu_temp_c, power_w,
                battery_pct, battery_charging, gpus_json, disks_json, sensors_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                node_id,
                sample_ts,
                payload.cpu.usage_pct,
                payload.cpu.load_1,
                payload.memory.used_bytes,
                payload.memory.cached_bytes,
                payload.memory.total_bytes,
                payload.memory.swap_used_bytes,
                payload.network.rx_bytes_per_sec,
                payload.network.tx_bytes_per_sec,
                payload.cpu.temp_c,
                power_w,
                battery_pct,
                battery_charging,
                json.dumps(gpus_compact) if gpus_compact else None,
                json.dumps(disks_compact) if disks_compact else None,
                json.dumps(sensors_compact) if sensors_compact else None,
            ),
        )

        payload_json = payload.model_dump_json()
        await db.execute(
            """
            UPDATE nodes
            SET hostname = ?, ip = ?, agent_version = ?, status = 'online',
                last_seen_at = ?, latest_payload_json = ?
            WHERE id = ?
            """,
            (
                payload.host.hostname,
                primary_ip,
                payload.agent_version,
                now,
                payload_json,
                node_id,
            ),
        )

        if prev_status != "online":
            await db.execute(
                """
                INSERT INTO node_events (node_id, status, event, reason, ts)
                VALUES (?, 'online', 'metrics', NULL, ?)
                """,
                (node_id, now),
            )

        await db.commit()

    # Update in-memory sparkline and GPU heatmap buffers
    hub_state.record_sample(
        node_id,
        payload.cpu.usage_pct,
        [g.util_pct for g in payload.gpus],
    )

    # Optional downstream alert_sink hook
    alert_sink = getattr(request.app.state, "alert_sink", None)
    alert_events = await emit_alert_event(
        alert_sink,
        "metrics",
        {
            "db": db,
            "settings": settings,
            "node": node_row,
            "payload": payload,
            "now": now,
        },
    )

    # Update cluster sparkline and broadcast
    async with db.execute(
        "SELECT status, latest_payload_json FROM nodes ORDER BY sort_order, id"
    ) as cur:
        all_rows = await cur.fetchall()
    parsed_for_spark = []
    for r in all_rows:
        m = json.loads(r["latest_payload_json"]) if r["latest_payload_json"] else None
        parsed_for_spark.append({"status": r["status"], "metrics": m})
    update_cluster_sparkline(hub_state, parsed_for_spark)

    if ws_manager.client_count > 0:
        cluster_dict, node_map = await _collect_cluster_snapshot(
            request, target_node_id=node_id
        )
        node_dict = node_map.get(node_id)

        if prev_status != "online":
            await ws_manager.broadcast(
                {
                    "type": "node_status",
                    "node_id": node_id,
                    "status": "online",
                    "server_time": now,
                    "cluster": cluster_dict,
                }
            )

        if node_dict is not None:
            await ws_manager.broadcast(
                {
                    "type": "metrics_tick",
                    "node_id": node_id,
                    "server_time": now,
                    "node": node_dict,
                    "cluster": cluster_dict,
                }
            )

        for ev in alert_events:
            await ws_manager.broadcast(
                {
                    "type": "alert_event",
                    "event": ev,
                    "server_time": now,
                    "cluster": cluster_dict,
                }
            )

    # Expire past-due pending commands, then atomically claim pending commands for this node
    async with acquire_db_write_lock(db):
        async with db.execute(
            """
            UPDATE agent_commands
            SET status = 'expired', finished_at = COALESCE(finished_at, ?)
            WHERE node_id = ? AND status IN ('pending', 'running')
              AND expires_at IS NOT NULL AND expires_at < ?
            RETURNING *
            """,
            (now, node_id, now),
        ) as cur:
            expired_rows = await cur.fetchall()

        async with db.execute(
            """
            UPDATE agent_commands
            SET status = 'running', started_at = ?
            WHERE id IN (
                SELECT id FROM agent_commands
                WHERE node_id = ? AND status = 'pending'
                  AND (expires_at IS NULL OR expires_at >= ?)
            )
            RETURNING *
            """,
            (now, node_id, now),
        ) as cur:
            claimed_rows = await cur.fetchall()

        await db.commit()

    for er in expired_rows:
        await ws_manager.broadcast({"type": "command_update", "command": serialize_command(er)})

    pending_commands: list[dict[str, Any]] = []
    for cr in sorted(claimed_rows, key=lambda r: int(r["id"])):
        cmd_obj = serialize_command(cr)
        pending_commands.append(
            {
                "id": cmd_obj["id"],
                "action": cmd_obj["action"],
                "params": cmd_obj["params"],
                "expires_at": cmd_obj["expires_at"],
            }
        )
        await ws_manager.broadcast({"type": "command_update", "command": cmd_obj})

    return {
        "ok": True,
        "node_id": node_id,
        "server_time": now,
        "pending_commands": pending_commands,
    }


@router.post("/event")
async def ingest_event(
    payload: EventPayload,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager: ConnectionManager = request.app.state.ws_manager
    settings: Settings = request.app.state.settings

    node_id = str(node_row["id"])
    now = int(time.time())
    event_ts = int(payload.timestamp) if payload.timestamp else now

    async with acquire_db_write_lock(db):
        if payload.event in ("sleep", "shutdown"):
            new_status = "sleeping"
            await db.execute(
                """
                UPDATE nodes
                SET status = ?, last_event = ?, last_event_at = ?
                WHERE id = ?
                """,
                (new_status, payload.event, event_ts, node_id),
            )
        else:  # "wake"
            new_status = "online"
            await db.execute(
                """
                UPDATE nodes
                SET status = ?, last_event = ?, last_event_at = ?, last_seen_at = ?
                WHERE id = ?
                """,
                (new_status, payload.event, event_ts, now, node_id),
            )

        await db.execute(
            """
            INSERT INTO node_events (node_id, status, event, reason, ts)
            VALUES (?, ?, ?, ?, ?)
            """,
            (node_id, new_status, payload.event, payload.reason, event_ts),
        )
        await db.commit()

    resolved_alerts: list[dict[str, Any]] = []
    if new_status == "sleeping":
        alert_sink = getattr(request.app.state, "alert_sink", None)
        resolved_alerts = await emit_alert_event(
            alert_sink,
            "node_sleep",
            {
                "db": db,
                "settings": settings,
                "node": node_row,
                "now": now,
            },
        )

    if ws_manager.client_count > 0:
        cluster_dict, _ = await _collect_cluster_snapshot(request)
        await ws_manager.broadcast(
            {
                "type": "node_status",
                "node_id": node_id,
                "status": new_status,
                "server_time": now,
                "cluster": cluster_dict,
            }
        )
        for ev in resolved_alerts:
            await ws_manager.broadcast(
                {
                    "type": "alert_event",
                    "event": ev,
                    "server_time": now,
                    "cluster": cluster_dict,
                }
            )

    return {"ok": True, "node_id": node_id, "status": new_status}


@router.post("/commands/{cmd_id}/result")
async def ingest_command_result(
    cmd_id: int,
    payload: CommandResultPayload,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    db = request.app.state.db
    ws_manager: ConnectionManager = request.app.state.ws_manager
    node_id = str(node_row["id"])
    now = int(time.time())

    async with acquire_db_write_lock(db):
        async with db.execute("SELECT * FROM agent_commands WHERE id = ?", (cmd_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Command not found")
        if str(row["node_id"] or "") != node_id:
            raise HTTPException(status_code=403, detail="Command does not belong to this node")
        if str(row["status"]) not in ("pending", "running", "expired"):
            raise HTTPException(
                status_code=409,
                detail=f"Command already finalized with status '{row['status']}'",
            )

        result_obj = {
            "exit_code": payload.exit_code,
            "message": payload.message,
            "output": payload.output,
            "data": payload.data,
        }
        await db.execute(
            """
            UPDATE agent_commands
            SET status = ?, result_json = ?, finished_at = ?, started_at = COALESCE(started_at, ?)
            WHERE id = ?
            """,
            (payload.status, json.dumps(result_obj), now, now, cmd_id),
        )
        await db.commit()

        async with db.execute("SELECT * FROM agent_commands WHERE id = ?", (cmd_id,)) as cur:
            updated = await cur.fetchone()
    assert updated is not None
    await ws_manager.broadcast(
        {"type": "command_update", "command": serialize_command(updated)}
    )
    return {"ok": True}


@router.post("/runs")
async def ingest_run(
    payload: RunUpsertPayload,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    db = request.app.state.db
    node_id = str(node_row["id"])
    now = int(time.time())
    ts = int(payload.ts) if payload.ts else now
    run_key = _scope_run_key(node_id, payload.run_key)

    async with acquire_db_write_lock(db):
        async with db.execute(
            "SELECT * FROM runs WHERE run_key = ?", (run_key,)
        ) as cur:
            existing = await cur.fetchone()

        merged_summary: dict[str, Any] = {}
        merged_config: dict[str, Any] = {}
        if existing is not None:
            try:
                merged_summary = json.loads(existing["summary_json"] or "{}")
            except (ValueError, TypeError):
                merged_summary = {}
            try:
                merged_config = json.loads(existing["config_json"] or "{}")
            except (ValueError, TypeError):
                merged_config = {}
        merged_summary.update(payload.summary)
        if payload.config:
            merged_config.update(payload.config)

        title = (
            (payload.title or "").strip()
            or payload.run_id.strip()
            or payload.series.strip()
            or run_key.split(":", 1)[-1]
        )

        await db.execute(
            """
            INSERT INTO runs (
                run_key, node_id, project, series, run_id, title, status,
                step, total_steps, epoch, summary_json, config_json,
                pid, command, cwd, log_path, has_logs, has_metrics,
                started_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
            ON CONFLICT(run_key) DO UPDATE SET
                project = CASE WHEN excluded.project != '' THEN excluded.project ELSE runs.project END,
                series = CASE WHEN excluded.series != '' THEN excluded.series ELSE runs.series END,
                run_id = CASE WHEN excluded.run_id != '' THEN excluded.run_id ELSE runs.run_id END,
                title = excluded.title,
                status = excluded.status,
                step = excluded.step,
                total_steps = COALESCE(excluded.total_steps, runs.total_steps),
                epoch = COALESCE(excluded.epoch, runs.epoch),
                summary_json = excluded.summary_json,
                config_json = excluded.config_json,
                pid = COALESCE(excluded.pid, runs.pid),
                command = COALESCE(excluded.command, runs.command),
                cwd = COALESCE(excluded.cwd, runs.cwd),
                log_path = COALESCE(excluded.log_path, runs.log_path),
                updated_at = excluded.updated_at
            """,
            (
                run_key,
                node_id,
                payload.project,
                payload.series,
                payload.run_id,
                title,
                payload.status,
                payload.step,
                payload.total_steps,
                payload.epoch,
                json.dumps(merged_summary),
                json.dumps(merged_config),
                payload.pid,
                payload.command,
                payload.cwd,
                payload.log_path,
                ts,
                ts,
            ),
        )
        await db.commit()
    return {"ok": True, "node_id": node_id, "run_key": run_key}


async def _ensure_run_exists(
    db: Any,
    run_key: str,
    node_id: str,
    now: int,
) -> dict[str, Any]:
    async with db.execute("SELECT * FROM runs WHERE run_key = ?", (run_key,)) as cur:
        row = await cur.fetchone()
    if row is not None:
        if str(row["node_id"]) != node_id:
            raise HTTPException(status_code=403, detail="Run does not belong to this node")
        return dict(row)

    suffix = run_key.split(":", 1)[-1]
    parts = suffix.split("/")
    project = parts[0] if len(parts) >= 3 else ""
    series = parts[1] if len(parts) >= 3 else ""
    run_id = parts[-1] if parts else suffix
    await db.execute(
        """
        INSERT INTO runs (
            run_key, node_id, project, series, run_id, title, status,
            step, summary_json, config_json, started_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'running', 0, '{}', '{}', ?, ?)
        """,
        (run_key, node_id, project, series, run_id, run_id, now, now),
    )
    return {
        "run_key": run_key,
        "node_id": node_id,
        "summary_json": "{}",
        "step": 0,
        "epoch": None,
    }


@router.post("/runs/metrics")
async def ingest_run_metrics(
    payload: RunMetricsIngestPayload,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    db = request.app.state.db
    node_id = str(node_row["id"])
    now = int(time.time())
    run_key = _scope_run_key(node_id, payload.run_key)

    async with acquire_db_write_lock(db):
        existing = await _ensure_run_exists(db, run_key, node_id, now)
        try:
            summary = json.loads(existing.get("summary_json") or "{}")
            if not isinstance(summary, dict):
                summary = {}
        except (ValueError, TypeError):
            summary = {}

        latest_step = int(existing.get("step") or 0)
        latest_epoch = existing.get("epoch")
        latest_ts = now

        for pt in payload.points:
            pt_ts = int(pt.ts) if pt.ts else now
            await db.execute(
                """
                INSERT INTO run_metrics (run_key, step, epoch, ts, metrics_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_key, pt.step, pt.epoch, pt_ts, json.dumps(pt.metrics)),
            )
            if pt.step >= latest_step:
                latest_step = pt.step
                if pt.epoch is not None:
                    latest_epoch = pt.epoch
            latest_ts = max(latest_ts, pt_ts) if payload.points else now
            summary.update(pt.metrics)

        if payload.points:
            await db.execute(
                """
                UPDATE runs
                SET has_metrics = 1, step = ?, epoch = ?, summary_json = ?, updated_at = ?
                WHERE run_key = ?
                """,
                (latest_step, latest_epoch, json.dumps(summary), latest_ts, run_key),
            )
        await db.commit()
    return {
        "ok": True,
        "node_id": node_id,
        "run_key": run_key,
        "inserted": len(payload.points),
    }


@router.post("/runs/logs")
async def ingest_run_logs(
    payload: RunLogsIngestPayload,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    db = request.app.state.db
    node_id = str(node_row["id"])
    now = int(time.time())
    run_key = _scope_run_key(node_id, payload.run_key)

    async with acquire_db_write_lock(db):
        await _ensure_run_exists(db, run_key, node_id, now)
        max_ts = now
        for entry in payload.lines:
            line_ts = int(entry.ts) if entry.ts else now
            max_ts = max(max_ts, line_ts)
            await db.execute(
                """
                INSERT INTO run_logs (run_key, ts, stream, line)
                VALUES (?, ?, ?, ?)
                """,
                (run_key, line_ts, entry.stream or "stdout", entry.line),
            )

        if payload.lines:
            await db.execute(
                "UPDATE runs SET has_logs = 1, updated_at = ? WHERE run_key = ?",
                (max_ts, run_key),
            )
        await db.commit()
    return {
        "ok": True,
        "node_id": node_id,
        "run_key": run_key,
        "inserted": len(payload.lines),
    }
