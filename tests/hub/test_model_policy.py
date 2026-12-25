"""Tests for declarative models.yaml hot reload, strict_whitelist toggle, keyword_model_guards,
driver='auto' native-CLI-first resolution, and create_swarm_app plugin hooks."""

from __future__ import annotations

import os
from pathlib import Path
import time

from fastapi import APIRouter
import pytest
from starlette.testclient import TestClient

from matrix_swarm.hub.main import _resolve_static_dir, create_swarm_app
from matrix_swarm.hub.model_policy import (
    ModelPolicyError,
    catalog_supports_model,
    filter_and_expand_catalog_models,
    get_model_policy,
    resolve_explicit_model_spec,
)
from conftest import auth_headers, make_test_settings, seed_test_nodes_sync


def test_default_models_yaml_inclusive_public_cli_models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MATRIX_MODELS_CONFIG", raising=False)
    policy = get_model_policy(force_reload=True)
    assert policy.strict_whitelist is False
    assert policy.allow_unlisted_catalog_models is True

    # Public standard CLI models are recognized out-of-the-box
    for spec, expected_prov, expected_fam in (
        ("claude/claude-opus-4-6", "claude", "claude"),
        ("claude/claude-sonnet-4-5", "claude", "claude"),
        ("codex/gpt-5.4", "codex", "codex"),
        ("codex/gpt-5.3-codex", "codex", "codex"),
        ("codex/o3", "codex", "codex"),
        ("codex/o4-mini", "codex", "codex"),
        ("antigravity/gemini-2.5-pro", "antigravity", "gemini"),
        ("antigravity/gemini-3.1-pro", "antigravity", "gemini"),
    ):
        resolved = resolve_explicit_model_spec(spec)
        assert resolved is not None, spec
        assert resolved[0] == expected_prov
        assert resolved[3] == expected_fam

    # Custom unlisted catalog models are preserved under strict_whitelist: false
    default_m, expanded = filter_and_expand_catalog_models(
        "codex",
        ["gpt-5.4", "gpt-5.9-custom-preview", "gpt-6-astra"],
        "gpt-5.4",
    )
    assert default_m.startswith("gpt-5.4")
    assert "gpt-5.9-custom-preview" in expanded
    assert not any("gpt-6-astra" in m for m in expanded)
    assert catalog_supports_model(expanded, "codex/gpt-5.9-custom-preview")
    assert catalog_supports_model(expanded, "codex/gpt-5.4@high")

    # Explicitly disallowed deprecated slugs still raise DISALLOWED_MODEL
    with pytest.raises(ModelPolicyError) as exc_info:
        resolve_explicit_model_spec("codex/gpt-6-astra")
    assert exc_info.value.code == "DISALLOWED_MODEL"


