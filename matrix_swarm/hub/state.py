from __future__ import annotations

from collections import deque
import inspect
import json
import logging
import time
from typing import Any
import aiosqlite

from .config import Settings
from .models import (
    AlertEventSummary,
    ClusterSummary,
    OverviewNode,
    OverviewResponse,
)

logger = logging.getLogger("matrix.state")


async def emit_alert_event(
    alert_sink: Any,
    event_type: str,
    payload: dict[str, Any],
) -> list[dict[str, Any]]:
    """Invoke optional downstream alert_sink callback (sync or async) safely."""
    if alert_sink is None or not callable(alert_sink):
        return []
    try:
        res = alert_sink(event_type, payload)
        if inspect.isawaitable(res):
            res = await res
        if res is None:
            return []
        items = res if isinstance(res, (list, tuple)) else [res]
        out: list[dict[str, Any]] = []
        for it in items:
            if hasattr(it, "model_dump"):
                out.append(it.model_dump())
            elif isinstance(it, dict):
                out.append(it)
        return out
    except Exception:
        logger.exception("alert_sink failed on event_type=%s", event_type)
        return []


class HubState:
    """In-memory ring buffers for instant sparklines and 4x60 GPU heatmaps."""

    def __init__(self) -> None:
        self.cpu_sparklines: dict[str, deque[float]] = {}
        self.gpu_heatmaps: dict[str, list[deque[float | None]]] = {}
        self.cluster_cpu_sparkline: deque[float] = deque(maxlen=60)
        self.disk_forecast_cache: dict[str, tuple[float, dict[str, float | None]]] = {}

    def record_sample(
        self,
        node_id: str,
        cpu_pct: float,
        gpu_utils: list[float],
    ) -> None:
        if node_id not in self.cpu_sparklines:
            self.cpu_sparklines[node_id] = deque(maxlen=60)
        self.cpu_sparklines[node_id].append(round(cpu_pct, 1))

        if gpu_utils:
            heat = self.gpu_heatmaps.setdefault(node_id, [])
            while len(heat) < len(gpu_utils):
                # Pad new GPU slots to match existing length if needed
                heat.append(deque(maxlen=60))
            for idx, val in enumerate(gpu_utils):
                heat[idx].append(round(val, 1))

    def remove_node(self, node_id: str) -> None:
        self.cpu_sparklines.pop(node_id, None)
        self.gpu_heatmaps.pop(node_id, None)
        self.disk_forecast_cache.pop(node_id, None)

    def get_sparkline(self, node_id: str) -> list[float]:
        buf = self.cpu_sparklines.get(node_id)
        return list(buf) if buf else []

    def get_gpu_heatmap(self, node_id: str) -> list[list[float | None]]:
        heat = self.gpu_heatmaps.get(node_id)
        if not heat:
            return []
        return [list(col) for col in heat]

    async def load_from_db(self, db: aiosqlite.Connection) -> None:
        """Populate sparklines and GPU heatmaps from recent metrics_raw rows."""
        self.cpu_sparklines.clear()
        self.gpu_heatmaps.clear()
        self.cluster_cpu_sparkline.clear()
        self.disk_forecast_cache.clear()

        async with db.execute("SELECT id FROM nodes ORDER BY sort_order, id") as cur:
            node_rows = await cur.fetchall()

        for n_row in node_rows:
            node_id = str(n_row["id"])
            async with db.execute(
                """
                SELECT cpu_pct, gpus_json
                FROM metrics_raw
                WHERE node_id = ?
                ORDER BY ts DESC, id DESC
                LIMIT 60
                """,
                (node_id,),
            ) as cur:
                rows = await cur.fetchall()

            for row in reversed(rows):
                gpu_utils: list[float] = []
                if row["gpus_json"]:
                    try:
                        parsed = json.loads(row["gpus_json"])
                        gpu_utils = [float(g.get("util_pct", 0.0)) for g in parsed]
                    except (ValueError, TypeError):
                        gpu_utils = []
                self.record_sample(node_id, float(row["cpu_pct"]), gpu_utils)

        # Build cluster sparkline from latest up to 60 points across online samples
        if self.cpu_sparklines:
            max_len = max((len(dq) for dq in self.cpu_sparklines.values()), default=0)
            for i in range(max_len):
                vals: list[float] = []
                for dq in self.cpu_sparklines.values():
                    offset = len(dq) - max_len + i
                    if offset >= 0:
                        vals.append(dq[offset])
                if vals:
                    self.cluster_cpu_sparkline.append(round(sum(vals) / len(vals), 1))


