from __future__ import annotations

import os
from pathlib import Path
import stat
import time

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from matrix_swarm.hub.config import Settings
from matrix_swarm.hub.main import create_app, create_swarm_app
from conftest import (
    auth_headers,
    make_metrics_payload,
    make_test_settings,
    seed_test_nodes_async,
)


async def test_proxy_auth_rejects_missing_and_invalid_headers(tmp_path: Path) -> None:
    # Legacy auto-compat: non-empty proxy_secret without explicit auth_mode -> proxy mode
    settings = make_test_settings(tmp_path)
    assert settings.auth_mode == "proxy"
    app = create_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # /healthz is unauthenticated
            r = await client.get("/healthz")
            assert r.status_code == 200
            assert r.json()["ok"] is True

            # Missing both headers -> 403
            r = await client.get("/api/v1/overview")
            assert r.status_code == 403

            # Wrong secret -> 403
            r = await client.get(
                "/api/v1/overview",
                headers=auth_headers(secret="wrong-secret"),
            )
            assert r.status_code == 403

            # Wrong email -> 403
            r = await client.get(
                "/api/v1/overview",
                headers=auth_headers(email="attacker@example.com"),
            )
            assert r.status_code == 403

            # Valid secret + allowed email (with case/whitespace) -> 200
            r = await client.get(
                "/api/v1/overview",
                headers=auth_headers(email="  local@matrix.localhost "),
            )
            assert r.status_code == 200
            assert r.json()["user_email"] == "local@matrix.localhost"


async def test_empty_proxy_secret_rejected_in_prod(tmp_path: Path) -> None:
    settings = make_test_settings(tmp_path, auth_mode="proxy", proxy_secret="", dev_bypass_auth=False)
    app = create_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.get(
                "/api/v1/overview",
                headers={"X-Matrix-Proxy-Secret": "", "X-Forwarded-Email": "local@matrix.localhost"},
            )
            assert r.status_code == 403


async def test_dev_bypass_auth_requires_genuine_loopback(tmp_path: Path) -> None:
    settings = make_test_settings(
        tmp_path,
        proxy_secret="prod-secret",
        dev_bypass_auth=True,
        dev_allow_testclient=False,
    )
    app = create_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        # Non-loopback IP MUST be rejected even when MATRIX_DEV_BYPASS_AUTH=1
        non_loopback = httpx.ASGITransport(app=app, client=("203.0.113.42", 50000))
        async with httpx.AsyncClient(transport=non_loopback, base_url="http://test") as client:
            r = await client.get("/api/v1/overview")
            assert r.status_code == 403

        # ASGI "testclient" rejected unless dev_allow_testclient=True
        tc_transport = httpx.ASGITransport(app=app, client=("testclient", 50000))
        async with httpx.AsyncClient(transport=tc_transport, base_url="http://test") as client:
            r = await client.get("/api/v1/overview")
            assert r.status_code == 403

        # IPv4 loopback 127.0.0.1 allowed
        v4_loop = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=v4_loop, base_url="http://test") as client:
            r = await client.get("/api/v1/overview")
            assert r.status_code == 200

        # IPv6 loopback ::1 allowed
        v6_loop = httpx.ASGITransport(app=app, client=("::1", 50000))
        async with httpx.AsyncClient(transport=v6_loop, base_url="http://test") as client:
            r = await client.get("/api/v1/overview")
            assert r.status_code == 200