def test_models_yaml_mtime_hot_reload_strict_whitelist_and_custom_keyword_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_yaml = tmp_path / "models.yaml"
    custom_yaml.write_text(
        """
version: 1
strict_whitelist: false
allow_unlisted_catalog_models: true
approved_base_models:
  gemini-4-neon:
    provider: antigravity
    family: gemini
    tiers: [low, medium, high, xhigh]
    default_tier: xhigh
    catalog_tiers: [xhigh, high]
    tier_format: slug
    patterns: ["^(?:gemini-(?:4-)?)?neon(?:-(low|medium|high|xhigh))?$"]
  gpt-6.3-astra:
    provider: codex
    family: codex
    tiers: [low, medium, high, max]
    default_tier: max
    catalog_tiers: [max, high]
    tier_format: at
    patterns: ["^(?:gpt-)?6\\\\.3-astra$"]
role_presets:
  author:
    - [antigravity, gemini-4-neon-xhigh, gemini]
    - [codex, "gpt-6.3-astra@max", codex]
  verifier:
    - [codex, "gpt-6.3-astra@max", codex]
    - [antigravity, gemini-4-neon-xhigh, gemini]
disallowed_models: []
keyword_model_guards: []
""".strip()
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MATRIX_MODELS_CONFIG", str(custom_yaml))

    # 1. Under strict_whitelist: false, unlisted core model is accepted
    res_open = resolve_explicit_model_spec("codex/gpt-5.9-experimental")
    assert res_open is not None and res_open[0] == "codex"

    # 2. Mutate models.yaml in-place to enable strict_whitelist: true AND add a custom keyword guard
    cfg = make_test_settings(tmp_path)
    app = create_swarm_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        tokens = seed_test_nodes_sync(client, (("local", "workstation", "linux", "x86_64"),))
        node_hdr = {"Authorization": f"Bearer {tokens['local']}"}

        client.post(
            "/ingest/v1/swarm/models",
            headers=node_hdr,
            json={
                "replace_all": True,
                "items": [
                    {
                        "provider": "antigravity",
                        "family": "gemini",
                        "driver": "cli",
                        "default_model": "gemini-4-neon-xhigh",
                        "models": ["gemini-4-neon-xhigh"],
                    },
                    {
                        "provider": "codex",
                        "family": "codex",
                        "driver": "cli",
                        "default_model": "gpt-6.3-astra",
                        "models": ["gpt-6.3-astra"],
                    },
                ],
            },
        )
        sid = client.post(
            "/ingest/v1/swarm",
            headers=node_hdr,
            json={"title": "Hot Reload Test", "project": "demo"},
        ).json()["swarm"]["swarm_id"]

        # Hot-rewrite YAML without restarting Hub (bump mtime explicitly to defeat coarse FS timestamps)
        custom_yaml.write_text(
            """
version: 1
strict_whitelist: true
allow_unlisted_catalog_models: false
approved_base_models:
  gemini-4-neon:
    provider: antigravity
    family: gemini
    tiers: [low, medium, high, xhigh]
    default_tier: xhigh
    catalog_tiers: [xhigh, high]
    tier_format: slug
    patterns: ["^(?:gemini-(?:4-)?)?neon(?:-(low|medium|high|xhigh))?$"]
  gpt-6.3-astra:
    provider: codex
    family: codex
    tiers: [low, medium, high, max]
    default_tier: max
    catalog_tiers: [max, high]
    tier_format: at
    patterns: ["^(?:gpt-)?6\\\\.3-astra$"]
role_presets:
  author:
    - [antigravity, gemini-4-neon-xhigh, gemini]
    - [codex, "gpt-6.3-astra@max", codex]
  verifier:
    - [codex, "gpt-6.3-astra@max", codex]
    - [antigravity, gemini-4-neon-xhigh, gemini]
disallowed_models: []
keyword_model_guards:
  - id: vault_compliance_guard
    enabled: true
    error_code: VAULT_GUARD_BLOCKED
    blocked_base_models: ["gpt-6.3-astra"]
    fallback_base_model: "gemini-4-neon"
    warning: "Vault compliance: do not use gpt-6.3-astra for SECRET_VAULT tasks."
    keywords_regex: "(?i)SECRET_VAULT"
""".strip()
            + "\n",
            encoding="utf-8",
        )
        future_t = time.time() + 5.0
        os.utime(custom_yaml, (future_t, future_t))

        # strict_whitelist=true hot-reloaded immediately
        with pytest.raises(ModelPolicyError) as exc_strict:
            resolve_explicit_model_spec("codex/gpt-5.9-experimental")
        assert exc_strict.value.code == "DISALLOWED_MODEL"

        # Custom hot-reloaded keyword_model_guard blocks explicit codex/gpt-6.3-astra@max
        r_blocked = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "vault-rev",
                "role": "verifier",
                "driver": "cli",
                "provider_model": "codex/gpt-6.3-astra@max",
                "brief": "Audit SECRET_VAULT encryption module.",
            },
        )
        assert r_blocked.status_code == 409
        assert r_blocked.json()["detail"]["code"] == "VAULT_GUARD_BLOCKED"
        assert r_blocked.json()["detail"]["guard_id"] == "vault_compliance_guard"

        # Auto-routing avoids blocked gpt-6.3-astra and picks gemini-4-neon-xhigh instead
        r_auto = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "vault-auto",
                "role": "verifier",
                "driver": "auto",
                "brief": "Audit SECRET_VAULT encryption module.",
            },
        )
        assert r_auto.status_code == 200, r_auto.text
        assert r_auto.json()["members"][0]["provider_model"] == "antigravity/gemini-4-neon-xhigh"


