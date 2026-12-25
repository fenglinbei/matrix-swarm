from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import struct
import zlib

import httpx
import pytest

from matrix_swarm.hub.main import create_app
from conftest import auth_headers, make_test_settings

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_PUBLIC_DIR = REPO_ROOT / "web" / "public"
NGINX_CONF_PATH = REPO_ROOT / "deploy" / "nginx" / "matrix-swarm.example.conf"

PUBLIC_PWA_FILES = (
    ("favicon.svg", "image/svg+xml"),
    ("manifest.webmanifest", "application/manifest+json"),
    ("apple-touch-icon.png", "image/png"),
    ("pwa-192.png", "image/png"),
    ("pwa-512.png", "image/png"),
    ("pwa-maskable-512.png", "image/png"),
)


def _read_png_dimensions_and_corner_alpha(raw: bytes) -> tuple[int, int, int]:
    assert raw[:8] == b"\x89PNG\r\n\x1a\n", "invalid PNG signature"
    ihdr_len = struct.unpack(">I", raw[8:12])[0]
    assert raw[12:16] == b"IHDR" and ihdr_len == 13
    width, height, bit_depth, color_type = struct.unpack(">IIBB", raw[16:26])
    assert bit_depth == 8 and color_type == 6

    idat_chunks: list[bytes] = []
    pos = 8
    while pos < len(raw):
        chunk_len = struct.unpack(">I", raw[pos : pos + 4])[0]
        chunk_type = raw[pos + 4 : pos + 8]
        chunk_data = raw[pos + 8 : pos + 8 + chunk_len]
        if chunk_type == b"IDAT":
            idat_chunks.append(chunk_data)
        pos += 12 + chunk_len
        if chunk_type == b"IEND":
            break

    decompressed = zlib.decompress(b"".join(idat_chunks))
    # First pixel RGBA alpha (filter byte at index 0, RGBA at 1..4)
    corner_alpha = decompressed[4]
    return width, height, corner_alpha


async def test_pwa_manifest_and_icons_unauthed_and_protected_routes_fail_closed(
    tmp_path: Path,
) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html><body>Matrix Monitor</body></html>", encoding="utf-8")

    # Copy actual generated public PWA assets (including sw.js) into temp dist dir
    for fname in (
        "favicon.svg",
        "manifest.webmanifest",
        "apple-touch-icon.png",
        "pwa-192.png",
        "pwa-512.png",
        "pwa-maskable-512.png",
        "sw.js",
    ):
        src = WEB_PUBLIC_DIR / fname
        assert src.is_file(), f"Missing generated PWA asset: {src}"
        shutil.copy2(src, dist_dir / fname)

    settings = make_test_settings(tmp_path, static_dir=str(dist_dir))
    app = create_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Whitelisted public PWA metadata & icons succeed without proxy auth headers
            for filename, expected_ct in PUBLIC_PWA_FILES:
                resp = await client.get(f"/{filename}")
                assert resp.status_code == 200, f"Expected 200 on /{filename}, got {resp.status_code}"
                content_type = resp.headers.get("content-type", "")
                assert expected_ct in content_type, (
                    f"Expected content-type containing {expected_ct!r} for /{filename}, got {content_type!r}"
                )
                assert len(resp.content) > 0

            # Validate manifest schema and 3 required shortcuts
            manifest = (await client.get("/manifest.webmanifest")).json()
            assert manifest["display"] == "standalone"
            assert "display_override" not in manifest
            assert manifest["start_url"] == "/"
            assert manifest["scope"] == "/"
            assert manifest["background_color"] == "#0A0C0F"
            assert manifest["theme_color"] == "#0E1115"
            icon_srcs = {item["src"] for item in manifest["icons"]}
            assert {
                "/pwa-192.png",
                "/pwa-512.png",
                "/pwa-maskable-512.png",
                "/favicon.svg",
            }.issubset(icon_srcs)
            shortcut_urls = [item["url"] for item in manifest["shortcuts"]]
            assert shortcut_urls == ["/#swarm", "/#quotas", "/#nodes"]

            # Validate PNG headers, dimensions, and opaque full-bleed corners for Apple & maskable
            for png_name, expected_dim, expect_opaque_corner in (
                ("apple-touch-icon.png", 180, True),
                ("pwa-192.png", 192, False),
                ("pwa-512.png", 512, False),
                ("pwa-maskable-512.png", 512, True),
            ):
                png_bytes = (await client.get(f"/{png_name}")).content
                w, h, corner_alpha = _read_png_dimensions_and_corner_alpha(png_bytes)
                assert (w, h) == (expected_dim, expected_dim), (
                    f"{png_name}: expected {expected_dim}x{expected_dim}, got {w}x{h}"
                )
                if expect_opaque_corner:
                    assert corner_alpha == 255, f"{png_name} must have opaque full-bleed corners"

            # 2. Protected routes MUST remain protected without auth headers (zero auth regression)
            for protected_path in ("/", "/sw.js", "/api/v1/overview", "/assets/main.js"):
                unauth_resp = await client.get(protected_path)
                assert unauth_resp.status_code in (401, 403), (
                    f"Auth regression: {protected_path} returned {unauth_resp.status_code} without auth headers"
                )

            # 3. Protected routes work normally with valid oauth2-proxy headers
            root_authed = await client.get("/", headers=auth_headers())
            assert root_authed.status_code == 200
            assert "Matrix Monitor" in root_authed.text

            sw_authed = await client.get("/sw.js", headers=auth_headers())
            assert sw_authed.status_code == 200
            assert "MX_NOTIFICATION_OPEN" in sw_authed.text