async def test_spa_routes_enforce_proxy_auth_and_favicon_unauthed(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>Matrix</html>", encoding="utf-8")
    (dist_dir / "favicon.svg").write_text("<svg/>", encoding="utf-8")

    settings = make_test_settings(tmp_path, static_dir=str(dist_dir))
    app = create_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/favicon.svg")).status_code == 200
            assert (await client.get("/")).status_code == 403
            assert (await client.get("/nodes/gpu_cluster")).status_code == 403

            r = await client.get("/", headers=auth_headers())
            assert r.status_code == 200
            assert "Matrix" in r.text


async def test_ingest_bearer_token_binding_and_rejection(tmp_path: Path) -> None:
    settings = make_test_settings(tmp_path)
    app = create_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        tokens = await seed_test_nodes_async(app.state.db, (("gpu-cluster", "compute", "linux", "x86_64"),))
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            payload = make_metrics_payload(ts=int(time.time()), hostname="spoofed-host")

            # Missing token -> 401
            r = await client.post("/ingest/v1/metrics", json=payload)
            assert r.status_code == 401

            # Forged token -> 401
            r = await client.post(
                "/ingest/v1/metrics",
                json=payload,
                headers={"Authorization": "Bearer mx_00000000000000000000000000000000"},
            )
            assert r.status_code == 401

            # Valid node token binds strictly to node id even if hostname differs
            r = await client.post(
                "/ingest/v1/metrics",
                json=payload,
                headers={"Authorization": f"Bearer {tokens['gpu-cluster']}"},
            )
            assert r.status_code == 200
            body = r.json()
            assert body["ok"] is True
            assert body["node_id"] == "gpu-cluster"


async def test_local_mode_loopback_csrf_and_cross_origin_rce_defense(tmp_path: Path) -> None:
    # Default auth_mode when proxy_secret is empty must be "local"
    settings = Settings(
        data_dir=tmp_path / "data",
        auto_bootstrap_local_node=True,
        static_dir=str(tmp_path / "nonexistent-dist"),
    )
    assert settings.auth_mode == "local"
    app = create_swarm_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        local_token = settings.local_node_token_path.read_text(encoding="utf-8").strip()

        # 1. Non-loopback client must be blocked (403) on both /api/v1/overview and /api/v1/auth/session
        remote_transport = httpx.ASGITransport(app=app, client=("198.51.100.7", 50000))
        async with httpx.AsyncClient(transport=remote_transport, base_url="http://127.0.0.1:18770") as client:
            assert (await client.get("/api/v1/overview")).status_code == 403
            assert (await client.get("/api/v1/auth/session")).status_code == 403

        # 2. Loopback client checks session, CSRF, Origin, Sec-Fetch-Site, and Bearer bypass
        loop_transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=loop_transport, base_url="http://127.0.0.1:18770") as client:
            # Cross-origin site trying to read /api/v1/auth/session -> 403 (never leaks csrf_token)
            evil_sess = await client.get(
                "/api/v1/auth/session",
                headers={"Origin": "http://evil.attacker.test"},
            )
            assert evil_sess.status_code == 403

            # Same-origin session -> 200 with csrf_token
            sess = await client.get(
                "/api/v1/auth/session",
                headers={"Origin": "http://127.0.0.1:18770"},
            )
            assert sess.status_code == 200
            sess_data = sess.json()
            assert sess_data["authenticated"] is True
            assert sess_data["auth_mode"] == "local"
            assert sess_data["user_email"] == "local@matrix.localhost"
            assert sess_data["auth_user"] == "local"
            assert sess_data["login_url"] is None
            csrf_token = sess_data["csrf_token"]
            assert isinstance(csrf_token, str) and len(csrf_token) >= 32

            node_body = {
                "id": "csrf-node",
                "display_name": "CSRF Node",
                "role": "workstation",
                "os": "linux",
                "arch": "x86_64",
            }

            # Mutating request WITHOUT X-Matrix-CSRF -> 403 CSRF validation failed
            r_no_csrf = await client.post("/api/v1/nodes", json=node_body)
            assert r_no_csrf.status_code == 403
            assert "CSRF" in r_no_csrf.json()["detail"]

            # Mutating request WITH valid CSRF but mismatched Origin -> 403 Cross-origin blocked
            r_bad_origin = await client.post(
                "/api/v1/nodes",
                json=node_body,
                headers={"X-Matrix-CSRF": csrf_token, "Origin": "https://evil.site"},
            )
            assert r_bad_origin.status_code == 403
            assert "Cross-origin" in r_bad_origin.json()["detail"]

            # Mutating request WITH valid CSRF but Sec-Fetch-Site: cross-site -> 403 Cross-origin blocked
            r_cross_site = await client.post(
                "/api/v1/nodes",
                json=node_body,
                headers={"X-Matrix-CSRF": csrf_token, "Sec-Fetch-Site": "cross-site"},
            )
            assert r_cross_site.status_code == 403
            assert "Cross-origin" in r_cross_site.json()["detail"]

            # Mutating request WITH valid CSRF and same-origin Origin -> 200
            r_ok_csrf = await client.post(
                "/api/v1/nodes",
                json=node_body,
                headers={"X-Matrix-CSRF": csrf_token, "Origin": "http://127.0.0.1:18770"},
            )
            assert r_ok_csrf.status_code == 200

            # Mutating request WITH Bearer local-node-token (CLI/SDK call without CSRF header) -> 200
            r_bearer = await client.post(
                "/api/v1/nodes",
                json={**node_body, "id": "bearer-node", "display_name": "Bearer Node"},
                headers={"Authorization": f"Bearer {local_token}"},
            )
            assert r_bearer.status_code == 200

            # Forged Bearer token on mutating local request -> 403
            r_bad_bearer = await client.post(
                "/api/v1/nodes",
                json={**node_body, "id": "forged-node", "display_name": "Forged"},
                headers={"Authorization": "Bearer mx_forged_invalid_token"},
            )
            assert r_bad_bearer.status_code == 403