def test_driver_auto_native_cli_first_and_paseo_ready_gate(tmp_path: Path) -> None:
    cfg = make_test_settings(tmp_path)
    app = create_swarm_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        tokens = seed_test_nodes_sync(
            client,
            (
                ("cli-only-node", "workstation", "linux", "x86_64"),
                ("paseo-node", "workstation", "linux", "x86_64"),
                ("empty-node", "workstation", "linux", "x86_64"),
                ("attach-only-node", "workstation", "linux", "x86_64"),
            ),
        )
        h_cli = {"Authorization": f"Bearer {tokens['cli-only-node']}"}
        h_paseo = {"Authorization": f"Bearer {tokens['paseo-node']}"}
        h_empty = {"Authorization": f"Bearer {tokens['empty-node']}"}
        h_att = {"Authorization": f"Bearer {tokens['attach-only-node']}"}

        # 1. cli-only-node has paseo_ready=False, reports both paseo & cli entries -> driver='auto' MUST pick 'cli'
        client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=h_cli,
            json={
                "timeout_sec": 0.0,
                "paseo_ready": False,
                "catalog": [
                    {"provider": "codex", "family": "codex", "driver": "paseo", "default_model": "gpt-6.3-astra", "models": ["gpt-6.3-astra"]},
                    {"provider": "codex", "family": "codex", "driver": "cli", "default_model": "gpt-6.3-astra", "models": ["gpt-6.3-astra"]},
                    {"provider": "claude", "family": "claude", "driver": "cli", "default_model": "claude-opus-4-6", "models": ["claude-opus-4-6"]},
                ],
            },
        )

        # 2. paseo-node has paseo_ready=True -> driver='auto' picks 'paseo' when paseo catalog exists
        client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=h_paseo,
            json={
                "timeout_sec": 0.0,
                "paseo_ready": True,
                "catalog": [
                    {"provider": "codex", "family": "codex", "driver": "paseo", "default_model": "gpt-6.3-astra", "models": ["gpt-6.3-astra"]},
                    {"provider": "codex", "family": "codex", "driver": "cli", "default_model": "gpt-6.3-astra", "models": ["gpt-6.3-astra"]},
                ],
            },
        )

        # 3. attach-only-node reports only attach catalog and paseo_ready=False -> driver='auto' picks 'attach'
        client.post(
            "/ingest/v1/swarm/models",
            headers=h_att,
            json={
                "replace_all": True,
                "items": [
                    {"provider": "codex", "family": "codex", "driver": "attach", "default_model": "gpt-5.4", "models": ["gpt-5.4"]},
                ],
            },
        )

        sid = client.post(
            "/ingest/v1/swarm",
            headers=h_cli,
            json={"title": "Driver Auto Test", "project": "demo"},
        ).json()["swarm"]["swarm_id"]

        # Omitting driver defaults to 'auto' -> native 'cli' on cli-only-node (zero Paseo required!)
        r1 = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=h_cli,
            json={"name": "w-cli", "node_id": "cli-only-node", "role": "verifier", "brief": "Verify via CLI"},
        )
        assert r1.status_code == 200, r1.text
        assert r1.json()["members"][0]["driver"] == "cli"

        # Explicit driver='auto' on paseo_ready=True node -> picks 'paseo'
        r2 = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=h_paseo,
            json={"name": "w-paseo", "node_id": "paseo-node", "role": "verifier", "driver": "auto", "brief": "Verify via Paseo"},
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["members"][0]["driver"] == "paseo"

        # Node with no catalog & no daemon heartbeat yet -> driver='auto' defaults to native 'cli'
        r3 = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=h_empty,
            json={"name": "w-empty", "node_id": "empty-node", "role": "verifier", "driver": "auto", "brief": "No Paseo"},
        )
        assert r3.status_code == 200, r3.text
        assert r3.json()["members"][0]["driver"] == "cli"

        # Node with only attach catalog -> driver='auto' picks 'attach'
        r4 = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=h_att,
            json={"name": "w-att", "node_id": "attach-only-node", "role": "verifier", "driver": "auto", "brief": "Attach fallback"},
        )
        assert r4.status_code == 200, r4.text
        assert r4.json()["members"][0]["driver"] == "attach"