def update_cluster_sparkline(hub_state: HubState, nodes_payloads: list[dict[str, Any]]) -> None:
    """Append current cluster average CPU across active nodes."""
    vals = []
    for item in nodes_payloads:
        if item.get("status") in ("online", "stale") and item.get("metrics"):
            cpu = item["metrics"].get("cpu", {})
            if isinstance(cpu, dict) and "usage_pct" in cpu:
                vals.append(float(cpu["usage_pct"]))
    if vals:
        hub_state.cluster_cpu_sparkline.append(round(sum(vals) / len(vals), 1))


def row_to_alert_summary(row: aiosqlite.Row, node_name: str, slot_code: str) -> AlertEventSummary:
    return AlertEventSummary(
        id=int(row["id"]),
        node_id=str(row["node_id"]),
        node_name=node_name,
        slot_code=slot_code,
        rule_id=str(row["rule_id"]),
        metric=str(row["metric"]),
        severity=row["severity"],
        status=row["status"],
        message=str(row["message"]),
        current_value=row["current_value"],
        threshold_value=row["threshold_value"],
        started_at=int(row["started_at"]),
        resolved_at=row["resolved_at"],
        acked_at=row["acked_at"],
        silenced_until=row["silenced_until"],
    )


async def _compute_disk_forecasts_with_meta(
    db: aiosqlite.Connection,
    node_id: str,
    latest_disks: list[dict[str, Any]] | None,
) -> tuple[dict[str, float | None], int]:
    """Estimate days until disk reaches 100% via OLS linear regression, returning (forecasts, rows_1m_count)."""
    if not latest_disks:
        return {}, 0

    now = int(time.time())
    # Prefer 1m rollup over last 7d; fall back / supplement with 24h raw
    series_by_mount: dict[str, list[tuple[int, int, int]]] = {}

    async with db.execute(
        """
        SELECT ts, disks_json FROM metrics_1m
        WHERE node_id = ? AND ts >= ? AND disks_json IS NOT NULL
        ORDER BY ts ASC
        """,
        (node_id, now - 7 * 86400),
    ) as cur:
        rows_1m = await cur.fetchall()

    rows_1m_count = len(rows_1m)
    if rows_1m_count > 360:
        stride = max(1, rows_1m_count // 360)
        sampled = list(rows_1m[::stride])
        if (rows_1m_count - 1) % stride != 0:
            sampled.append(rows_1m[-1])
        rows_1m = sampled

    last_1m_ts = 0
    for r in rows_1m:
        ts = int(r["ts"])
        last_1m_ts = max(last_1m_ts, ts)
        try:
            disks = json.loads(r["disks_json"])
        except (ValueError, TypeError):
            continue
        for d in disks:
            mount = d.get("mount")
            if mount:
                series_by_mount.setdefault(mount, []).append(
                    (ts, int(d.get("used_bytes", 0)), int(d.get("total_bytes", 0)))
                )

    raw_since = max(now - 86400, last_1m_ts + 1) if last_1m_ts > 0 else now - 86400
    async with db.execute(
        """
        SELECT ts, disks_json FROM metrics_raw
        WHERE node_id = ? AND ts >= ? AND disks_json IS NOT NULL
        ORDER BY ts ASC
        """,
        (node_id, raw_since),
    ) as cur:
        rows_raw = await cur.fetchall()

    for r in rows_raw:
        ts = int(r["ts"])
        try:
            disks = json.loads(r["disks_json"])
        except (ValueError, TypeError):
            continue
        for d in disks:
            mount = d.get("mount")
            if mount:
                series_by_mount.setdefault(mount, []).append(
                    (ts, int(d.get("used_bytes", 0)), int(d.get("total_bytes", 0)))
                )

    result: dict[str, float | None] = {}
    for disk in latest_disks:
        mount = str(disk.get("mount", ""))
        if not mount:
            continue
        pts = series_by_mount.get(mount, [])
        if len(pts) < 2:
            result[mount] = None
            continue

        n = len(pts)
        mean_t = sum(p[0] for p in pts) / n
        mean_u = sum(p[1] for p in pts) / n
        denom = sum((p[0] - mean_t) ** 2 for p in pts)
        if denom <= 0:
            result[mount] = None
            continue

        slope = sum((p[0] - mean_t) * (p[1] - mean_u) for p in pts) / denom
        if slope <= 0:
            result[mount] = None
            continue

        latest_used = int(disk.get("used_bytes", pts[-1][1]))
        latest_total = int(disk.get("total_bytes", pts[-1][2]))
        remaining = max(0.0, float(latest_total - latest_used))
        if remaining == 0.0:
            result[mount] = 0.0
        else:
            days = remaining / (slope * 86400.0)
            result[mount] = round(days, 1)

    return result, rows_1m_count


async def compute_disk_forecasts(
    db: aiosqlite.Connection,
    node_id: str,
    latest_disks: list[dict[str, Any]] | None,
) -> dict[str, float | None]:
    """Estimate days until disk reaches 100% via OLS linear regression over recent used_bytes."""
    result, _ = await _compute_disk_forecasts_with_meta(db, node_id, latest_disks)
    return result


async def build_node_active_runs_map(
    db: aiosqlite.Connection,
    node_rows: list[aiosqlite.Row],
) -> tuple[dict[str, list[dict[str, Any]]], int]:
    """Build per-node active_runs (up to 3) and total running run count across native + discovered."""
    async with db.execute(
        """
        SELECT run_key, node_id, title, run_id, status, step, total_steps, summary_json, pid, updated_at
        FROM runs
        ORDER BY CASE WHEN status = 'running' THEN 0 ELSE 1 END, updated_at DESC
        """
    ) as cur:
        run_rows = await cur.fetchall()

    native_running_by_node: dict[str, list[dict[str, Any]]] = {}
    native_recent_by_node: dict[str, list[dict[str, Any]]] = {}
    claimed_pids: set[tuple[str, int]] = set()
    total_native_running = 0

    for rr in run_rows:
        nid = str(rr["node_id"])
        status = str(rr["status"])
        pid = rr["pid"]
        if status == "running":
            total_native_running += 1
            if pid is not None:
                claimed_pids.add((nid, int(pid)))

        try:
            summary = json.loads(rr["summary_json"] or "{}")
            if not isinstance(summary, dict):
                summary = {}
        except (ValueError, TypeError):
            summary = {}

        item = {
            "run_key": str(rr["run_key"]),
            "source": "native",
            "title": str(rr["title"] or rr["run_id"] or rr["run_key"]),
            "status": status,
            "step": int(rr["step"] or 0),
            "total_steps": rr["total_steps"],
            "summary": summary,
            "updated_at": int(rr["updated_at"]),
        }
        if status == "running":
            native_running_by_node.setdefault(nid, []).append(item)
        else:
            native_recent_by_node.setdefault(nid, []).append(item)

    discovered_by_node: dict[str, list[dict[str, Any]]] = {}
    discovered_running_count = 0
    seen_discovered: set[tuple[str, int]] = set()

    for nrow in node_rows:
        nid = str(nrow["id"])
        if str(nrow["status"]) not in ("online", "stale") or not nrow["latest_payload_json"]:
            continue
        try:
            payload = json.loads(nrow["latest_payload_json"])
        except (ValueError, TypeError):
            continue
        updated_at = int(nrow["last_seen_at"] or time.time())
        for gpu in payload.get("gpus") or []:
            g_util = float(gpu.get("util_pct") or 0.0)
            for proc in gpu.get("processes") or []:
                pid = proc.get("pid")
                if pid is None:
                    continue
                pid_int = int(pid)
                if (nid, pid_int) in claimed_pids or (nid, pid_int) in seen_discovered:
                    continue
                seen_discovered.add((nid, pid_int))
                discovered_running_count += 1
                cmd_tokens = str(proc.get("command") or "").strip().split()
                script_title = next(
                    (tok.rsplit("/", 1)[-1] for tok in cmd_tokens if tok.endswith(".py") or tok.endswith(".sh")),
                    None,
                )
                title = f"{script_title or proc.get('name') or 'proc'} ({pid_int})"
                discovered_by_node.setdefault(nid, []).append(
                    {
                        "run_key": f"discovered:{nid}:{pid_int}",
                        "source": "discovered",
                        "title": title,
                        "status": "running",
                        "step": 0,
                        "total_steps": None,
                        "summary": {
                            "gpu/vram_mb": float(proc.get("mem_mb") or 0.0),
                            "gpu/util_pct": g_util,
                        },
                        "updated_at": updated_at,
                    }
                )

    result: dict[str, list[dict[str, Any]]] = {}
    for nrow in node_rows:
        nid = str(nrow["id"])
        combined = (
            native_running_by_node.get(nid, [])
            + discovered_by_node.get(nid, [])
            + native_recent_by_node.get(nid, [])
        )
        result[nid] = combined[:3]

    return result, total_native_running + discovered_running_count


async def build_overview_node(
    db: aiosqlite.Connection,
    hub_state: HubState,
    node_row: aiosqlite.Row,
    active_alerts: list[AlertEventSummary],
    include_forecast: bool = True,
    active_runs: list[dict[str, Any]] | None = None,
) -> OverviewNode:
    node_id = str(node_row["id"])
    metrics_dict: dict[str, Any] | None = None
    if node_row["latest_payload_json"]:
        try:
            metrics_dict = json.loads(node_row["latest_payload_json"])
        except (ValueError, TypeError):
            metrics_dict = None

    forecasts: dict[str, float | None] = {}
    if include_forecast and metrics_dict and isinstance(metrics_dict.get("disks"), list):
        expected_mounts = list(
            dict.fromkeys(
                str(d.get("mount")) for d in metrics_dict["disks"] if d.get("mount")
            )
        )
        cached = hub_state.disk_forecast_cache.get(node_id)
        now_mono = time.monotonic()
        if (
            cached is not None
            and (now_mono - cached[0]) < 300.0
            and list(cached[1].keys()) == expected_mounts
        ):
            forecasts = dict(cached[1])
        else:
            forecasts, rows_1m_count = await _compute_disk_forecasts_with_meta(
                db, node_id, metrics_dict["disks"]
            )
            if any(v is not None for v in forecasts.values()) or rows_1m_count >= 10:
                hub_state.disk_forecast_cache[node_id] = (now_mono, dict(forecasts))

    return OverviewNode(
        id=node_id,
        slot_code=str(node_row["slot_code"]),
        display_name=str(node_row["display_name"]),
        role=node_row["role"],
        os=node_row["os"],
        arch=str(node_row["arch"]),
        hostname=node_row["hostname"],
        ip=node_row["ip"],
        agent_version=node_row["agent_version"],
        status=node_row["status"],
        last_seen_at=node_row["last_seen_at"],
        last_event=node_row["last_event"],
        last_event_at=node_row["last_event_at"],
        sleep_alert_hours=node_row["sleep_alert_hours"],
        token_prefix=str(node_row["token_prefix"]),
        metrics=metrics_dict,
        sparkline_cpu=hub_state.get_sparkline(node_id),
        gpu_heatmap=hub_state.get_gpu_heatmap(node_id),
        disk_forecast_days=forecasts,
        active_alerts=active_alerts,
        active_runs=active_runs or [],
    )


def compute_cluster_summary(
    nodes: list[OverviewNode],
    hub_state: HubState,
    *,
    colab_ccu_balance: float | None = None,
    colab_active_sessions: int = 0,
    active_runs_count: int = 0,
    active_swarms_count: int = 0,
    working_swarm_agents_count: int = 0,
    blocked_swarm_alerts_count: int = 0,
) -> ClusterSummary:
    total_nodes = len(nodes)
    online_nodes = sum(1 for n in nodes if n.status == "online")
    sleeping_nodes = sum(1 for n in nodes if n.status == "sleeping")
    offline_nodes = sum(1 for n in nodes if n.status == "offline")
    stale_nodes = sum(1 for n in nodes if n.status == "stale")

    total_gpus = 0
    gpu_utils: list[float] = []
    vram_used_mb = 0.0
    vram_total_mb = 0.0
    cpu_vals: list[float] = []
    mem_used_bytes = 0
    mem_total_bytes = 0

    peak_temp_c: float | None = None
    peak_temp_node: str | None = None
    peak_temp_source: str | None = None

    active_crit_alerts = 0
    active_warn_alerts = 0

    for node in nodes:
        for alert in node.active_alerts:
            is_ai_quota = str(alert.metric or "").startswith("ai_quota_")
            if alert.severity == "crit" and not is_ai_quota:
                active_crit_alerts += 1
            elif alert.severity == "warn" or (alert.severity == "crit" and is_ai_quota):
                active_warn_alerts += 1

        if not node.metrics:
            continue

        is_reporting = node.status in ("online", "stale")
        m = node.metrics

        if is_reporting:
            cpu = m.get("cpu", {})
            if isinstance(cpu, dict) and cpu.get("usage_pct") is not None:
                cpu_vals.append(float(cpu["usage_pct"]))

            mem = m.get("memory", {})
            if isinstance(mem, dict):
                mem_used_bytes += int(mem.get("used_bytes") or 0)
                mem_total_bytes += int(mem.get("total_bytes") or 0)

            cpu_temp = cpu.get("temp_c") if isinstance(cpu, dict) else None
            if cpu_temp is not None:
                t = float(cpu_temp)
                if peak_temp_c is None or t > peak_temp_c:
                    peak_temp_c = round(t, 1)
                    peak_temp_node = node.id
                    peak_temp_source = "CPU"

        for gpu in m.get("gpus") or []:
            vendor = str(gpu.get("vendor", "nvidia")).lower()
            if vendor != "apple":
                total_gpus += 1
                if is_reporting:
                    gpu_utils.append(float(gpu.get("util_pct") or 0.0))
                    mem_used = float(gpu.get("mem_used_mb") or 0.0)
                    mem_total = float(gpu.get("mem_total_mb") or 0.0)
                    if mem_total > 0 and mem_used > mem_total:
                        mem_used = mem_total
                    vram_used_mb += mem_used
                    vram_total_mb += mem_total
            if is_reporting and gpu.get("temp_c") is not None:
                t = float(gpu["temp_c"])
                if peak_temp_c is None or t > peak_temp_c:
                    peak_temp_c = round(t, 1)
                    peak_temp_node = node.id
                    peak_temp_source = f"G{gpu.get('index', 0)}"

    avg_gpu_util_pct = round(sum(gpu_utils) / len(gpu_utils), 1) if gpu_utils else 0.0
    avg_cpu_pct = round(sum(cpu_vals) / len(cpu_vals), 1) if cpu_vals else 0.0

    return ClusterSummary(
        total_nodes=total_nodes,
        online_nodes=online_nodes,
        sleeping_nodes=sleeping_nodes,
        offline_nodes=offline_nodes,
        stale_nodes=stale_nodes,
        total_gpus=total_gpus,
        avg_gpu_util_pct=avg_gpu_util_pct,
        vram_used_gb=round(vram_used_mb / 1024.0, 1),
        vram_total_gb=round(vram_total_mb / 1024.0, 1),
        avg_cpu_pct=avg_cpu_pct,
        cpu_sparkline=list(hub_state.cluster_cpu_sparkline),
        mem_used_gb=round(mem_used_bytes / (1024**3), 1),
        mem_total_gb=round(mem_total_bytes / (1024**3), 1),
        peak_temp_c=peak_temp_c,
        peak_temp_node=peak_temp_node,
        peak_temp_source=peak_temp_source,
        active_crit_alerts=active_crit_alerts,
        active_warn_alerts=active_warn_alerts,
        colab_ccu_balance=colab_ccu_balance,
        colab_active_sessions=colab_active_sessions,
        active_runs_count=active_runs_count,
        active_swarms_count=active_swarms_count,
        working_swarm_agents_count=working_swarm_agents_count,
        blocked_swarm_alerts_count=blocked_swarm_alerts_count,
    )


def build_cluster_summary_enriched(
    nodes: list[OverviewNode],
    hub_state: HubState,
    *,
    total_native_and_discovered_active: int = 0,
    active_swarms_count: int = 0,
    working_swarm_agents_count: int = 0,
    blocked_swarm_alerts_count: int = 0,
) -> ClusterSummary:
    """Compute ClusterSummary enriched with active runs and swarm status counts."""
    return compute_cluster_summary(
        nodes,
        hub_state,
        active_runs_count=total_native_and_discovered_active,
        active_swarms_count=active_swarms_count,
        working_swarm_agents_count=working_swarm_agents_count,
        blocked_swarm_alerts_count=blocked_swarm_alerts_count,
    )


async def build_overview_response(
    db: aiosqlite.Connection,
    hub_state: HubState,
    settings: Settings,
    user_email: str,
) -> OverviewResponse:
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

    alerts_by_node: dict[str, list[AlertEventSummary]] = {}
    for ar in alert_rows:
        nid = str(ar["node_id"])
        nname, scode = node_meta.get(nid, (nid, ""))
        alerts_by_node.setdefault(nid, []).append(row_to_alert_summary(ar, nname, scode))

    active_runs_map, total_active_runs = await build_node_active_runs_map(db, node_rows)

    nodes: list[OverviewNode] = []
    for row in node_rows:
        nid = str(row["id"])
        nodes.append(
            await build_overview_node(
                db,
                hub_state,
                row,
                alerts_by_node.get(nid, []),
                include_forecast=True,
                active_runs=active_runs_map.get(nid, []),
            )
        )

    from .swarm import get_swarm_cluster_counts

    active_swarms, working_swarm_agents, blocked_swarm_alerts = await get_swarm_cluster_counts(db)

    cluster = build_cluster_summary_enriched(
        nodes,
        hub_state,
        total_native_and_discovered_active=total_active_runs,
        active_swarms_count=active_swarms,
        working_swarm_agents_count=working_swarm_agents,
        blocked_swarm_alerts_count=blocked_swarm_alerts,
    )
    return OverviewResponse(
        server_time=int(time.time()),
        user_email=user_email,
        latest_agent_version=settings.latest_agent_version,
        cluster=cluster,
        nodes=nodes,
    )