def test_local_mode_enforce_csrf_in_tests_and_ws_origin_guard(tmp_path: Path) -> None:
    # 1. enforce_csrf_in_tests=False exempts Starlette TestClient ("testclient") when dev_allow_testclient=True
    cfg_relaxed = make_test_settings(
        tmp_path / "relaxed",
        auth_mode="local",
        proxy_secret="",
        dev_allow_testclient=True,
        enforce_csrf_in_tests=False,
    )
    app_relaxed = create_swarm_app(cfg_relaxed, enable_background_tasks=False)
    with TestClient(app_relaxed) as client:
        r = client.post(
            "/api/v1/nodes",
            json={"id": "tc-node", "display_name": "TC", "role": "workstation", "os": "linux"},
        )
        assert r.status_code == 200

        # WebSocket with mismatched Origin must close with code 1008
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/api/ws", headers={"Origin": "http://evil.attacker"}):
                pass
        assert exc_info.value.code == 1008

        # WebSocket with matching same-origin Origin succeeds and returns snapshot
        with client.websocket_connect("/api/ws", headers={"Origin": "http://testserver"}) as ws:
            snap = ws.receive_json()
            assert snap["type"] == "snapshot"

    # 2. enforce_csrf_in_tests=True strictly enforces CSRF even on testclient
    cfg_strict = make_test_settings(
        tmp_path / "strict",
        auth_mode="local",
        proxy_secret="",
        dev_allow_testclient=True,
        enforce_csrf_in_tests=True,
    )
    app_strict = create_swarm_app(cfg_strict, enable_background_tasks=False)
    with TestClient(app_strict) as client:
        assert (
            client.post(
                "/api/v1/nodes",
                json={"id": "tc-node-2", "display_name": "TC2", "role": "workstation", "os": "linux"},
            ).status_code
            == 403
        )
        csrf = client.get("/api/v1/auth/session").json()["csrf_token"]
        assert (
            client.post(
                "/api/v1/nodes",
                headers={"X-Matrix-CSRF": csrf},
                json={"id": "tc-node-2", "display_name": "TC2", "role": "workstation", "os": "linux"},
            ).status_code
            == 200
        )