def test_create_swarm_app_extra_routers_and_static_dir_resolution(tmp_path: Path) -> None:
    custom_router = APIRouter(prefix="/api/v1/custom-plugin")

    @custom_router.get("/ping")
    async def plugin_ping() -> dict[str, bool]:
        return {"plugin_ok": True}

    dist_dir = tmp_path / "custom-dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>Custom Dist</html>", encoding="utf-8")

    # _resolve_static_dir prefers explicit cfg.static_dir when index.html exists
    assert _resolve_static_dir(str(dist_dir)) == dist_dir

    cfg = make_test_settings(tmp_path, static_dir=str(dist_dir))
    app = create_swarm_app(cfg, enable_background_tasks=False, extra_routers=[custom_router])
    with TestClient(app) as client:
        # extra_router works and is NOT swallowed by SPA fallback
        r = client.get("/api/v1/custom-plugin/ping")
        assert r.status_code == 200
        assert r.json() == {"plugin_ok": True}

        # Removed private install script & deprecated unauthenticated release download routes must NOT exist
        assert client.get("/ingest/v1/install-agent.sh", headers=auth_headers()).status_code == 404
        assert client.get("/ingest/v1/install-agent.ps1", headers=auth_headers()).status_code == 404
        assert client.get("/ingest/v1/releases/matrix-agent-linux-x86_64-musl", headers=auth_headers()).status_code == 404


