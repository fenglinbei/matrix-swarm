from __future__ import annotations

import json
import time
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ..auth import require_proxy_user
from ..config import Settings
from ..models import (
    MetricPoint,
    NodeMetricsResponse,
    OverviewResponse,
    StatusInterval,
    WindowType,
)
from ..state import HubState, build_overview_response, compute_disk_forecasts

router = APIRouter(prefix="/api/v1", tags=["overview"])

WINDOW_SECONDS: dict[str, int] = {
    "15m": 15 * 60,
    "1h": 60 * 60,
    "6h": 6 * 60 * 60,
    "24h": 24 * 60 * 60,
    "7d": 7 * 24 * 60 * 60,
}


@router.get("/overview", response_model=OverviewResponse)
async def get_overview(
    request: Request,
    user_email: str = Depends(require_proxy_user),
) -> OverviewResponse:
    db = request.app.state.db
    hub_state: HubState = request.app.state.hub_state
    settings: Settings = request.app.state.settings
    return await build_overview_response(
        db,
        hub_state,
        settings,
        user_email,
    )


def _parse_gpu_arrays(
    gpus_json: str | None,
) -> tuple[list[float], list[float], list[float | None]]:
    if not gpus_json:
        return [], [], []
    try:
        gpus = json.loads(gpus_json)
    except (ValueError, TypeError):
        return [], [], []
    utils: list[float] = []
    vram_gb: list[float] = []
    temps: list[float | None] = []
    for g in gpus:
        utils.append(round(float(g.get("util_pct") or 0.0), 1))
        vram_gb.append(round(float(g.get("mem_used_mb") or 0.0) / 1024.0, 2))
        t = g.get("temp_c")
        temps.append(round(float(t), 1) if t is not None else None)
    return utils, vram_gb, temps