async def test_missing_whitelisted_pwa_asset_returns_404_not_spa_html(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>Secret Shell</html>", encoding="utf-8")

    settings = make_test_settings(tmp_path, static_dir=str(dist_dir))
    app = create_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for filename, _ in PUBLIC_PWA_FILES:
                resp = await client.get(f"/{filename}")
                assert resp.status_code == 404
                assert "Secret Shell" not in resp.text


def test_nginx_config_whitelists_exact_pwa_paths_with_header_stripping() -> None:
    if not NGINX_CONF_PATH.is_file():
        pytest.skip(f"Deployment template not present in isolated hub slice: {NGINX_CONF_PATH}")
    conf = NGINX_CONF_PATH.read_text(encoding="utf-8")

    required_paths = (
        "/favicon.svg",
        "/manifest.webmanifest",
        "/apple-touch-icon.png",
        "/pwa-192.png",
        "/pwa-512.png",
        "/pwa-maskable-512.png",
    )
    for path in required_paths:
        pattern = re.compile(
            rf"location\s*=\s*{re.escape(path)}\s*\{{(?P<body>[^}}]+)\}}",
            re.MULTILINE,
        )
        m = pattern.search(conf)
        assert m is not None, f"Missing exact nginx location block for {path}"
        body = m.group("body")
        assert "auth_request off;" in body, f"{path} block missing auth_request off"
        for stripped_header in (
            'proxy_set_header Cookie "";',
            'proxy_set_header Authorization "";',
            'proxy_set_header X-Matrix-Proxy-Secret "";',
            'proxy_set_header X-Forwarded-Email "";',
        ):
            assert stripped_header in body, f"{path} block missing {stripped_header}"

    # /sw.js must NOT be exempted from oauth2-proxy auth_request
    assert re.search(r"location\s*=\s*/sw\.js\b", conf) is None


def test_service_worker_is_oauth2_proxy_safe() -> None:
    sw_text = (WEB_PUBLIC_DIR / "sw.js").read_text(encoding="utf-8")
    for required_guard in (
        "request.mode === 'navigate'",
        "/api/",
        "/ingest/",
        "/oauth2/",
        "/healthz",
        "/install-agent.",
        "notificationclick",
        "MX_NOTIFICATION_OPEN",
        "clients.openWindow",
    ):
        assert required_guard in sw_text, f"sw.js missing required guard/handler: {required_guard}"
    # Verify manifest file parses cleanly
    manifest_data = json.loads((WEB_PUBLIC_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert manifest_data["display"] == "standalone"


async def test_human_approve_done_broadcasts_entered_merge_review_and_source_seq(
    tmp_path: Path,
) -> None:
    from matrix_swarm.hub.swarm import append_board_message

    settings = make_test_settings(tmp_path)
    app = create_app(settings, enable_background_tasks=False)

    class CapturingWsManager:
        def __init__(self) -> None:
            self.frames: list[dict[str, object]] = []

        async def broadcast(self, payload: dict[str, object]) -> None:
            self.frames.append(payload)

    async with app.router.lifespan_context(app):
        db = app.state.db
        bus = app.state.swarm_bus
        cap = CapturingWsManager()
        now = 1798207000

        await db.execute(
            """
            INSERT INTO swarms (
                swarm_id, title, project, repo_root, home_node, base_branch, base_commit,
                merge_policy, model_routing, status, head_seq, compact_seq, coordinator_epoch,
                last_activity_at, last_stall_seq, created_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "swm_mr_test",
                "Human Approve Test",
                "matrix-monitor",
                "/tmp/repo",
                "dev-laptop",
                "main",
                "deadbeef",
                "human_approve",
                "hetero-review",
                "active",
                0,
                0,
                1,
                now,
                0,
                "node:dev-laptop",
                now,
            ),
        )
        await db.execute(
            """
            INSERT INTO swarm_channels (swarm_id, channel, topic, archived, created_by, created_at)
            VALUES (?, 'main', 'main', 0, 'coordinator', ?)
            """,
            ("swm_mr_test", now),
        )
        for name, role, block_reason in (
            ("coordinator", "coordinator", None),
            ("blocked-author", "author", "out_of_scope"),
            ("clean-author", "author", None),
            ("verifier", "verifier", None),
        ):
            await db.execute(
                """
                INSERT INTO swarm_members (
                    swarm_id, name, node_id, agent_kind, driver, provider_model, model_family,
                    role, workspace_mode, state, block_reason, channels_json, owned_paths_json,
                    lease_ids_json, diff_stat_json, diff_out_of_scope_json, log_tail_json,
                    last_seen_seq, heartbeat_at, added_by, created_at, updated_at
                ) VALUES (?, ?, 'dev-laptop', 'antigravity', 'attach', 'neon', 'gemini', ?, 'inherit', 'waiting', ?, '["main"]', '[]', '[]', '{}', '[]', '[]', 0, ?, 'coordinator', ?, ?)
                """,
                ("swm_mr_test", name, role, block_reason, now, now, now),
            )
        await db.commit()

        # 1. Author already blocked with out_of_scope -> must NOT enter merge_review
        cap.frames.clear()
        await append_board_message(
            db,
            bus,
            cap,  # type: ignore[arg-type]
            swarm_id="swm_mr_test",
            channel="main",
            author="blocked-author",
            text="[done] attempted done while out_of_scope",
            now=now + 1,
        )
        assert len(cap.frames) == 1
        assert cap.frames[0]["event"] == "post"
        assert cap.frames[0]["data"]["entered_merge_review"] is False  # type: ignore[index]

        # 2. Verifier posting [done] -> must NOT enter merge_review
        cap.frames.clear()
        await append_board_message(
            db,
            bus,
            cap,  # type: ignore[arg-type]
            swarm_id="swm_mr_test",
            channel="main",
            author="verifier",
            text="[done] GO",
            now=now + 2,
        )
        assert len(cap.frames) == 1
        assert cap.frames[0]["event"] == "post"
        assert cap.frames[0]["data"]["entered_merge_review"] is False  # type: ignore[index]

        # 3. Unblocked author posting [done] -> enters merge_review and broadcasts matching source_seq
        cap.frames.clear()
        msg3 = await append_board_message(
            db,
            bus,
            cap,  # type: ignore[arg-type]
            swarm_id="swm_mr_test",
            channel="main",
            author="clean-author",
            text="[done] slice ready",
            now=now + 3,
        )
        assert len(cap.frames) == 2
        post_f, state_f = cap.frames[0], cap.frames[1]
        assert post_f["event"] == "post"
        assert post_f["data"]["entered_merge_review"] is True  # type: ignore[index]
        assert state_f["event"] == "member_state"
        assert state_f["data"]["entered_merge_review"] is True  # type: ignore[index]
        assert state_f["data"]["source_seq"] == msg3["seq"]  # type: ignore[index]
        assert state_f["data"]["member"]["block_reason"] == "merge_review"  # type: ignore[index]