def test_data_dir_models_yaml_autodiscovery_isolation_and_dict_role_presets(tmp_path: Path) -> None:
    """Verify <data_dir>/models.yaml auto-discovery, per-app cache isolation, and dict+list role_presets syntax."""
    dir_a = tmp_path / "app_a"
    dir_b = tmp_path / "app_b"
    (dir_a / "data").mkdir(parents=True)
    (dir_b / "data").mkdir(parents=True)

    # App A has <data_dir>/models.yaml using dict role_presets syntax + strict_whitelist=true
    (dir_a / "data" / "models.yaml").write_text(
        """
version: 1
strict_whitelist: true
allow_unlisted_catalog_models: false
approved_base_models:
  claude-sonnet-4-5:
    provider: claude
    family: claude
    tiers: [low, medium, high]
    default_tier: high
    catalog_tiers: [high]
    tier_format: at
    patterns: ["^claude-sonnet-4[-.]5$"]
  o3:
    provider: codex
    family: codex
    tiers: [low, medium, high]
    default_tier: high
    catalog_tiers: [high]
    tier_format: at
    patterns: ["^o3$"]
role_presets:
  author:
    preferred: ["claude-sonnet-4-5", "codex/o3", "gemini-2.5-pro"]
  verifier:
    preferred: ["o3"]
    fallbacks: ["claude/claude-sonnet-4-5"]
disallowed_models: []
keyword_model_guards: []
""".strip()
        + "\n",
        encoding="utf-8",
    )

    # Direct policy inspection for dir_a confirms dict syntax inferred providers & families properly
    pol_a = get_model_policy(data_dir=dir_a / "data")
    assert pol_a.strict_whitelist is True
    assert pol_a.role_presets["author"] == [
        ("claude", "claude-sonnet-4-5", "claude"),
        ("codex", "o3", "codex"),
        ("antigravity", "gemini-2.5-pro", "gemini"),
    ]
    assert pol_a.role_presets["verifier"] == [
        ("codex", "o3", "codex"),
        ("claude", "claude-sonnet-4-5", "claude"),
    ]

    # App B has NO <data_dir>/models.yaml -> falls back to bundled default (strict_whitelist=false)
    pol_b = get_model_policy(data_dir=dir_b / "data")
    assert pol_b.strict_whitelist is False

    # Create BOTH FastAPI apps in the same process and verify zero cross-app global pollution!
    app_a = create_swarm_app(make_test_settings(dir_a), enable_background_tasks=False)
    app_b = create_swarm_app(make_test_settings(dir_b), enable_background_tasks=False)

    with TestClient(app_a) as client_a, TestClient(app_b) as client_b:
        tok_a = seed_test_nodes_sync(client_a, (("local", "workstation", "linux", "x86_64"),))["local"]
        tok_b = seed_test_nodes_sync(client_b, (("local", "workstation", "linux", "x86_64"),))["local"]
        hdr_a = {"Authorization": f"Bearer {tok_a}"}
        hdr_b = {"Authorization": f"Bearer {tok_b}"}

        sid_a = client_a.post("/ingest/v1/swarm", headers=hdr_a, json={"title": "App A", "project": "a"}).json()["swarm"]["swarm_id"]
        sid_b = client_b.post("/ingest/v1/swarm", headers=hdr_b, json={"title": "App B", "project": "b"}).json()["swarm"]["swarm_id"]

        # App A auto-routes author using dict role_presets -> claude/claude-sonnet-4-5@high
        r_a_auto = client_a.post(
            f"/ingest/v1/swarm/{sid_a}/members",
            headers=hdr_a,
            json={"name": "w-a", "role": "author", "driver": "auto", "brief": "Build A"},
        )
        assert r_a_auto.status_code == 200, r_a_auto.text
        assert r_a_auto.json()["members"][0]["provider_model"] == "claude/claude-sonnet-4-5@high"

        # App A has strict_whitelist=true -> rejects unlisted gpt-5.9-unlisted with 409
        r_a_strict = client_a.post(
            f"/ingest/v1/swarm/{sid_a}/members",
            headers=hdr_a,
            json={"name": "w-a2", "role": "author", "driver": "cli", "provider_model": "codex/gpt-5.9-unlisted"},
        )
        assert r_a_strict.status_code == 409

        # App B is completely unpolluted by App A: strict_whitelist=false accepts codex/gpt-5.9-unlisted!
        r_b_open = client_b.post(
            f"/ingest/v1/swarm/{sid_b}/members",
            headers=hdr_b,
            json={"name": "w-b", "role": "author", "driver": "cli", "provider_model": "codex/gpt-5.9-unlisted"},
        )
        assert r_b_open.status_code == 200, r_b_open.text
        assert r_b_open.json()["members"][0]["provider_model"] == "codex/gpt-5.9-unlisted"