def test_token_mode_auto_mint_login_cookie_csrf_bearer_logout_and_ws(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>Matrix Swarm Login Shell</html>", encoding="utf-8")

    cfg = make_test_settings(
        tmp_path,
        auth_mode="token",
        proxy_secret="",
        admin_token="",
        static_dir=str(dist_dir),
        dev_allow_testclient=True,
        enforce_csrf_in_tests=True,
    )
    app = create_swarm_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        # Auto-minted admin-token file must exist with 0o600 permissions
        assert cfg.admin_token_path.is_file()
        mode = stat.S_IMODE(os.stat(cfg.admin_token_path).st_mode)
        assert mode == 0o600
        admin_token = cfg.admin_token_path.read_text(encoding="utf-8").strip()
        assert admin_token.startswith("mxa_") and len(admin_token) >= 32

        # SPA shell is accessible unauthenticated so the React Token Login modal can load
        spa_resp = client.get("/")
        assert spa_resp.status_code == 200
        assert "Matrix Swarm Login Shell" in spa_resp.text

        # Unauthenticated /api/* returns 401; /api/v1/auth/session returns 200 authenticated=False
        assert client.get("/api/v1/overview").status_code == 401
        sess0 = client.get("/api/v1/auth/session")
        assert sess0.status_code == 200
        assert sess0.json()["authenticated"] is False
        assert sess0.json()["auth_mode"] == "token"
        assert sess0.json()["csrf_token"] is None

        # Unauthenticated WebSocket closes with 1008
        with pytest.raises(WebSocketDisconnect) as ws_unauth:
            with client.websocket_connect("/api/ws"):
                pass
        assert ws_unauth.value.code == 1008

        # Wrong token -> 401; evil Origin -> 403
        assert client.post("/api/v1/auth/login", json={"token": "wrong"}).status_code == 401
        assert (
            client.post(
                "/api/v1/auth/login",
                json={"token": admin_token},
                headers={"Origin": "http://evil.example"},
            ).status_code
            == 403
        )

        # Valid login sets HttpOnly SameSite=Strict cookie and returns csrf_token
        login_resp = client.post(
            "/api/v1/auth/login",
            json={"token": admin_token},
            headers={"Origin": "http://testserver"},
        )
        assert login_resp.status_code == 200
        login_data = login_resp.json()
        assert login_data["ok"] is True
        csrf_token = login_data["csrf_token"]
        assert csrf_token
        set_cookie_hdr = login_resp.headers.get("set-cookie", "").lower()
        assert "mx_session=" in set_cookie_hdr
        assert "httponly" in set_cookie_hdr
        assert "samesite=strict" in set_cookie_hdr

        # Cookie-authenticated GET works
        assert client.get("/api/v1/overview").status_code == 200
        sess1 = client.get("/api/v1/auth/session").json()
        assert sess1["authenticated"] is True
        assert sess1["csrf_token"] == csrf_token

        # Cookie-authenticated mutating request REQUIRES BOTH X-Matrix-CSRF AND Origin or Sec-Fetch-Site: same-origin
        node_payload = {"id": "lan-node", "display_name": "LAN", "role": "compute", "os": "linux"}
        assert client.post("/api/v1/nodes", json=node_payload).status_code == 403
        # Valid CSRF without Origin/Sec-Fetch-Site must STILL be rejected for cookie-authenticated writes
        assert (
            client.post(
                "/api/v1/nodes",
                json=node_payload,
                headers={"X-Matrix-CSRF": csrf_token},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/nodes",
                json=node_payload,
                headers={"X-Matrix-CSRF": csrf_token, "Origin": "http://evil.example"},
            ).status_code
            == 403
        )
        # Valid CSRF + matching Origin -> 200
        assert (
            client.post(
                "/api/v1/nodes",
                json=node_payload,
                headers={"X-Matrix-CSRF": csrf_token, "Origin": "http://testserver"},
            ).status_code
            == 200
        )
        # Valid CSRF + Sec-Fetch-Site: same-origin (when Origin absent) -> 200
        assert (
            client.post(
                "/api/v1/nodes",
                json={**node_payload, "id": "lan-node-sfs", "display_name": "LAN-SFS"},
                headers={"X-Matrix-CSRF": csrf_token, "Sec-Fetch-Site": "same-origin"},
            ).status_code
            == 200
        )

        # Cookie-authenticated WebSocket succeeds with matching Origin, blocked on evil Origin
        with pytest.raises(WebSocketDisconnect) as ws_evil:
            with client.websocket_connect("/api/ws", headers={"Origin": "http://evil.example"}):
                pass
        assert ws_evil.value.code == 1008

        with client.websocket_connect("/api/ws", headers={"Origin": "http://testserver"}) as ws:
            assert ws.receive_json()["type"] == "snapshot"

        # Logout MUST enforce same-origin + X-Matrix-CSRF when using cookie session
        assert client.post("/api/v1/auth/logout", headers={"Origin": "http://testserver"}).status_code == 403
        assert client.post("/api/v1/auth/logout", headers={"X-Matrix-CSRF": csrf_token}).status_code == 403
        logout_resp = client.post(
            "/api/v1/auth/logout",
            headers={"Origin": "http://testserver", "X-Matrix-CSRF": csrf_token},
        )
        assert logout_resp.status_code == 200
        assert client.get("/api/v1/overview").status_code == 401
        # Unauthenticated logout returns 401
        assert client.post("/api/v1/auth/logout", headers={"Origin": "http://testserver"}).status_code == 401

        # Direct Bearer admin_token works for GET, mutating POST, logout, and WS WITHOUT CSRF/Origin
        bearer_hdr = {"Authorization": f"Bearer {admin_token}"}
        assert client.get("/api/v1/overview", headers=bearer_hdr).status_code == 200
        assert (
            client.post(
                "/api/v1/nodes",
                json={"id": "lan-node-2", "display_name": "LAN2", "role": "compute", "os": "linux"},
                headers=bearer_hdr,
            ).status_code
            == 200
        )
        assert client.post("/api/v1/auth/logout", headers=bearer_hdr).status_code == 200
        with client.websocket_connect("/api/ws", headers=bearer_hdr) as ws:
            assert ws.receive_json()["type"] == "snapshot"


async def test_proxy_mode_session_endpoint_and_explicit_local_override(tmp_path: Path) -> None:
    # Explicit auth_mode="local" takes precedence even if proxy_secret is set
    local_override = Settings(data_dir=tmp_path / "ov", auth_mode="local", proxy_secret="ignored-secret")
    assert local_override.auth_mode == "local"

    # Proxy mode with custom login_url exposed cleanly by /api/v1/auth/session
    settings = make_test_settings(
        tmp_path,
        auth_mode="proxy",
        proxy_secret="proxy-secret-xyz",
        login_url="/oauth2/start?rd=/",
    )
    app = create_swarm_app(settings, enable_background_tasks=False)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            unauth_s = await client.get("/api/v1/auth/session")
            assert unauth_s.status_code == 200
            assert unauth_s.json()["authenticated"] is False
            assert unauth_s.json()["auth_mode"] == "proxy"
            assert unauth_s.json()["login_url"] == "/oauth2/start?rd=/"

            auth_s = await client.get("/api/v1/auth/session", headers=auth_headers(secret="proxy-secret-xyz"))
            assert auth_s.status_code == 200
            assert auth_s.json()["authenticated"] is True
            assert auth_s.json()["user_email"] == "local@matrix.localhost"
            assert auth_s.json()["login_url"] == "/oauth2/start?rd=/"


async def test_local_mode_dns_rebinding_host_guard_strict_local_bearer_and_no_releases_route(
    tmp_path: Path,
) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>Local SPA</html>", encoding="utf-8")

    settings = Settings(
        data_dir=tmp_path / "data",
        auth_mode="local",
        admin_token="mxa_local_admin_override",
        auto_bootstrap_local_node=True,
        local_node_id="local",
        static_dir=str(dist_dir),
    )
    app = create_swarm_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        local_token = settings.local_node_token_path.read_text(encoding="utf-8").strip()
        loop_transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))

        # 1. DNS Rebinding protection: non-loopback Host headers blocked with 403 across API, session, and SPA
        async with httpx.AsyncClient(transport=loop_transport, base_url="http://evil.rebind.test:18770") as evil_c:
            assert (await evil_c.get("/api/v1/overview")).status_code == 403
            assert (await evil_c.get("/api/v1/auth/session")).status_code == 403
            assert (await evil_c.get("/")).status_code == 403

        async with httpx.AsyncClient(transport=loop_transport, base_url="http://127.0.0.1.evil.com:18770") as evil_c2:
            assert (await evil_c2.get("/api/v1/overview")).status_code == 403

        # Valid loopback Host variants (127.0.0.1, localhost, [::1]) are accepted
        for valid_base in ("http://127.0.0.1:18770", "http://localhost:18770", "http://[::1]:18770"):
            async with httpx.AsyncClient(transport=loop_transport, base_url=valid_base) as ok_c:
                assert (await ok_c.get("/api/v1/overview")).status_code == 200
                assert (await ok_c.get("/api/v1/auth/session")).status_code == 200
                assert (await ok_c.get("/")).status_code == 200

        # 2. Strict local Bearer CSRF-exemption scope: ONLY admin_token or settings.local_node_id's latest token_hash
        async with httpx.AsyncClient(transport=loop_transport, base_url="http://127.0.0.1:18770") as client:
            # Create a remote node using local_token -> succeeds
            r_rem = await client.post(
                "/api/v1/nodes",
                json={"id": "remote-gpu", "display_name": "Remote GPU", "role": "compute", "os": "linux"},
                headers={"Authorization": f"Bearer {local_token}"},
            )
            assert r_rem.status_code == 200
            remote_token = r_rem.json()["token"]

            # Remote node token MUST be rejected for /api/* mutating requests in local mode!
            r_remote_api = await client.post(
                "/api/v1/nodes",
                json={"id": "evil-from-remote", "display_name": "Evil", "role": "compute", "os": "linux"},
                headers={"Authorization": f"Bearer {remote_token}"},
            )
            assert r_remote_api.status_code == 403

            # Admin token IS allowed for /api/* mutating requests in local mode
            r_admin = await client.post(
                "/api/v1/nodes",
                json={"id": "admin-created", "display_name": "Admin Node", "role": "compute", "os": "linux"},
                headers={"Authorization": "Bearer mxa_local_admin_override"},
            )
            assert r_admin.status_code == 200

            # Rotate local node token -> old local token immediately fails, new local token succeeds
            rot = await client.post(
                "/api/v1/nodes/local/rotate-token",
                headers={"Authorization": f"Bearer {local_token}"},
            )
            assert rot.status_code == 200
            new_local_token = rot.json()["token"]
            assert (
                await client.post(
                    "/api/v1/nodes",
                    json={"id": "after-rot-old", "display_name": "Old", "role": "compute", "os": "linux"},
                    headers={"Authorization": f"Bearer {local_token}"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/api/v1/nodes",
                    json={"id": "after-rot-new", "display_name": "New", "role": "compute", "os": "linux"},
                    headers={"Authorization": f"Bearer {new_local_token}"},
                )
            ).status_code == 200

            # 3. Deprecated unauthenticated /ingest/v1/releases/... download route is removed (404)
            rel_dir = settings.data_dir / "releases"
            rel_dir.mkdir(parents=True, exist_ok=True)
            (rel_dir / "matrix-agent-linux-x86_64-musl").write_bytes(b"binary")
            assert (await client.get("/ingest/v1/releases/matrix-agent-linux-x86_64-musl")).status_code == 404

    # 4. WebSocket in local mode rejects non-loopback Host header (DNS Rebinding)
    cfg_ws = make_test_settings(
        tmp_path / "ws_rebind",
        auth_mode="local",
        proxy_secret="",
        dev_allow_testclient=True,
    )
    app_ws = create_swarm_app(cfg_ws, enable_background_tasks=False)
    with TestClient(app_ws) as ws_client:
        with pytest.raises(WebSocketDisconnect) as exc_rebind:
            with ws_client.websocket_connect(
                "/api/ws",
                headers={"Host": "evil.rebind.test:18770", "Origin": "http://evil.rebind.test:18770"},
            ):
                pass
        assert exc_rebind.value.code == 1008
