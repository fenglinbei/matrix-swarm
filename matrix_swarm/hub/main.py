from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import time
from typing import Any, AsyncIterator, Sequence

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse

from .ai_quotas import api_quotas_router, ingest_quotas_router
from .auth import (
    auth_router,
    ensure_admin_token,
    ensure_csrf_token,
    require_spa_access,
    verify_websocket_user,
)
from .config import Settings
from .db import get_db_write_lock, init_db
from .ingest import router as ingest_router
from .leases import api_leases_router, ingest_leases_router
from .model_policy import use_models_config_scope
from .rollup import heartbeat_loop, prune_loop, reap_zombie_runs_once, rollup_loop
from .routers.nodes import router as nodes_router
from .routers.overview import router as overview_router
from .state import HubState, build_overview_response
from .swarm import SwarmEventBus, api_swarm_router, ingest_swarm_router
from .ws import ConnectionManager


def _resolve_static_dir(static_dir_cfg: str) -> Path:
    """Resolve static frontend bundle dir: cfg.static_dir -> package _web_dist -> repo web/dist."""
    pkg_root = Path(__file__).resolve().parent.parent
    repo_root = pkg_root.parent
    candidates: list[Path] = []
    cleaned = (static_dir_cfg or "").strip()
    if cleaned:
        p = Path(cleaned)
        if p.is_absolute():
            candidates.append(p)
        else:
            candidates.append(p.resolve())
            candidates.append((pkg_root / p).resolve())
    candidates.append((pkg_root / "_web_dist").resolve())
    candidates.append((repo_root / "web" / "dist").resolve())

    for cand in candidates:
        if cand.is_dir() and (cand / "index.html").is_file():
            return cand
    return candidates[0]


def create_swarm_app(
    settings: Settings | None = None,
    *,
    enable_background_tasks: bool = True,
    extra_routers: Sequence[APIRouter] = (),
    lease_guards: Sequence[Any] = (),
    alert_sink: Any | None = None,
) -> FastAPI:
    """Create a pluggable Matrix Swarm Hub FastAPI application."""
    cfg = settings or Settings()

    csrf_token = ensure_csrf_token(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = await init_db(cfg)
        await reap_zombie_runs_once(db)
        hub_state = HubState()
        await hub_state.load_from_db(db)
        ws_manager = ConnectionManager()
        admin_token = ensure_admin_token(cfg)

        app.state.settings = cfg
        app.state.db = db
        app.state.hub_state = hub_state
        app.state.ws_manager = ws_manager
        app.state.csrf_token = csrf_token
        app.state.admin_token = admin_token
        app.state.lease_lock = asyncio.Lock()
        app.state.lease_guards = list(lease_guards)
        app.state.alert_sink = alert_sink
        app.state.swarm_bus = SwarmEventBus()
        app.state.swarm_bus.write_lock = get_db_write_lock(db)

        tasks: list[asyncio.Task[None]] = []
        if enable_background_tasks:
            tasks = [
                asyncio.create_task(heartbeat_loop(app), name="matrix-heartbeat"),
                asyncio.create_task(rollup_loop(app), name="matrix-rollup"),
                asyncio.create_task(prune_loop(app), name="matrix-prune"),
            ]

        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await db.close()

    app = FastAPI(title="Matrix Swarm Hub", version="0.1.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.csrf_token = csrf_token
    app.state.lease_guards = list(lease_guards)
    app.state.alert_sink = alert_sink

    @app.middleware("http")
    async def _bind_app_model_policy_context(request: Request, call_next: Any) -> Any:
        with use_models_config_scope(
            models_config=cfg.models_config,
            data_dir=cfg.data_dir,
        ):
            return await call_next(request)

    @app.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        # Verify DB is alive
        async with request.app.state.db.execute("SELECT 1") as cur:
            await cur.fetchone()
        return JSONResponse({"ok": True})

    app.include_router(auth_router)
    app.include_router(ingest_router)
    app.include_router(overview_router)
    app.include_router(nodes_router)
    app.include_router(ingest_leases_router)
    app.include_router(api_leases_router)
    app.include_router(ingest_swarm_router)
    app.include_router(api_swarm_router)
    app.include_router(ingest_quotas_router)
    app.include_router(api_quotas_router)

    for extra_router in extra_routers:
        app.include_router(extra_router)

    @app.websocket("/api/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        with use_models_config_scope(
            models_config=cfg.models_config,
            data_dir=cfg.data_dir,
        ):
            user_email = verify_websocket_user(websocket, cfg)
            if user_email is None:
                await websocket.close(code=1008)
                return

            ws_manager: ConnectionManager = websocket.app.state.ws_manager
            db = websocket.app.state.db
            hub_state: HubState = websocket.app.state.hub_state

            await ws_manager.connect(websocket)
            try:
                overview = await build_overview_response(
                    db,
                    hub_state,
                    cfg,
                    user_email,
                )
                await websocket.send_json({"type": "snapshot", "data": overview.model_dump()})

                while True:
                    msg = await websocket.receive_json()
                    if isinstance(msg, dict) and msg.get("type") == "ping":
                        await websocket.send_json(
                            {
                                "type": "pong",
                                "ts": msg.get("ts"),
                                "server_time": int(time.time()),
                            }
                        )
            except WebSocketDisconnect:
                pass
            finally:
                await ws_manager.disconnect(websocket)

    static_dir = _resolve_static_dir(cfg.static_dir)
    if static_dir.is_dir() and (static_dir / "index.html").is_file():

        def _serve_public_static(filename: str, media_type: str) -> FileResponse:
            target = static_dir / filename
            if target.is_file():
                return FileResponse(target, media_type=media_type)
            raise HTTPException(status_code=404, detail="Not found")

        @app.get("/favicon.svg", include_in_schema=False)
        async def favicon() -> FileResponse:
            return _serve_public_static("favicon.svg", "image/svg+xml")

        @app.get("/manifest.webmanifest", include_in_schema=False)
        async def pwa_manifest() -> FileResponse:
            return _serve_public_static("manifest.webmanifest", "application/manifest+json")

        @app.get("/apple-touch-icon.png", include_in_schema=False)
        async def apple_touch_icon() -> FileResponse:
            return _serve_public_static("apple-touch-icon.png", "image/png")

        @app.get("/pwa-192.png", include_in_schema=False)
        async def pwa_icon_192() -> FileResponse:
            return _serve_public_static("pwa-192.png", "image/png")

        @app.get("/pwa-512.png", include_in_schema=False)
        async def pwa_icon_512() -> FileResponse:
            return _serve_public_static("pwa-512.png", "image/png")

        @app.get("/pwa-maskable-512.png", include_in_schema=False)
        async def pwa_icon_maskable_512() -> FileResponse:
            return _serve_public_static("pwa-maskable-512.png", "image/png")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def spa_fallback(
            full_path: str,
            _user_email: str | None = Depends(require_spa_access),
        ) -> FileResponse:
            # Never swallow API/ingest routes into SPA fallback
            if full_path.startswith(("api/", "ingest/")) or full_path in ("api", "ingest"):
                raise HTTPException(status_code=404, detail="Not found")
            candidate = (static_dir / full_path).resolve()
            try:
                candidate.relative_to(static_dir)
            except ValueError:
                raise HTTPException(status_code=404, detail="Not found")
            if full_path and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(static_dir / "index.html")

    return app


create_app = create_swarm_app
app = create_swarm_app()