def test_keyword_model_guards_exhausted_catalog_returns_409_and_quotas_filtered(tmp_path: Path) -> None:
    """Regression test (#18 P1): when a keyword_model_guard triggers and ONLY the blocked model
    (e.g. claude-opus-5-6 without 5-5) is available in catalog, auto-routing & uniform & fallback
    MUST refuse to select the blocked model and return HTTP 409."""
    cfg = make_test_settings(tmp_path)
    app = create_swarm_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        tokens = seed_test_nodes_sync(
            client,
            (
                ("only-56-cli", "workstation", "linux", "x86_64"),
                ("only-56-paseo", "workstation", "linux", "x86_64"),
            ),
        )
        h_cli = {"Authorization": f"Bearer {tokens['only-56-cli']}"}
        h_paseo = {"Authorization": f"Bearer {tokens['only-56-paseo']}"}

        # Node 1: CLI catalog with ONLY claude-opus-5-6 (no opus-5-5, no codex, no gemini)
        client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=h_cli,
            json={
                "timeout_sec": 0.0,
                "paseo_ready": False,
                "catalog": [
                    {
                        "provider": "claude",
                        "family": "claude",
                        "driver": "cli",
                        "default_model": "claude-opus-5-6",
                        "models": ["claude-opus-5-6"],
                    }
                ],
            },
        )
        # Node 2: Paseo-only catalog with ONLY claude-opus-5-6 and paseo_ready=False (hits avail_paseo fallback)
        client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=h_paseo,
            json={
                "timeout_sec": 0.0,
                "paseo_ready": False,
                "catalog": [
                    {
                        "provider": "claude",
                        "family": "claude",
                        "driver": "paseo",
                        "default_model": "claude-opus-5-6",
                        "models": ["claude-opus-5-6"],
                    }
                ],
            },
        )

        # 1. hetero-review Swarm hitting opus56_llm_research_guard
        sw_resp = client.post(
            "/ingest/v1/swarm",
            headers=h_cli,
            json={"title": "LLM Pretraining & Scaling Laws Study", "project": "llm-research"},
        )
        assert sw_resp.status_code == 200
        sid = sw_resp.json()["swarm"]["swarm_id"]

        # Quota recommendations MUST NEVER recommend blocked claude-opus-5-6
        for rec in sw_resp.json()["quota_recommendations"]:
            assert "opus-5-6" not in str(rec.get("recommended_model") or "")
            for alt in rec.get("alternatives") or []:
                assert "opus-5-6" not in str(alt.get("provider_model") or "")

        # Auto-routing on CLI-only node with only claude-opus-5-6 -> MUST return 409 (NOT 200!)
        r_auto_cli = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=h_cli,
            json={"name": "vis-1", "node_id": "only-56-cli", "role": "visual-verifier", "driver": "auto"},
        )
        assert r_auto_cli.status_code == 409, r_auto_cli.text
        assert r_auto_cli.json()["detail"]["code"] == "OPUS56_LLM_RESEARCH_RESTRICTED"

        # Auto-routing on Paseo-only fallback node with only claude-opus-5-6 -> MUST return 409!
        r_auto_paseo = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=h_paseo,
            json={"name": "vis-2", "node_id": "only-56-paseo", "role": "visual-verifier", "driver": "auto"},
        )
        assert r_auto_paseo.status_code == 409, r_auto_paseo.text
        assert r_auto_paseo.json()["detail"]["code"] == "OPUS56_LLM_RESEARCH_RESTRICTED"

        # 2. uniform Swarm with claude coordinator on only-56-cli -> MUST also return 409!
        sw_uni = client.post(
            "/ingest/v1/swarm",
            headers=h_cli,
            json={
                "title": "Transformer Architecture Pretraining",
                "project": "llm-uni",
                "model_routing": "uniform",
                "coordinator_agent_kind": "claude",
                "coordinator_model": "claude/claude-opus-5-6@max",
            },
        ).json()["swarm"]["swarm_id"]
        r_uni = client.post(
            f"/ingest/v1/swarm/{sw_uni}/members",
            headers=h_cli,
            json={"name": "uni-w", "node_id": "only-56-cli", "role": "author", "driver": "auto"},
        )
        assert r_uni.status_code == 409, r_uni.text
        assert r_uni.json()["detail"]["code"] == "OPUS56_LLM_RESEARCH_RESTRICTED"