@router.get("/nodes/{node_id}/metrics", response_model=NodeMetricsResponse)
async def get_node_metrics(
    node_id: str,
    request: Request,
    window: WindowType = Query("1h"),
    _user_email: str = Depends(require_proxy_user),
) -> NodeMetricsResponse:
    db = request.app.state.db
    async with db.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)) as cur:
        node_row = await cur.fetchone()
    if node_row is None:
        raise HTTPException(status_code=404, detail="Node not found")

    now = int(time.time())
    start_ts = now - WINDOW_SECONDS[window]
    points: list[MetricPoint] = []

    if window in ("15m", "1h"):
        resolution = "raw"
        async with db.execute(
            """
            SELECT * FROM metrics_raw
            WHERE node_id = ? AND ts >= ?
            ORDER BY ts ASC
            """,
            (node_id, start_ts),
        ) as cur:
            rows = await cur.fetchall()

        for r in rows:
            gpu_utils, gpu_vram_gb, gpu_temps = _parse_gpu_arrays(r["gpus_json"])
            charging = (
                bool(r["battery_charging"])
                if r["battery_charging"] is not None
                else None
            )
            points.append(
                MetricPoint(
                    ts=int(r["ts"]),
                    cpu_pct=round(float(r["cpu_pct"]), 1),
                    cpu_min=None,
                    cpu_max=None,
                    load_1=round(float(r["load_1"] or 0.0), 2),
                    mem_used_bytes=int(r["mem_used_bytes"] or 0),
                    mem_cached_bytes=int(r["mem_cached_bytes"] or 0),
                    mem_total_bytes=int(r["mem_total_bytes"] or 0),
                    swap_used_bytes=int(r["swap_used_bytes"] or 0),
                    net_rx_bps=float(r["net_rx_bps"] or 0.0),
                    net_tx_bps=float(r["net_tx_bps"] or 0.0),
                    cpu_temp_c=r["cpu_temp_c"],
                    gpu_utils=gpu_utils,
                    gpu_vram_gb=gpu_vram_gb,
                    gpu_temps=gpu_temps,
                    battery_pct=r["battery_pct"],
                    battery_charging=charging,
                    power_w=r["power_w"],
                )
            )
    else:
        resolution = "1m"
        async with db.execute(
            """
            SELECT * FROM metrics_1m
            WHERE node_id = ? AND ts >= ?
            ORDER BY ts ASC
            """,
            (node_id, start_ts),
        ) as cur:
            rows = await cur.fetchall()

        for r in rows:
            gpu_utils, gpu_vram_gb, gpu_temps = _parse_gpu_arrays(r["gpus_json"])
            charging = (
                bool(r["battery_charging"])
                if r["battery_charging"] is not None
                else None
            )
            points.append(
                MetricPoint(
                    ts=int(r["ts"]),
                    cpu_pct=round(float(r["cpu_avg"]), 1),
                    cpu_min=round(float(r["cpu_min"]), 1),
                    cpu_max=round(float(r["cpu_max"]), 1),
                    load_1=round(float(r["load_1_avg"] or 0.0), 2),
                    mem_used_bytes=int(r["mem_used_avg"] or 0),
                    mem_cached_bytes=int(r["mem_cached_avg"] or 0),
                    mem_total_bytes=int(r["mem_total"] or 0),
                    swap_used_bytes=int(r["swap_used_avg"] or 0),
                    net_rx_bps=float(r["net_rx_avg"] or 0.0),
                    net_tx_bps=float(r["net_tx_avg"] or 0.0),
                    cpu_temp_c=r["cpu_temp_avg"],
                    gpu_utils=gpu_utils,
                    gpu_vram_gb=gpu_vram_gb,
                    gpu_temps=gpu_temps,
                    battery_pct=r["battery_pct_avg"],
                    battery_charging=charging,
                    power_w=r["power_w_avg"],
                )
            )

    # Reconstruct non-online status intervals in [start_ts, now]
    intervals: list[StatusInterval] = []
    async with db.execute(
        """
        SELECT status, ts FROM node_events
        WHERE node_id = ? AND ts < ?
        ORDER BY ts DESC, id DESC
        LIMIT 1
        """,
        (node_id, start_ts),
    ) as cur:
        prior_ev = await cur.fetchone()

    async with db.execute(
        """
        SELECT status, ts FROM node_events
        WHERE node_id = ? AND ts >= ? AND ts <= ?
        ORDER BY ts ASC, id ASC
        """,
        (node_id, start_ts, now),
    ) as cur:
        win_events = await cur.fetchall()

    cur_status = str(prior_ev["status"]) if prior_ev else str(node_row["status"])
    cur_start: int | None = start_ts if cur_status in ("offline", "sleeping", "stale") else None

    for ev in win_events:
        ev_status = str(ev["status"])
        ev_ts = int(ev["ts"])
        if cur_start is not None and ev_status != cur_status:
            if ev_ts > cur_start:
                intervals.append(
                    StatusInterval(status=cur_status, start_ts=cur_start, end_ts=ev_ts)
                )
            cur_start = ev_ts if ev_status in ("offline", "sleeping", "stale") else None
        elif cur_start is None and ev_status in ("offline", "sleeping", "stale"):
            cur_start = ev_ts
        cur_status = ev_status

    if cur_start is not None and now > cur_start:
        intervals.append(
            StatusInterval(status=cur_status, start_ts=cur_start, end_ts=now)
        )

    latest_disks: list[dict[str, Any]] | None = None
    if node_row["latest_payload_json"]:
        try:
            latest_disks = json.loads(node_row["latest_payload_json"]).get("disks")
        except (ValueError, TypeError):
            latest_disks = None

    forecasts = await compute_disk_forecasts(db, node_id, latest_disks)

    return NodeMetricsResponse(
        node_id=node_id,
        window=window,
        resolution=resolution,  # type: ignore[arg-type]
        points=points,
        intervals=intervals,
        disk_forecast_days=forecasts,
    )
