from __future__ import annotations

from contextlib import asynccontextmanager
import importlib.util
import json
from pathlib import Path
import sys
import time
from typing import Any, AsyncIterator, Sequence

from fastapi import FastAPI
import pytest

from matrix_swarm.hub.config import AuthMode, Settings
from matrix_swarm.hub.db import generate_node_token
from matrix_swarm.hub.main import create_app, create_swarm_app


@pytest.fixture(autouse=True)
def _isolate_hub_test_env() -> Any:
    """Keep hub tests hermetic even when executed inside a managed Matrix Swarm worker shell."""
    with pytest.MonkeyPatch.context() as mp:
        for env_key in (
            "MATRIX_SWARM_ID",
            "MATRIX_SWARM_MANAGED_WORKER",
            "MATRIX_SWARM_MEMBER",
            "MATRIX_SWARM_ROLE",
            "MATRIX_SWARM_SPAWN_NONCE",
            "MATRIX_AUTH_MODE",
            "MATRIX_PROXY_SECRET",
            "MATRIX_ADMIN_TOKEN",
            "MATRIX_MODELS_CONFIG",
            "MATRIX_DATA_DIR",
        ):
            mp.delenv(env_key, raising=False)
        yield


DEFAULT_TEST_NODES: tuple[tuple[str, str, str, str], ...] = (
    ("gpu-cluster", "compute", "linux", "x86_64"),
    ("gpu-box-01", "compute", "linux", "x86_64"),
    ("dev-laptop", "workstation", "linux", "x86_64"),
    ("mac", "workstation", "macos", "arm64"),
    ("win", "workstation", "windows", "x86_64"),
)


def make_test_settings(
    tmp_path: Path,
    *,
    auth_mode: AuthMode | None = None,
    proxy_secret: str = "test-secret-32bytes-hex",
    admin_token: str = "",
    login_url: str | None = None,
    dev_bypass_auth: bool = False,
    dev_allow_testclient: bool = False,
    enforce_csrf_in_tests: bool = False,
    auto_bootstrap_local_node: bool = False,
    local_node_id: str = "local",
    local_node_name: str = "",
    static_dir: str = "",
    models_config: str = "",
) -> Settings:
    kwargs: dict[str, Any] = {
        "data_dir": tmp_path / "data",
        "proxy_secret": proxy_secret,
        "admin_token": admin_token,
        "login_url": login_url,
        "allowed_emails": "local@matrix.localhost",
        "dev_bypass_auth": dev_bypass_auth,
        "dev_allow_testclient": dev_allow_testclient,
        "enforce_csrf_in_tests": enforce_csrf_in_tests,
        "auto_bootstrap_local_node": auto_bootstrap_local_node,
        "local_node_id": local_node_id,
        "local_node_name": local_node_name,
        "static_dir": static_dir or str(tmp_path / "nonexistent-dist"),
        "models_config": models_config,
        "latest_agent_version": "0.1.0",
        "public_url": "http://127.0.0.1:18770",
    }
    if auth_mode is not None:
        kwargs["auth_mode"] = auth_mode
    return Settings(**kwargs)


def auth_headers(
    secret: str = "test-secret-32bytes-hex",
    email: str = "local@matrix.localhost",
) -> dict[str, str]:
    return {
        "X-Matrix-Proxy-Secret": secret,
        "X-Forwarded-Email": email,
    }


def make_metrics_payload(
    *,
    ts: int,
    hostname: str = "gpu-cluster",
    os_name: str = "linux",
    cpu_pct: float = 34.2,
    cpu_temp_c: float | None = 52.0,
    disk_pct: float = 42.0,
    disk_used: int = 840_000_000_000,
    disk_total: int = 2_000_000_000_000,
    gpus: list[dict[str, Any]] | None = None,
    battery: dict[str, Any] | None = None,
    thermal_state: str | None = None,
    pressure_level: str | None = None,
) -> dict[str, Any]:
    if gpus is None:
        gpus = [
            {
                "index": 0,
                "vendor": "nvidia",
                "name": "NVIDIA L20",
                "util_pct": 88.0,
                "mem_used_mb": 38400.0,
                "mem_total_mb": 46068.0,
                "temp_c": 67.0,
                "power_w": 245.5,
                "power_limit_w": 350.0,
                "fan_pct": 54.0,
                "sm_clock_mhz": 2520,
                "mem_clock_mhz": 9001,
                "pcie_gen": 4,
                "pcie_width": 16,
                "ecc_errors": 0,
                "processes": [
                    {
                        "pid": 41209,
                        "name": "python3",
                        "command": "python3 train.py --cfg l20.yaml",
                        "user": "worker",
                        "mem_mb": 38120.0,
                        "gpu_pct": None,
                        "elapsed_sec": 7240,
                    }
                ],
            }
        ]
    return {
        "agent_version": "0.1.0",
        "timestamp": ts,
        "host": {
            "hostname": hostname,
            "os": os_name,
            "os_version": "Ubuntu 22.04.5 LTS",
            "kernel": "5.15.0-generic",
            "arch": "x86_64" if os_name != "macos" else "arm64",
            "cpu_model": "Intel Xeon",
            "cpu_cores_logical": 64,
            "uptime_sec": 1824000,
            "ips": {
                "lan": "10.0.0.12",
                "tailscale": "100.66.1.5",
                "public": None,
            },
        },
        "cpu": {
            "usage_pct": cpu_pct,
            "load_1": 6.4,
            "load_5": 5.8,
            "load_15": 4.9,
            "temp_c": cpu_temp_c,
        },
        "memory": {
            "total_bytes": 274_877_906_944,
            "used_bytes": 96_207_267_430,
            "cached_bytes": 42_000_000_000,
            "usage_pct": 35.0,
            "swap_total_bytes": 8_589_934_592,
            "swap_used_bytes": 0,
            "pressure_level": pressure_level,
        },
        "disks": [
            {
                "mount": "/",
                "fs": "ext4",
                "total_bytes": disk_total,
                "used_bytes": disk_used,
                "usage_pct": disk_pct,
                "inode_pct": 12.5,
                "read_bps": 1024000.0,
                "write_bps": 512000.0,
            }
        ],
        "network": {
            "rx_bytes_per_sec": 1245000.0,
            "tx_bytes_per_sec": 438000.0,
            "tcp_connections": 214,
            "process_count": 132,
        },
        "gpus": gpus,
        "sensors": {
            "temperatures": [
                {"label": "Package id 0", "temp_c": cpu_temp_c or 50.0, "crit_c": 100.0}
            ],
            "fans": [{"label": "CPU Fan", "rpm": 2340}],
            "power_w": 38.4,
            "thermal_state": thermal_state,
        },
        "battery": battery,
    }