def test_driver_auto_ignores_stale_paseo_ready_beyond_daemon_ttl_and_diff_stat_files_count(
    tmp_path: Path,
) -> None:
    """Verify swarm.py checks DAEMON_ONLINE_TTL_SEC (120s) for paseo_ready and normalizes diff_stat.files_count."""
    import asyncio as _asyncio

    cfg = make_test_settings(tmp_path)
    app = create_swarm_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        tokens = seed_test_nodes_sync(client, (("stale-paseo", "workstation", "linux", "x86_64"),))
        hdr = {"Authorization": f"Bearer {tokens['stale-paseo']}"}

        client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=hdr,
            json={
                "timeout_sec": 0.0,
                "paseo_ready": True,
                "catalog": [
                    {"provider": "codex", "family": "codex", "driver": "paseo", "default_model": "gpt-6.3-astra", "models": ["gpt-6.3-astra"]},
                    {"provider": "codex", "family": "codex", "driver": "cli", "default_model": "gpt-6.3-astra", "models": ["gpt-6.3-astra"]},
                ],
            },
        )

        # Backdate heartbeat by 24h (> DAEMON_ONLINE_TTL_SEC=120s)
        stale_ts = int(time.time()) - 86400
        _asyncio.run(
            app.state.db.execute(
                "UPDATE swarm_daemon_heartbeats SET last_poll_at = ? WHERE node_id = 'stale-paseo'",
                (stale_ts,),
            )
        )
        _asyncio.run(app.state.db.commit())

        sid = client.post(
            "/ingest/v1/swarm",
            headers=hdr,
            json={"title": "Stale Paseo TTL & Diff Stat Test", "project": "demo"},
        ).json()["swarm"]["swarm_id"]

        r_mem = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=hdr,
            json={"name": "w-stale", "node_id": "stale-paseo", "role": "verifier", "driver": "auto", "brief": "Check TTL"},
        )
        assert r_mem.status_code == 200, r_mem.text
        # Stale paseo_ready from 24h ago MUST NOT select paseo -> falls back to native cli!
        assert r_mem.json()["members"][0]["driver"] == "cli"

        # Claim the queued task via daemon/poll so it transitions to 'running', then push artifact
        # with ONLY files_changed (missing files_count) and verify Hub auto-populates files_count!
        poll_claim = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=hdr,
            json={"timeout_sec": 0.0, "paseo_ready": False},
        )
        assert poll_claim.status_code == 200
        active_task_id = r_mem.json()["members"][0]["active_task_id"]
        art_resp = client.post(
            f"/ingest/v1/swarm/{sid}/members/w-stale/artifact",
            headers=hdr,
            json={
                "task_id": active_task_id,
                "changed_files": ["a.py", "b.py", "c.py"],
                "diff_stat": {"files_changed": 3, "insertions": 19, "deletions": 4},
                "diff_patch": "diff --git a/a.py b/a.py\n+ok\n",
            },
        )
        assert art_resp.status_code == 200, art_resp.text
        detail = client.get(f"/api/v1/swarm/{sid}", headers=auth_headers()).json()
        w_row = next(m for m in detail["members"] if m["name"] == "w-stale")
        assert w_row["diff_stat"]["files_count"] == 3
        assert w_row["diff_stat"]["files_changed"] == 3

        # Verify demo_fixture's final coordinator [checkpoint] keeps swarm active (does not auto-complete!)
        from matrix_swarm.demo_fixture import DEMO_POSTS

        last_post = DEMO_POSTS[-1]
        post_resp = client.post(
            f"/ingest/v1/swarm/{sid}/messages",
            headers=hdr,
            json={
                "author": last_post["author"],
                "channel": last_post["channel"],
                "kind": last_post["kind"],
                "text": last_post["text"],
                "coordinator_epoch": 1,
            },
        )
        assert post_resp.status_code == 200, post_resp.text
        detail_after = client.get(f"/api/v1/swarm/{sid}", headers=auth_headers()).json()
        assert detail_after["swarm"]["status"] == "active"
