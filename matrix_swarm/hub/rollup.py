from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
import aiosqlite

from .commands import serialize_command
from .config import Settings
from .db import acquire_db_write_lock
from .state import (
    HubState,
    build_cluster_summary_enriched,
    build_node_active_runs_map,
    build_overview_node,
    emit_alert_event,
    row_to_alert_summary,
)
from .swarm import SwarmEventBus, check_swarms_once, get_swarm_cluster_counts, prune_old_swarms_once
from .ws import ConnectionManager

logger = logging.getLogger("matrix.rollup")


async def _get_offline_thresholds(
    db: aiosqlite.Connection,
    node_id: str,
) -> tuple[int, int]:
    """Return (stale_sec, offline_sec) from alert_rules if configured, else default (15, 30)."""
    async with db.execute(
        """
        SELECT crit_enter FROM alert_rules
        WHERE metric = 'offline' AND enabled = 1
          AND (scope_node_id = ? OR scope_node_id IS NULL)
        ORDER BY CASE WHEN scope_node_id = ? THEN 0 ELSE 1 END
        LIMIT 1
        """,
        (node_id, node_id),
    ) as cur:
        row = await cur.fetchone()
    offline_sec = int(float(row["crit_enter"])) if (row and row["crit_enter"] is not None) else 30
    offline_sec = max(10, offline_sec)
    stale_sec = max(5, offline_sec // 2)
    return stale_sec, offline_sec


async def _get_cluster_dict(
    db: aiosqlite.Connection,
    hub_state: HubState,
) -> dict[str, Any]:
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

    nodes = [
        await build_overview_node(
            db,
            hub_state,
            row,
            alerts_by_node.get(str(row["id"]), []),
            include_forecast=False,
            active_runs=active_runs_map.get(str(row["id"]), []),
        )
        for row in node_rows
    ]
    active_swarms, working_swarm_agents, blocked_swarm_alerts = await get_swarm_cluster_counts(db)
    return build_cluster_summary_enriched(
        nodes,
        hub_state,
        total_native_and_discovered_active=total_active_runs,
        active_swarms_count=active_swarms,
        working_swarm_agents_count=working_swarm_agents,
        blocked_swarm_alerts_count=blocked_swarm_alerts,
    ).model_dump()


async def check_heartbeats_once(
    db: aiosqlite.Connection,
    hub_state: HubState,
    ws_manager: ConnectionManager,
    settings: Settings,
    now: int | None = None,
    swarm_bus: SwarmEventBus | None = None,
    lease_lock: asyncio.Lock | None = None,
    alert_sink: Any = None,
) -> list[tuple[str, str]]:
    """Advance online -> stale (15s) -> offline (30s) and invoke optional alert_sink hooks."""
    current = int(time.time()) if now is None else now
    transitions: list[tuple[str, str]] = []
    fired_alerts: list[dict[str, Any]] = []
    pending_sink_calls: list[tuple[str, dict[str, Any]]] = []

    async with acquire_db_write_lock(db):
        async with db.execute("SELECT * FROM nodes ORDER BY sort_order, id") as cur:
            node_rows = await cur.fetchall()

        mutated = False
        for row in node_rows:
            node_id = str(row["id"])
            status = str(row["status"])
            last_seen = row["last_seen_at"]

            if status in ("online", "stale") and last_seen is not None:
                elapsed = current - int(last_seen)
                stale_sec, offline_sec = await _get_offline_thresholds(db, node_id)
                if elapsed >= offline_sec:
                    await db.execute(
                        "UPDATE nodes SET status = 'offline' WHERE id = ?",
                        (node_id,),
                    )
                    await db.execute(
                        """
                        INSERT INTO node_events (node_id, status, event, reason, ts)
                        VALUES (?, 'offline', 'timeout', ?, ?)
                        """,
                        (node_id, f"heartbeat_timeout_{offline_sec}s", current),
                    )
                    mutated = True
                    transitions.append((node_id, "offline"))
                    pending_sink_calls.append(
                        (
                            "node_offline",
                            {
                                "db": db,
                                "settings": settings,
                                "node": dict(row),
                                "elapsed_sec": elapsed,
                                "now": current,
                            },
                        )
                    )
                elif elapsed >= stale_sec and status == "online":
                    await db.execute(
                        "UPDATE nodes SET status = 'stale' WHERE id = ?",
                        (node_id,),
                    )
                    await db.execute(
                        """
                        INSERT INTO node_events (node_id, status, event, reason, ts)
                        VALUES (?, 'stale', 'timeout', ?, ?)
                        """,
                        (node_id, f"heartbeat_stale_{stale_sec}s", current),
                    )
                    mutated = True
                    transitions.append((node_id, "stale"))
            elif (
                status == "sleeping"
                and row["sleep_alert_hours"] is not None
                and row["last_event_at"] is not None
            ):
                sleep_hours = (current - int(row["last_event_at"])) / 3600.0
                limit_hours = float(row["sleep_alert_hours"])
                if sleep_hours >= limit_hours:
                    pending_sink_calls.append(
                        (
                            "node_sleep_too_long",
                            {
                                "db": db,
                                "settings": settings,
                                "node": dict(row),
                                "sleep_hours": sleep_hours,
                                "limit_hours": limit_hours,
                                "now": current,
                            },
                        )
                    )

        if mutated:
            await db.commit()

    for ev_type, ev_payload in pending_sink_calls:
        emitted = await emit_alert_event(alert_sink, ev_type, ev_payload)
        fired_alerts.extend(emitted)

    if transitions or fired_alerts:
        cluster_dict = await _get_cluster_dict(db, hub_state)
        for nid, new_status in transitions:
            await ws_manager.broadcast(
                {
                    "type": "node_status",
                    "node_id": nid,
                    "status": new_status,
                    "server_time": current,
                    "cluster": cluster_dict,
                }
            )
        for ev in fired_alerts:
            await ws_manager.broadcast(
                {
                    "type": "alert_event",
                    "event": ev,
                    "server_time": current,
                    "cluster": cluster_dict,
                }
            )

    expired_cmds = await expire_stale_commands(db, now=current)
    for cmd in expired_cmds:
        await ws_manager.broadcast({"type": "command_update", "command": cmd})

    await check_swarms_once(
        db,
        ws_manager,
        bus=swarm_bus,
        lease_lock=lease_lock,
        now=current,
    )

    return transitions


async def rollup_1m_once(db: aiosqlite.Connection, now: int | None = None) -> int:
    """Aggregate completed minute buckets from metrics_raw into metrics_1m under DB write lock."""
    current = int(time.time()) if now is None else now
    current_minute = (current // 60) * 60

    async with acquire_db_write_lock(db):
        async with db.execute(
            """
            SELECT DISTINCT m.node_id, (m.ts / 60) * 60 AS bucket_ts
            FROM metrics_raw m
            WHERE m.ts < ?
              AND NOT EXISTS (
                SELECT 1 FROM metrics_1m r
                WHERE r.node_id = m.node_id AND r.ts = (m.ts / 60) * 60
              )
            ORDER BY bucket_ts ASC
            """,
            (current_minute,),
        ) as cur:
            buckets = await cur.fetchall()

        inserted = 0
        for b in buckets:
            node_id = str(b["node_id"])
            bucket_ts = int(b["bucket_ts"])
            bucket_end = bucket_ts + 60

            async with db.execute(
                """
                SELECT
                    AVG(cpu_pct) AS cpu_avg,
                    MIN(cpu_pct) AS cpu_min,
                    MAX(cpu_pct) AS cpu_max,
                    AVG(load_1) AS load_1_avg,
                    CAST(AVG(mem_used_bytes) AS INTEGER) AS mem_used_avg,
                    CAST(AVG(mem_cached_bytes) AS INTEGER) AS mem_cached_avg,
                    MAX(mem_total_bytes) AS mem_total,
                    CAST(AVG(swap_used_bytes) AS INTEGER) AS swap_used_avg,
                    AVG(net_rx_bps) AS net_rx_avg,
                    AVG(net_tx_bps) AS net_tx_avg,
                    AVG(cpu_temp_c) AS cpu_temp_avg,
                    AVG(power_w) AS power_w_avg,
                    AVG(battery_pct) AS battery_pct_avg
                FROM metrics_raw
                WHERE node_id = ? AND ts >= ? AND ts < ?
                """,
                (node_id, bucket_ts, bucket_end),
            ) as cur:
                agg = await cur.fetchone()

            if agg is None or agg["cpu_avg"] is None:
                continue

            async with db.execute(
                """
                SELECT battery_charging, gpus_json, disks_json
                FROM metrics_raw
                WHERE node_id = ? AND ts >= ? AND ts < ?
                ORDER BY ts ASC, id ASC
                """,
                (node_id, bucket_ts, bucket_end),
            ) as cur:
                detail_rows = await cur.fetchall()

            last_charging = None
            last_disks_json = None
            gpu_acc: dict[int, dict[str, Any]] = {}

            for dr in detail_rows:
                if dr["battery_charging"] is not None:
                    last_charging = dr["battery_charging"]
                if dr["disks_json"]:
                    last_disks_json = dr["disks_json"]
                if dr["gpus_json"]:
                    try:
                        glist = json.loads(dr["gpus_json"])
                    except (ValueError, TypeError):
                        glist = []
                    for g in glist:
                        idx = int(g.get("index", 0))
                        entry = gpu_acc.setdefault(
                            idx, {"index": idx, "u": [], "m": [], "t": []}
                        )
                        entry["u"].append(float(g.get("util_pct", 0.0)))
                        entry["m"].append(float(g.get("mem_used_mb", 0.0)))
                        if g.get("temp_c") is not None:
                            entry["t"].append(float(g["temp_c"]))

            gpus_1m = None
            if gpu_acc:
                gpus_list = []
                for idx in sorted(gpu_acc):
                    e = gpu_acc[idx]
                    gpus_list.append(
                        {
                            "index": idx,
                            "util_pct": round(sum(e["u"]) / len(e["u"]), 1),
                            "mem_used_mb": round(sum(e["m"]) / len(e["m"]), 1),
                            "temp_c": round(sum(e["t"]) / len(e["t"]), 1) if e["t"] else None,
                        }
                    )
                gpus_1m = json.dumps(gpus_list)

            await db.execute(
                """
                INSERT OR REPLACE INTO metrics_1m (
                    node_id, ts, cpu_avg, cpu_min, cpu_max, load_1_avg,
                    mem_used_avg, mem_cached_avg, mem_total, swap_used_avg,
                    net_rx_avg, net_tx_avg, cpu_temp_avg, power_w_avg,
                    battery_pct_avg, battery_charging, gpus_json, disks_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    node_id,
                    bucket_ts,
                    round(float(agg["cpu_avg"]), 2),
                    round(float(agg["cpu_min"]), 2),
                    round(float(agg["cpu_max"]), 2),
                    round(float(agg["load_1_avg"] or 0.0), 2),
                    int(agg["mem_used_avg"] or 0),
                    int(agg["mem_cached_avg"] or 0),
                    int(agg["mem_total"] or 0),
                    int(agg["swap_used_avg"] or 0),
                    round(float(agg["net_rx_avg"] or 0.0), 2),
                    round(float(agg["net_tx_avg"] or 0.0), 2),
                    round(float(agg["cpu_temp_avg"]), 1) if agg["cpu_temp_avg"] is not None else None,
                    round(float(agg["power_w_avg"]), 1) if agg["power_w_avg"] is not None else None,
                    round(float(agg["battery_pct_avg"]), 1) if agg["battery_pct_avg"] is not None else None,
                    last_charging,
                    gpus_1m,
                    last_disks_json,
                ),
            )
            inserted += 1

        if inserted:
            await db.commit()
        await reap_zombie_runs_once(db, now=current)
    return inserted


async def reap_zombie_runs_once(
    db: aiosqlite.Connection,
    now: int | None = None,
) -> int:
    """Reap stale native 'running' runs to 'stopped' while preserving updated_at."""
    current = int(time.time()) if now is None else now
    async with acquire_db_write_lock(db):
        async with db.execute(
            "SELECT run_key, node_id, pid, updated_at FROM runs WHERE status = 'running'"
        ) as cur:
            running_rows = await cur.fetchall()
        if not running_rows:
            return 0

        async with db.execute(
            "SELECT id, status, last_seen_at, latest_payload_json FROM nodes"
        ) as cur:
            node_rows = await cur.fetchall()

        node_live_pids: dict[str, set[int]] = {}
        for nrow in node_rows:
            nid = str(nrow["id"])
            last_seen = nrow["last_seen_at"]
            if (
                str(nrow["status"]) in ("online", "stale")
                and last_seen is not None
                and (current - int(last_seen)) <= 120
                and nrow["latest_payload_json"]
            ):
                try:
                    payload = json.loads(nrow["latest_payload_json"])
                except (ValueError, TypeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                pids: set[int] = set()
                for gpu in payload.get("gpus") or []:
                    for proc in gpu.get("processes") or []:
                        pid = proc.get("pid")
                        if pid is not None:
                            try:
                                pids.add(int(pid))
                            except (ValueError, TypeError):
                                pass
                node_live_pids[nid] = pids

        reap_keys: list[str] = []
        for rr in running_rows:
            nid = str(rr["node_id"])
            updated_at = int(rr["updated_at"])
            silent = current - updated_at
            if silent >= 21600:
                reap_keys.append(str(rr["run_key"]))
            elif rr["pid"] is not None and silent >= 1800 and nid in node_live_pids:
                if int(rr["pid"]) not in node_live_pids[nid]:
                    reap_keys.append(str(rr["run_key"]))

        if not reap_keys:
            return 0

        reaped = 0
        for rk in reap_keys:
            c = await db.execute(
                "UPDATE runs SET status = 'stopped' WHERE run_key = ? AND status = 'running'",
                (rk,),
            )
            reaped += c.rowcount if c.rowcount is not None else 0
        if reaped:
            await db.commit()
        return reaped


async def expire_stale_commands(
    db: aiosqlite.Connection,
    now: int | None = None,
) -> list[dict[str, Any]]:
    """Mark pending/running agent_commands past expires_at as expired."""
    current = int(time.time()) if now is None else now
    async with acquire_db_write_lock(db):
        async with db.execute(
            """
            UPDATE agent_commands
            SET status = 'expired', finished_at = COALESCE(finished_at, ?)
            WHERE status IN ('pending', 'running')
              AND expires_at IS NOT NULL
              AND expires_at < ?
            RETURNING *
            """,
            (current, current),
        ) as cur:
            rows = await cur.fetchall()
        await db.commit()
    return [serialize_command(row) for row in rows]


async def prune_old_data_once(db: aiosqlite.Connection, now: int | None = None) -> dict[str, int]:
    """Delete raw > 24h, 1m > 7d, events/run_metrics/leases/cmds > 30d, old runs > 90d, cap run_logs, reap/expire."""
    current = int(time.time()) if now is None else now
    raw_cutoff = current - 86400
    m1_cutoff = current - 7 * 86400
    ev_cutoff = current - 30 * 86400
    runs_cutoff = current - 90 * 86400

    async with acquire_db_write_lock(db):
        reaped_runs = await reap_zombie_runs_once(db, now=current)

        c1 = await db.execute("DELETE FROM metrics_raw WHERE ts < ?", (raw_cutoff,))
        c2 = await db.execute("DELETE FROM metrics_1m WHERE ts < ?", (m1_cutoff,))
        c3 = await db.execute("DELETE FROM node_events WHERE ts < ?", (ev_cutoff,))
        c4 = await db.execute(
            "DELETE FROM alert_events WHERE status = 'resolved' AND resolved_at IS NOT NULL AND resolved_at < ?",
            (ev_cutoff,),
        )
        c5 = await db.execute("DELETE FROM run_metrics WHERE ts < ?", (ev_cutoff,))
        c6 = await db.execute(
            "DELETE FROM resource_leases WHERE status != 'active' AND COALESCE(released_at, expires_at) < ?",
            (ev_cutoff,),
        )
        c7 = await db.execute("DELETE FROM lease_events WHERE ts < ?", (ev_cutoff,))
        c8 = await db.execute(
            "DELETE FROM agent_commands WHERE status IN ('succeeded', 'failed', 'expired') AND created_at < ?",
            (ev_cutoff,),
        )
        c9 = await db.execute(
            "DELETE FROM runs WHERE status != 'running' AND updated_at < ?",
            (runs_cutoff,),
        )

        # Cap run_logs per run_key to latest 2,000 lines
        async with db.execute(
            "SELECT run_key FROM run_logs GROUP BY run_key HAVING COUNT(*) > 2000"
        ) as cur:
            heavy_runs = await cur.fetchall()
        run_logs_deleted = 0
        for hr in heavy_runs:
            rk = str(hr["run_key"])
            c_log = await db.execute(
                """
                DELETE FROM run_logs
                WHERE run_key = ?
                  AND id NOT IN (
                      SELECT id FROM run_logs
                      WHERE run_key = ?
                      ORDER BY id DESC
                      LIMIT 2000
                  )
                """,
                (rk, rk),
            )
            run_logs_deleted += c_log.rowcount if c_log.rowcount is not None else 0

        await db.commit()

        expired_cmds = await expire_stale_commands(db, now=current)
        swarm_pruned = await prune_old_swarms_once(db, now=current)

        await db.execute("PRAGMA incremental_vacuum(200);")
        await db.execute("PRAGMA wal_checkpoint(TRUNCATE);")

    return {
        "metrics_raw_deleted": c1.rowcount if c1.rowcount is not None else 0,
        "metrics_1m_deleted": c2.rowcount if c2.rowcount is not None else 0,
        "node_events_deleted": c3.rowcount if c3.rowcount is not None else 0,
        "alert_events_deleted": c4.rowcount if c4.rowcount is not None else 0,
        "run_metrics_deleted": c5.rowcount if c5.rowcount is not None else 0,
        "resource_leases_deleted": c6.rowcount if c6.rowcount is not None else 0,
        "lease_events_deleted": c7.rowcount if c7.rowcount is not None else 0,
        "agent_commands_deleted": c8.rowcount if c8.rowcount is not None else 0,
        "runs_deleted": c9.rowcount if c9.rowcount is not None else 0,
        "run_logs_deleted": run_logs_deleted,
        "runs_reaped": reaped_runs,
        "commands_expired": len(expired_cmds),
        **swarm_pruned,
    }


async def heartbeat_loop(app: Any) -> None:
    while True:
        try:
            await asyncio.sleep(5)
            await check_heartbeats_once(
                app.state.db,
                app.state.hub_state,
                app.state.ws_manager,
                app.state.settings,
                swarm_bus=getattr(app.state, "swarm_bus", None),
                lease_lock=getattr(app.state, "lease_lock", None),
                alert_sink=getattr(app.state, "alert_sink", None),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in heartbeat_loop")


async def rollup_loop(app: Any) -> None:
    while True:
        try:
            await asyncio.sleep(60)
            await rollup_1m_once(app.state.db)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in rollup_loop")


async def prune_loop(app: Any) -> None:
    while True:
        try:
            await asyncio.sleep(900)
            await prune_old_data_once(app.state.db)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in prune_loop")