def load_bootstrap_tokens(tmp_path: Path) -> dict[str, str]:
    tokens_file = tmp_path / "data" / "bootstrap-tokens.json"
    return json.loads(tokens_file.read_text(encoding="utf-8"))


async def seed_test_nodes_async(
    db: Any,
    node_specs: Sequence[tuple[str, str, str, str]] = DEFAULT_TEST_NODES,
) -> dict[str, str]:
    """Dynamically register test nodes directly into SQLite (since production SEED_NODES == [])."""
    now = int(time.time())
    tokens: dict[str, str] = {}
    for idx, (nid, role, os_name, arch) in enumerate(node_specs, start=1):
        tok, tok_hash, tok_prefix = generate_node_token()
        tokens[nid] = tok
        await db.execute(
            """
            INSERT OR IGNORE INTO nodes (
                id, slot_code, display_name, role, os, arch,
                token_hash, token_prefix, status, sort_order, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unknown', ?, ?)
            """,
            (nid, f"N{idx:02d}", nid, role, os_name, arch, tok_hash, tok_prefix, idx, now),
        )
    await db.commit()
    return tokens


def seed_test_nodes_sync(
    client: Any,
    node_specs: Sequence[tuple[str, str, str, str]] = DEFAULT_TEST_NODES,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """Register test nodes via POST /api/v1/nodes on a Starlette TestClient."""
    hdrs = dict(headers) if headers is not None else auth_headers()
    if "X-Matrix-Proxy-Secret" not in hdrs and "X-Matrix-CSRF" not in hdrs and "Authorization" not in hdrs:
        sess = client.get("/api/v1/auth/session")
        if sess.status_code == 200 and sess.json().get("csrf_token"):
            hdrs["X-Matrix-CSRF"] = sess.json()["csrf_token"]
    tokens: dict[str, str] = {}
    for nid, role, os_name, arch in node_specs:
        r = client.post(
            "/api/v1/nodes",
            headers=hdrs,
            json={
                "id": nid,
                "display_name": nid,
                "role": role,
                "os": os_name,
                "arch": arch,
            },
        )
        assert r.status_code == 200, f"Failed to register test node {nid}: {r.status_code} {r.text}"
        tokens[nid] = r.json()["token"]
    return tokens


def create_seeded_test_app(
    settings: Settings,
    *,
    node_specs: Sequence[tuple[str, str, str, str]] = DEFAULT_TEST_NODES,
    **kwargs: Any,
) -> FastAPI:
    """Test-only helper that seeds multi-node test fixtures during lifespan (production SEED_NODES == [])."""
    app = create_swarm_app(settings, **kwargs)
    orig_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _seeded_lifespan(a: FastAPI) -> AsyncIterator[None]:
        async with orig_lifespan(a):
            tokens = await seed_test_nodes_async(a.state.db, node_specs)
            if not settings.bootstrap_tokens_path.exists():
                settings.data_dir.mkdir(parents=True, exist_ok=True)
                settings.bootstrap_tokens_path.write_text(
                    json.dumps(tokens, indent=2) + "\n",
                    encoding="utf-8",
                )
            yield

    app.router.lifespan_context = _seeded_lifespan
    return app


def load_sdk_modules() -> tuple[Any, Any]:
    """Return canonical matrix_swarm.sdk modules so mocks share a single module instance across test suites."""
    from matrix_swarm.sdk import matrix_swarm as sdk_client_mod
    from matrix_swarm.sdk import matrix_swarmd as sdk_daemon_mod

    return sdk_client_mod, sdk_daemon_mod
