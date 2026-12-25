"""统一 AI 订阅额度汇聚、按账号去重、迟滞告警、Swarm 防踩空选路与外部会话接入工作群测试。"""

from __future__ import annotations

import json
from pathlib import Path
import time

from starlette.testclient import TestClient

from conftest import auth_headers, create_seeded_test_app as create_app, make_test_settings


def _node_bearer(tokens_file: Path, node_id: str = "dev-laptop") -> dict[str, str]:
    tokens = json.loads(tokens_file.read_text(encoding="utf-8"))
    return {"Authorization": f"Bearer {tokens[node_id]}"}


def test_ai_quota_dedup_masking_and_hysteresis_alerts(tmp_path: Path) -> None:
    """验证多源订阅去重融合、服务端防御性邮箱脱敏、以及通过 alert_sink 回调低余量/重置事件。"""
    sink_events: list[tuple[str, dict[str, object]]] = []

    async def capture_alert_sink(event_type: str, payload: dict[str, object]) -> list[dict[str, object]]:
        sink_events.append((event_type, payload))
        return []

    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False, alert_sink=capture_alert_sink)

    with TestClient(app) as client:
        jiao_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        web_hdr = auth_headers()
        now = int(time.time())

        # 1. 上报 ai_hub 跨机快照（codex 共享账号绑在 win + dev-laptop，dev-laptop gemini 仅剩 0.7%）+ 本地 paseo 补充 credits 与明文邮箱
        sync_resp = client.post(
            "/ingest/v1/quotas/sync",
            headers=jiao_hdr,
            json={
                "source": "daemon_periodic",
                "items": [
                    {
                        "account_id": "codex-29654290a6a1",
                        "provider": "codex",
                        "node_id": "win",
                        "label": "de•••@example.com",
                        "plan": "pro",
                        "state": "ready",
                        "windows": [{"id": "codex-wk", "label": "Weekly", "short_label": "wk", "window_mins": 10080, "remaining_pct": 45.0, "reset_at": now + 86400}],
                        "daily": [{"day": "2026-12-21", "tokens": 334775480}],
                        "lifetime_tokens": 57238809016,
                        "source": "ai_hub",
                    },
                    {
                        "account_id": "codex-29654290a6a1",
                        "provider": "codex",
                        "node_id": "dev-laptop",
                        "label": "de•••@example.com",
                        "plan": "pro",
                        "state": "ready",
                        "windows": [{"id": "codex-wk", "label": "Weekly", "short_label": "wk", "window_mins": 10080, "remaining_pct": 45.0, "reset_at": now + 86400}],
                        "daily": [{"day": "2026-12-21", "tokens": 334775480}],
                        "lifetime_tokens": 57238809016,
                        "source": "ai_hub",
                    },
                    {
                        # 模拟本地 Paseo 上报未脱敏邮箱 + Credits 余额，验证自动合并到 codex-29654290a6a1 且绝不泄漏明文邮箱
                        "account_id": "codex-localhash",
                        "provider": "codex",
                        "node_id": "dev-laptop",
                        "label": "demo_user@example.com",
                        "plan": "pro",
                        "state": "ready",
                        "windows": [{"id": "weekly", "label": "Weekly", "short_label": "wk", "window_mins": 10080, "remaining_pct": 45.0, "reset_at": now + 86400}],
                        "balances": [{"id": "credits", "label": "Credits", "remaining": 1226.1, "unit": "credits"}],
                        "paseo_ready": True,
                        "source": "paseo",
                    },
                    {
                        "account_id": "antigravity-8c1e833448e6",
                        "provider": "antigravity",
                        "node_id": "dev-laptop",
                        "label": "secret_user@example.com",
                        "plan": "Gemini",
                        "state": "ready",
                        "windows": [
                            {"id": "gemini-weekly", "label": "Weekly Limit", "short_label": "wk", "window_mins": 10080, "remaining_pct": 0.7, "reset_at": now + 35000},
                            {"id": "gemini-5h", "label": "5h Limit", "short_label": "5h", "window_mins": 300, "remaining_pct": 99.6, "reset_at": now + 7200},
                        ],
                        "source": "agy",
                    },
                ],
            },
        )
        assert sync_resp.status_code == 200, sync_resp.text

        ov_resp = client.get("/api/v1/quotas/overview", headers=web_hdr)
        assert ov_resp.status_code == 200
        ov = ov_resp.json()
        raw_dump = json.dumps(ov, ensure_ascii=False)
        assert "demo_user@example.com" not in raw_dump
        assert "secret_user@example.com" not in raw_dump
        assert "se•••@example.com" in raw_dump

        # codex 多机同账号+本地 Paseo 应合并为 1 张卡，同时保留 daily 与 balances
        codex_cards = [a for a in ov["accounts"] if a["provider"] == "codex"]
        assert len(codex_cards) == 1
        assert len(codex_cards[0]["bound_nodes"]) == 2
        assert codex_cards[0]["balances"][0]["remaining"] == 1226.1
        assert codex_cards[0]["daily"][0]["tokens"] == 334775480

        # dev-laptop antigravity 0.7% 在配额台仍为 CRIT 保护红线，并通过 alert_sink 发出脱敏 ai_quota 事件
        assert ov["summary"]["alert_level"] == "crit"
        assert ov["summary"]["min_core_remaining_pct"] == 0.7
        agy_sink_events = [
            ev[1] for ev in sink_events if ev[0] == "ai_quota" and ev[1].get("provider") == "antigravity"
        ]
        assert len(agy_sink_events) == 1
        assert agy_sink_events[0]["remaining_pct"] == 0.7
        assert agy_sink_events[0]["account_label"] == "se•••@example.com"

        # 总览页集群严重告警计数不应被 AI 配额耗尽抬高
        overview_resp = client.get("/api/v1/overview", headers=web_hdr)
        assert overview_resp.status_code == 200
        cluster_summary = overview_resp.json()["cluster"]
        assert cluster_summary["active_crit_alerts"] == 0

        # 1.5 模拟额度回升至 10%（处于 3%..15% 区间），配额台转为 warn 且 alert_sink 收到更新
        eased_resp = client.post(
            "/ingest/v1/quotas/sync",
            headers=jiao_hdr,
            json={
                "items": [
                    {
                        "account_id": "antigravity-8c1e833448e6",
                        "provider": "antigravity",
                        "node_id": "dev-laptop",
                        "label": "se•••@example.com",
                        "plan": "Gemini",
                        "state": "ready",
                        "windows": [
                            {"id": "gemini-weekly", "label": "Weekly Limit", "short_label": "wk", "window_mins": 10080, "remaining_pct": 10.0, "reset_at": now + 35000}
                        ],
                        "source": "agy",
                    }
                ]
            },
        )
        assert eased_resp.status_code == 200
        assert eased_resp.json()["overview"]["summary"]["alert_level"] == "warn"
        assert sink_events[-1][0] == "ai_quota" and sink_events[-1][1]["remaining_pct"] == 10.0

        # 2. 模拟周额度重置恢复至 100%，配额台恢复 ok 且 alert_sink 收到恢复事件
        reset_resp = client.post(
            "/ingest/v1/quotas/sync",
            headers=jiao_hdr,
            json={
                "items": [
                    {
                        "account_id": "antigravity-8c1e833448e6",
                        "provider": "antigravity",
                        "node_id": "dev-laptop",
                        "label": "se•••@example.com",
                        "plan": "Gemini",
                        "state": "ready",
                        "windows": [
                            {"id": "gemini-weekly", "label": "Weekly Limit", "short_label": "wk", "window_mins": 10080, "remaining_pct": 100.0, "reset_at": now + 604800}
                        ],
                        "source": "agy",
                    }
                ]
            },
        )
        assert reset_resp.status_code == 200
        assert reset_resp.json()["overview"]["summary"]["alert_level"] == "ok"
        assert sink_events[-1][0] == "ai_quota" and sink_events[-1][1]["remaining_pct"] == 100.0


def test_swarm_quota_aware_routing_guard_and_catalog_antidowngrade(tmp_path: Path) -> None:
    """验证 <3% 低额度节点自动跨机/本机异构避坑、显式误调 409 事前拦截、以及旧 MCP 模型目录防降级。"""
    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        jiao_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        feng_hdr = _node_bearer(cfg.bootstrap_tokens_path, "gpu-box-01")
        now = int(time.time())

        # 1. dev-laptop 与 gpu-box-01 均通过 daemon/poll 注册在线心跳与前沿模型目录
        jiao_poll = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=jiao_hdr,
            json={
                "timeout_sec": 0.0,
                "paseo_ready": True,
                "local_repos": ["/home/dev/project/shared-app", "/home/dev/project/jiao-only"],
                "catalog": [
                    {"provider": "antigravity", "family": "gemini", "driver": "cli", "default_model": "gemini-4-neon-xhigh", "models": ["gemini-4-neon-xhigh", "gemini-4-carbon-high", "gemini-helium-xhigh"]},
                    {"provider": "codex", "family": "codex", "driver": "paseo", "default_model": "gpt-6.3-astra", "models": ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra"]},
                    {"provider": "claude", "family": "claude", "driver": "paseo", "default_model": "claude-opus-5-5", "models": ["claude-opus-5-5", "claude-sonnet-5-5"]},
                    {"provider": "claude", "family": "claude", "driver": "cli", "default_model": "claude-opus-5-6", "models": ["claude-opus-5-6", "claude-opus-5-5"]},
                ],
            },
        )
        assert jiao_poll.status_code == 200

        # gpu-box-01 模拟仅上报 antigravity + 过期 Paseo 缓存 (gpt-6-astra, claude-sonnet-5[1m])：过期非白名单项绝不能混入推荐！
        feng_poll = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=feng_hdr,
            json={
                "timeout_sec": 0.0,
                "paseo_ready": True,
                "local_repos": ["/home/dev/project/shared-app"],
                "catalog": [
                    {"provider": "antigravity", "family": "gemini", "driver": "cli", "default_model": "gemini-4-neon-xhigh", "models": ["gemini-4-neon-xhigh", "gemini-4-carbon-high", "gemini-helium-xhigh"]},
                    {"provider": "codex", "family": "codex", "driver": "paseo", "default_model": "gpt-6-astra", "models": ["gpt-6-astra", "gpt-5.6-luna"]},
                    {"provider": "claude", "family": "claude", "driver": "paseo", "default_model": "claude-sonnet-5[1m]", "models": ["claude-sonnet-5[1m]"]},
                ],
            },
        )
        assert feng_poll.status_code == 200

        # 验证旧版 MCP 同步 legacy 模型（gpt-5.4）不会覆盖已有的前沿白名单模型（gpt-6.3-astra@max）
        legacy_sync = client.post(
            "/ingest/v1/swarm/models",
            headers=jiao_hdr,
            json={
                "replace_all": False,
                "items": [{"provider": "codex", "family": "codex", "driver": "paseo", "default_model": "gpt-5.4", "models": ["gpt-5.4", "o3"]}],
            },
        )
        assert legacy_sync.status_code == 200
        jiao_codex = [m for m in legacy_sync.json()["models"] if m["provider"] == "codex" and m["driver"] == "paseo"][0]
        assert "gpt-6.3-astra@max" in jiao_codex["models"]
        assert not any("sol" in m or "terra" in m or "6-astra" in m for m in jiao_codex["models"])

        # 2. 注入额度：dev-laptop antigravity 仅剩 0.7% (<3%)，gpu-box-01 antigravity 剩 75%，dev-laptop codex 剩 45%
        client.post(
            "/ingest/v1/quotas/sync",
            headers=jiao_hdr,
            json={
                "items": [
                    {
                        "account_id": "antigravity-jiao",
                        "provider": "antigravity",
                        "node_id": "dev-laptop",
                        "label": "se•••@example.com",
                        "windows": [{"id": "wk", "label": "Weekly", "window_mins": 10080, "remaining_pct": 0.7, "reset_at": now + 30000}],
                    },
                    {
                        "account_id": "antigravity-feng",
                        "provider": "antigravity",
                        "node_id": "gpu-box-01",
                        "label": "q1•••@example.com",
                        "windows": [{"id": "wk", "label": "Weekly", "window_mins": 10080, "remaining_pct": 75.0, "reset_at": now + 300000}],
                    },
                    {
                        "account_id": "codex-jiao",
                        "provider": "codex",
                        "node_id": "dev-laptop",
                        "label": "de•••@example.com",
                        "windows": [{"id": "wk", "label": "Weekly", "window_mins": 10080, "remaining_pct": 45.0, "reset_at": now + 200000}],
                    },
                    {
                        "account_id": "claude-jiao",
                        "provider": "claude",
                        "node_id": "dev-laptop",
                        "label": "cl•••@example.com",
                        "windows": [{"id": "wk", "label": "Weekly", "window_mins": 10080, "remaining_pct": 90.0, "reset_at": now + 200000}],
                    },
                ]
            },
        )

        # 3a. 在两机共有的 shared-app 上创建 Swarm：启动即返回四角色分配建议，且 node_id='auto' 自动将 author 派往富余节点 gpu-box-01！
        sw1 = client.post(
            "/ingest/v1/swarm",
            headers=jiao_hdr,
            json={"title": "Shared App Task", "project": "shared-app", "repo_root": "/home/dev/project/shared-app"},
        ).json()
        sid1 = sw1["swarm"]["swarm_id"]
        recs1 = sw1["quota_recommendations"]
        author_rec = next(r for r in recs1 if r["role"] == "author")
        verifier_rec = next(r for r in recs1 if r["role"] == "verifier")
        visual_rec = next(r for r in recs1 if r["role"] == "visual-verifier")
        assert author_rec["recommended_node"] == "gpu-box-01"
        assert author_rec["recommended_model"] == "antigravity/gemini-4-neon-xhigh"
        assert author_rec["reasoning_effort"] == "xhigh"
        # verifier 必须选中具备真实 gpt-6.3-astra 的 dev-laptop，绝不因 gpu-box-01 额度高就选中旧 gpt-6-astra！
        assert verifier_rec["recommended_node"] == "dev-laptop"
        assert verifier_rec["recommended_model"] == "codex/gpt-6.3-astra@max"
        assert verifier_rec["reasoning_effort"] == "max"
        # visual-verifier 默认首选 Opus 5.6 (cli)，而大模型研究主题 Swarm 自动在推荐阶段回退 Opus 5.5 (paseo)
        assert visual_rec["recommended_node"] == "dev-laptop"
        assert visual_rec["recommended_model"] == "claude/claude-opus-5-6@max"
        assert visual_rec["recommended_driver"] == "cli"
        sw_llm = client.post(
            "/ingest/v1/swarm",
            headers=jiao_hdr,
            json={"title": "大模型预训练 Tokenizer 实验", "project": "llm-lab", "repo_root": "/home/dev/project/shared-app"},
        ).json()
        vis_llm_rec = next(r for r in sw_llm["quota_recommendations"] if r["role"] == "visual-verifier")
        assert vis_llm_rec["recommended_model"] == "claude/claude-opus-5-5@max"
        assert vis_llm_rec["recommended_driver"] == "paseo"
        rec_dump = json.dumps(recs1, ensure_ascii=False)
        for banned in ("gpt-6-astra", "terra", "sol", "sonnet"):
            assert banned not in rec_dump.lower()
        assert any(a["node_id"] == "dev-laptop" for a in author_rec["avoided_nodes"])

        add_auto = client.post(
            f"/ingest/v1/swarm/{sid1}/members",
            headers=jiao_hdr,
            json={"name": "worker-a", "node_id": "auto", "preferred_node": "dev-laptop", "role": "author", "driver": "paseo", "workspace_mode": "worktree", "owned_paths": ["src/api"]},
        )
        assert add_auto.status_code == 200, add_auto.text
        created_a = add_auto.json()["members"][0]
        assert created_a["node_id"] == "gpu-box-01"
        assert created_a["provider_model"] == "antigravity/gemini-4-neon-xhigh"

        # 3b. 显式误传耗尽的 dev-laptop + antigravity 且未加 force 时，必须 409 事前拦截并给出替代建议！
        add_bad = client.post(
            f"/ingest/v1/swarm/{sid1}/members",
            headers=jiao_hdr,
            json={"name": "worker-bad", "node_id": "dev-laptop", "role": "author", "driver": "cli", "provider_model": "antigravity/gemini-4-neon-xhigh"},
        )
        assert add_bad.status_code == 409
        assert add_bad.json()["detail"]["code"] == "QUOTA_EXHAUSTED_ON_NODE"

        # 3c. 在仅 dev-laptop 本地存在的 jiao-only 仓库上添加 worktree author：不跨去无仓库的 gpu-box-01，而是在 dev-laptop 自动回退高额度 codex/gpt-6.3-astra@max (paseo)！
        sw2 = client.post(
            "/ingest/v1/swarm",
            headers=jiao_hdr,
            json={"title": "Local Repo Task", "project": "jiao-only", "repo_root": "/home/dev/project/jiao-only"},
        ).json()
        sid2 = sw2["swarm"]["swarm_id"]
        add_local_fb = client.post(
            f"/ingest/v1/swarm/{sid2}/members",
            headers=jiao_hdr,
            json={"name": "local-impl", "node_id": "auto", "preferred_node": "dev-laptop", "role": "author", "driver": "paseo", "workspace_mode": "worktree", "owned_paths": ["app"]},
        )
        assert add_local_fb.status_code == 200, add_local_fb.text
        m_local = add_local_fb.json()["members"][0]
        assert m_local["node_id"] == "dev-laptop"
        assert m_local["provider_model"] == "codex/gpt-6.3-astra@max"
        assert m_local["driver"] == "paseo"

        # 4. Web 一键刷新额度通过 daemon/poll 立即下发 refresh_quotas=True 信号
        ref_resp = client.post("/api/v1/quotas/refresh", headers=auth_headers())
        assert ref_resp.status_code == 200
        assert "dev-laptop" in ref_resp.json()["dispatched_nodes"]
        poll_after = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=jiao_hdr,
            json={"timeout_sec": 0.0},
        ).json()
        assert poll_after["refresh_quotas"] is True


def test_external_session_workgroup_fuzzy_join_and_digest(tmp_path: Path) -> None:
    """验证外部新会话按项目关键词模糊定位活跃“工作群”、自动分配防冲突身份并一次返回里程碑摘要。"""
    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        jiao_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        mac_hdr = _node_bearer(cfg.bootstrap_tokens_path, "mac")

        created = client.post(
            "/ingest/v1/swarm",
            headers=jiao_hdr,
            json={
                "title": "毽球裁判台实测复盘工作群",
                "project": "StartLine",
                "repo_root": "/home/dev/project/StartLine",
            },
        ).json()
        sid = created["swarm"]["swarm_id"]

        client.post(
            f"/ingest/v1/swarm/{sid}/messages",
            headers=jiao_hdr,
            json={"author": "coordinator", "channel": "main", "text": "[checkpoint] 冻结十项实测验收基线。"},
        )

        # 模拟在 mac 上新开的 Codex 会话仅凭 query="裁判台" 一键接入工作群，不覆盖 coordinator
        join_resp = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={
                "query": "裁判台",
                "role": "verifier",
                "agent_kind": "codex",
                "intro": "[checkpoint] 来自外部会话补充：换边后屏幕左右映射已核对无误。",
            },
        )
        assert join_resp.status_code == 200, join_resp.text
        jdata = join_resp.json()
        assert jdata["swarm_id"] == sid
        assert jdata["joined_as"] == "codex-mac"
        assert len(jdata["join_digest"]["milestone_posts"]) >= 2
        member_names = {m["name"] for m in jdata["members"]}
        assert "coordinator" in member_names
        assert "codex-mac" in member_names

        # 同机第二个外部窗口再次未命名接入：自动分配 codex-mac-2，且恶意传 name="coordinator" 不会抢占主控！
        join2 = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"query": "裁判台", "name": "coordinator", "role": "verifier", "agent_kind": "codex"},
        )
        assert join2.status_code == 200
        assert join2.json()["joined_as"] == "codex-mac-2"

        # 显式查询不存在项目名时（即便传入了当前仓库 repo_root）也必须返回 404，绝不误串入当前目录工作群！
        miss = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"query": "UnrelatedProjectXYZ", "repo_root": "/home/dev/project/StartLine", "agent_kind": "codex"},
        )
        assert miss.status_code == 404
        assert miss.json()["detail"]["code"] == "WORKGROUP_NOT_RESOLVED"


def test_workgroup_coordinator_presence_takeover_and_epoch_fencing(tmp_path: Path) -> None:
    """验证新会话进入旧工作群时的总控在岗防抢占、并发离线单赢家接管、对等晋升过户与全入口 coordinator_epoch 防脑裂护栏。"""
    import asyncio as _asyncio
    from httpx import ASGITransport, AsyncClient

    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        jiao_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        mac_hdr = _node_bearer(cfg.bootstrap_tokens_path, "mac")
        feng_hdr = _node_bearer(cfg.bootstrap_tokens_path, "gpu-box-01")
        web_hdr = auth_headers()

        created = client.post(
            "/ingest/v1/swarm",
            headers=jiao_hdr,
            json={
                "title": "常驻架构专家群",
                "project": "matrix-monitor",
                "repo_root": "/workspace/demo-repo",
                "coordinator_agent_kind": "antigravity",
                "coordinator_model": "antigravity/gemini-4-neon-xhigh",
            },
        ).json()
        sid = created["swarm"]["swarm_id"]
        assert created["swarm"]["coordinator_epoch"] == 1
        assert created["coordinator_presence"]["is_online"] is True
        assert created["coordinator_presence"]["epoch"] == 1

        # 禁止通过普通 members add/rejoin 绕过代际保护直接篡改 @coordinator
        rejoin_coord = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=mac_hdr,
            json={"name": "coordinator", "driver": "attach", "rejoin": True},
        )
        assert rejoin_coord.status_code == 409
        assert rejoin_coord.json()["detail"]["code"] == "COORDINATOR_RESERVED"

        # 1. 原总控仍在岗 (<10m 心跳)：新会话默认对等接入 (@codex-mac)，且未带 force 的显式 takeover 被 409 拦截防误抢占
        peer_join = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"swarm_id": sid, "agent_kind": "codex", "role": "verifier"},
        )
        assert peer_join.status_code == 200
        pj = peer_join.json()
        assert pj["joined_as"] == "codex-mac"
        assert pj["coordinator_takeover"] is False
        assert pj["swarm_coordinator_epoch"] == 1

        blocked_takeover = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"swarm_id": sid, "agent_kind": "codex", "takeover": True, "force": False},
        )
        assert blocked_takeover.status_code == 409
        assert blocked_takeover.json()["detail"]["code"] == "COORDINATOR_STILL_ACTIVE"

        # 2. 模拟原总控窗口已关闭离线超过 10 分钟（heartbeat_at 退回 1200s 前）
        stale_ts = int(time.time()) - 1200
        _asyncio.run(
            app.state.db.execute(
                "UPDATE swarm_members SET heartbeat_at = ? WHERE swarm_id = ? AND name = 'coordinator'",
                (stale_ts, sid),
            )
        )
        _asyncio.run(app.state.db.commit())

        # 若新会话显式指定 takeover_mode="never" 或兼容旧版 SDK 的 name="peer"，即使原总控离线也只作为对等成员进群
        never_join = client.post(
            "/ingest/v1/swarm/join",
            headers=feng_hdr,
            json={"swarm_id": sid, "agent_kind": "claude", "name": "peer"},
        )
        assert never_join.status_code == 200
        assert never_join.json()["joined_as"] == "claude-gpu-box-01"
        assert never_join.json()["coordinator_takeover"] is False
        assert never_join.json()["coordinator_presence"]["is_online"] is False

        # 2b. 并发两个默认 takeover_mode="auto" 会话同时进离线旧群：必须仅 1 个获授 coordinator (epoch=2)，另 1 个自动降级为对等席位！
        async def _concurrent_auto_joins() -> tuple[dict, dict]:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                r1, r2 = await _asyncio.gather(
                    ac.post(
                        "/ingest/v1/swarm/join",
                        headers=mac_hdr,
                        json={
                            "swarm_id": sid,
                            "agent_kind": "codex",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "intro": "[checkpoint] 新会话 A 尝试进群并同步结论。",
                        },
                    ),
                    ac.post(
                        "/ingest/v1/swarm/join",
                        headers=feng_hdr,
                        json={
                            "swarm_id": sid,
                            "agent_kind": "antigravity",
                            "provider_model": "antigravity/gemini-4-neon-xhigh",
                            "intro": "[checkpoint] 新会话 B 并发进群。",
                        },
                    ),
                )
                assert r1.status_code == 200, r1.text
                assert r2.status_code == 200, r2.text
                return r1.json(), r2.json()

        j_a, j_b = client.portal.call(_concurrent_auto_joins)
        winners = [x for x in (j_a, j_b) if x["coordinator_takeover"] is True]
        peers = [x for x in (j_a, j_b) if x["coordinator_takeover"] is False]
        assert len(winners) == 1
        assert len(peers) == 1
        assert winners[0]["joined_as"] == "coordinator"
        assert winners[0]["coordinator_epoch"] == 2
        assert peers[0]["joined_as"] != "coordinator"

        # 3. 防脑裂护栏：旧总控会话（持过期 epoch=1 或未携带 epoch 的旧版客户端）尝试发帖、Web 发帖、归档或 wait 时均被安全拦截/退位！
        for bad_ep in (1, None):
            stale_post = client.post(
                f"/ingest/v1/swarm/{sid}/messages",
                headers=jiao_hdr,
                json={
                    "author": "coordinator",
                    "channel": "main",
                    "text": "[done] 旧窗口误关群尝试",
                    "coordinator_epoch": bad_ep,
                },
            )
            assert stale_post.status_code == 409
            assert stale_post.json()["detail"]["code"] == "COORDINATOR_EPOCH_STALE"

            stale_wait = client.post(
                f"/ingest/v1/swarm/{sid}/wait",
                headers=jiao_hdr,
                json={"member_name": "coordinator", "since": 0, "timeout_sec": 0.05, "coordinator_epoch": bad_ep},
            )
            assert stale_wait.status_code == 200
            assert stale_wait.json()["coordinator_superseded"] is True
            assert stale_wait.json()["current_epoch"] == 2

        stale_web_post = client.post(
            f"/api/v1/swarm/{sid}/messages",
            headers=web_hdr,
            json={"author": "coordinator", "channel": "main", "text": "[done] Web 过期代际尝试", "coordinator_epoch": 1},
        )
        assert stale_web_post.status_code == 409
        assert stale_web_post.json()["detail"]["code"] == "COORDINATOR_EPOCH_STALE"

        stale_compact = client.post(
            f"/ingest/v1/swarm/{sid}/compact",
            headers=jiao_hdr,
            json={"summary": "旧总控尝试推进归档", "author": "coordinator", "coordinator_epoch": 1},
        )
        assert stale_compact.status_code == 409
        assert stale_compact.json()["detail"]["code"] == "COORDINATOR_EPOCH_STALE"

        # 新总控持最新 coordinator_epoch=2 可正常推进 [epoch] 归档
        valid_compact = client.post(
            f"/ingest/v1/swarm/{sid}/compact",
            headers=mac_hdr,
            json={"summary": "新总控推进阶段基线", "author": "coordinator", "coordinator_epoch": 2},
        )
        assert valid_compact.status_code == 200

        # 4. Web 看板一键将对等席位 (@codex-mac) 设为新总控：不传 node_id 时自动继承来源节点 mac，消毒 @#main 备注并退役旧句柄
        missing_from = client.post(
            f"/api/v1/swarm/{sid}/takeover",
            headers=web_hdr,
            json={"from_member": "ghost-peer", "force": True},
        )
        assert missing_from.status_code == 404
        assert missing_from.json()["detail"]["code"] == "FROM_MEMBER_NOT_FOUND"

        web_promote = client.post(
            f"/api/v1/swarm/{sid}/takeover",
            headers=web_hdr,
            json={
                "from_member": "codex-mac",
                "force": True,
                "reason": "web handover @#main check",
            },
        )
        assert web_promote.status_code == 200, web_promote.text
        wp = web_promote.json()
        assert wp["coordinator_epoch"] == 3
        assert wp["coordinator"]["node_id"] == "mac"
        assert wp["coordinator_presence"]["pending_attach"] is True
        assert wp["coordinator_presence"]["pending_from"] == "codex-mac"
        old_peer = next(m for m in wp["members"] if m["name"] == "codex-mac")
        assert old_peer["state"] == "killed"

        # 被看板升格的对等会话调用旧句柄 wait 时，立即收到 promoted_to_coordinator=True 与最新代际，随后以 coordinator wait 自动解除 pending_attach！
        rebind_wait = client.post(
            f"/ingest/v1/swarm/{sid}/wait",
            headers=mac_hdr,
            json={"member_name": "codex-mac", "since": 0, "timeout_sec": 0.05},
        )
        assert rebind_wait.status_code == 200
        assert rebind_wait.json()["promoted_to_coordinator"] is True
        assert rebind_wait.json()["coordinator_epoch"] == 3

        coord_attach_wait = client.post(
            f"/ingest/v1/swarm/{sid}/wait",
            headers=mac_hdr,
            json={"member_name": "coordinator", "since": 0, "timeout_sec": 0.05, "coordinator_epoch": 3},
        )
        assert coord_attach_wait.status_code == 200
        det_after = client.get(f"/api/v1/swarm/{sid}", headers=web_hdr).json()
        assert det_after["coordinator_presence"]["pending_attach"] is False

        retired_again = client.post(
            f"/api/v1/swarm/{sid}/takeover",
            headers=web_hdr,
            json={"from_member": "codex-mac", "force": True},
        )
        assert retired_again.status_code == 409
        assert retired_again.json()["detail"]["code"] == "FROM_MEMBER_RETIRED"

        # 4b. V4 边界验证：所有冲突参数组合 400 拒绝、Web 代发不刷新总控心跳/不清 pending_attach、同节点双席位串会话防误认领、同一获授会话幂等认领不跳代、被超车退位与 daemon/poll 并发交错事务回滚隔离
        for bad_payload in (
            {"swarm_id": sid, "takeover_mode": "never", "name": "coordinator-force", "agent_kind": "codex"},
            {"swarm_id": sid, "takeover_mode": "takeover", "takeover": False, "agent_kind": "codex"},
            {"swarm_id": sid, "takeover_mode": "takeover", "name": "peer", "agent_kind": "codex"},
            {"swarm_id": sid, "takeover_mode": "never", "name": "claim:codex-mac:3", "agent_kind": "codex"},
        ):
            conflict_join = client.post("/ingest/v1/swarm/join", headers=mac_hdr, json=bad_payload)
            assert conflict_join.status_code == 400, (bad_payload, conflict_join.text)
            assert conflict_join.json()["detail"]["code"] == "CONFLICTING_TAKEOVER_ARGS"

        _asyncio.run(
            app.state.db.execute(
                "UPDATE swarm_members SET heartbeat_at = ? WHERE swarm_id = ? AND name = 'coordinator'",
                (stale_ts, sid),
            )
        )
        _asyncio.run(app.state.db.commit())
        web_proxy_post = client.post(
            f"/api/v1/swarm/{sid}/messages",
            headers=web_hdr,
            json={"author": "coordinator", "channel": "main", "text": "人工在网页端借总控名义插话"},
        )
        assert web_proxy_post.status_code == 200
        assert client.get(f"/api/v1/swarm/{sid}", headers=web_hdr).json()["coordinator_presence"]["is_online"] is False

        # 同节点 (mac) 同时存在两个 codex 对等席位：codex-mac-b 与 codex-mac-2；看板仅升格 codex-mac-2 -> E4
        peer_other = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"swarm_id": sid, "agent_kind": "codex", "name": "codex-mac-b", "takeover_mode": "never"},
        ).json()
        assert peer_other["joined_as"] == "codex-mac-b"
        peer2 = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"swarm_id": sid, "agent_kind": "codex", "takeover_mode": "never"},
        ).json()
        peer2_name = peer2["joined_as"]
        assert peer2_name == "codex-mac-2"
        wp2 = client.post(
            f"/api/v1/swarm/{sid}/takeover",
            headers=web_hdr,
            json={"from_member": peer2_name, "force": True},
        ).json()
        assert wp2["coordinator_epoch"] == 4
        assert wp2["coordinator_presence"]["pending_attach"] is True
        assert wp2["coordinator_presence"]["pending_from"] == peer2_name

        # Web 人工代发绝不能误清 pending_attach
        client.post(
            f"/api/v1/swarm/{sid}/messages",
            headers=web_hdr,
            json={"author": "coordinator", "channel": "main", "text": "Web 插话保持待接手态"},
        )
        assert client.get(f"/api/v1/swarm/{sid}", headers=web_hdr).json()["coordinator_presence"]["pending_attach"] is True

        # 同节点另一 codex 会话 (@codex-mac-b) 无 force 调用 join(takeover=True) 或冒用 claim:codex-mac-b:4 均被 409 拒绝，绝不出现双总控！
        other_unforced = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"swarm_id": sid, "agent_kind": "codex", "takeover": True},
        )
        assert other_unforced.status_code == 409
        assert other_unforced.json()["detail"]["code"] == "COORDINATOR_STILL_ACTIVE"

        other_fake_claim = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"swarm_id": sid, "agent_kind": "codex", "name": "claim:codex-mac-b:4"},
        )
        assert other_fake_claim.status_code == 409
        assert other_fake_claim.json()["detail"]["code"] == "COORDINATOR_CLAIM_MISMATCH"
        assert client.get(f"/api/v1/swarm/{sid}", headers=web_hdr).json()["coordinator_presence"]["pending_attach"] is True

        # 真正的目标窗口 (@codex-mac-2) 按口令调用 join(name='claim:codex-mac-2:4') 原子认领 E4（且即使与 wait 先后重复调用也保持幂等 E4，不跳代 E5）
        claim_join = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"swarm_id": sid, "agent_kind": "codex", "name": f"claim:{peer2_name}:4"},
        )
        assert claim_join.status_code == 200, claim_join.text
        cj = claim_join.json()
        assert cj["joined_as"] == "coordinator"
        assert cj["coordinator_epoch"] == 4
        assert client.get(f"/api/v1/swarm/{sid}", headers=web_hdr).json()["coordinator_presence"]["pending_attach"] is False

        claim_join_retry = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"swarm_id": sid, "agent_kind": "codex", "from_member": peer2_name, "claim_epoch": 4},
        )
        assert claim_join_retry.status_code == 200
        assert claim_join_retry.json()["coordinator_epoch"] == 4

        # 若某对等席位升格为 E5 后在首次 wait 前又被 E6 接管超车，其旧句柄 wait 与旧代际 claim 均提示过期退位
        peer3 = client.post(
            "/ingest/v1/swarm/join",
            headers=jiao_hdr,
            json={"swarm_id": sid, "agent_kind": "antigravity", "name": "agy-jiao-peer", "takeover_mode": "never"},
        ).json()
        assert peer3["joined_as"] == "agy-jiao-peer"
        wp3 = client.post(
            f"/api/v1/swarm/{sid}/takeover",
            headers=web_hdr,
            json={"from_member": "agy-jiao-peer", "force": True},
        ).json()
        assert wp3["coordinator_epoch"] == 5
        wp4 = client.post(
            f"/api/v1/swarm/{sid}/takeover",
            headers=web_hdr,
            json={"node_id": "mac", "agent_kind": "codex", "force": True},
        ).json()
        assert wp4["coordinator_epoch"] == 6
        overtaken_wait = client.post(
            f"/ingest/v1/swarm/{sid}/wait",
            headers=jiao_hdr,
            json={"member_name": "agy-jiao-peer", "since": 0, "timeout_sec": 0.05},
        )
        assert overtaken_wait.status_code == 200
        ow = overtaken_wait.json()
        assert ow["promoted_to_coordinator"] is False
        assert ow["coordinator_superseded"] is True
        assert ow["provided_epoch"] == 5
        assert ow["current_epoch"] == 6

        stale_claim = client.post(
            "/ingest/v1/swarm/join",
            headers=jiao_hdr,
            json={"swarm_id": sid, "agent_kind": "antigravity", "name": "claim:agy-jiao-peer:5"},
        )
        assert stale_claim.status_code == 409
        assert stale_claim.json()["detail"]["code"] == "COORDINATOR_EPOCH_STALE"

        for missing_ep_payload in (
            {"swarm_id": sid, "agent_kind": "antigravity", "name": "claim:agy-jiao-peer"},
            {"swarm_id": sid, "agent_kind": "antigravity", "from_member": "agy-jiao-peer"},
        ):
            bad_claim = client.post("/ingest/v1/swarm/join", headers=jiao_hdr, json=missing_ep_payload)
            assert bad_claim.status_code == 400, (missing_ep_payload, bad_claim.text)
            assert bad_claim.json()["detail"]["code"] == "INVALID_CLAIM_TOKEN"

        # 4c. 并发交错回滚隔离测试：模拟移交事务在写交接公告 INSERT 前挂起，并发触发 daemon/poll + 已有席位 rejoin + prune_old_swarms_once(db)，再令公告 INSERT 抛错及取消，验证全量回滚零脏写；以及 /wait 认领第二条 UPDATE 失败回滚
        from types import SimpleNamespace
        import matrix_swarm.hub.swarm as swarm_mod
        from matrix_swarm.hub.models import SwarmDaemonPollRequest, SwarmMemberAddRequest, SwarmWaitRequest
        from matrix_swarm.hub.swarm import (
            add_swarm_members_impl,
            ingest_swarm_daemon_poll,
            ingest_wait_swarm_board,
            prune_old_swarms_once,
            takeover_coordinator_impl,
        )

        tx_peer = client.post(
            "/ingest/v1/swarm/join",
            headers=jiao_hdr,
            json={"swarm_id": sid, "agent_kind": "antigravity", "name": "agy-tx-peer", "takeover_mode": "never"},
        ).json()["joined_as"]
        rejoin_peer = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"swarm_id": sid, "agent_kind": "codex", "name": "codex-rejoin-peer", "takeover_mode": "never"},
        ).json()["joined_as"]
        lease_tx = client.post(
            "/ingest/v1/leases/acquire",
            headers=jiao_hdr,
            json={
                "resource_key": "custom:dev-laptop:tx-rollback-check",
                "holder": f"swarm:{sid}:{tx_peer}",
                "project": "matrix-monitor",
                "task": "tx-atomicity",
                "ttl_sec": 1800,
            },
        ).json()["lease"]["lease_id"]
        pre_head = client.get(f"/api/v1/swarm/{sid}", headers=web_hdr).json()["swarm"]["head_seq"]

        async def _verify_interleaved_rollback() -> None:
            orig_connect = swarm_mod.aiosqlite.connect
            entered_msg_insert = _asyncio.Event()
            release_fail = _asyncio.Event()

            def _patched_connect(*args: object, **kwargs: object) -> object:
                async def _open_wrapped() -> object:
                    conn = await orig_connect(*args, **kwargs)  # type: ignore[arg-type]
                    orig_conn_exec = conn.execute

                    def _conn_exec(sql: str, parameters: object = ()) -> object:
                        if "INSERT INTO swarm_messages" in sql and "coordinator_takeover" in str(parameters):
                            async def _fail_coro() -> object:
                                entered_msg_insert.set()
                                await release_fail.wait()
                                raise RuntimeError("simulated_handover_insert_failure")
                            return _fail_coro()
                        return orig_conn_exec(sql, parameters)

                    conn.execute = _conn_exec  # type: ignore[method-assign]
                    return conn

                return _open_wrapped()

            fake_req = SimpleNamespace(app=app)
            swarm_mod.aiosqlite.connect = _patched_connect  # type: ignore[assignment]
            try:
                t_takeover = _asyncio.create_task(
                    takeover_coordinator_impl(
                        fake_req,  # type: ignore[arg-type]
                        sid,
                        target_node="dev-laptop",
                        agent_kind="antigravity",
                        from_member=tx_peer,
                        force=True,
                    )
                )
                await entered_msg_insert.wait()
                # 同时并发触发 daemon/poll、rejoin 与无 bus 参数的 prune_old_swarms_once(app.state.db)
                t_poll = _asyncio.create_task(
                    ingest_swarm_daemon_poll(
                        SwarmDaemonPollRequest(timeout_sec=0.0, paseo_ready=True, daemon_version="test-v5"),
                        fake_req,  # type: ignore[arg-type]
                        {"id": "dev-laptop"},
                    )
                )
                t_rejoin = _asyncio.create_task(
                    add_swarm_members_impl(
                        fake_req,  # type: ignore[arg-type]
                        sid,
                        SwarmMemberAddRequest(name=rejoin_peer, driver="attach", rejoin=True),
                        caller_node="mac",
                    )
                )
                t_prune = _asyncio.create_task(prune_old_swarms_once(app.state.db))
                await _asyncio.sleep(0.03)
                assert not t_poll.done() and not t_rejoin.done() and not t_prune.done()
                release_fail.set()
                try:
                    await t_takeover
                    raise AssertionError("expected simulated_handover_insert_failure")
                except RuntimeError as exc:
                    assert "simulated_handover_insert_failure" in str(exc)
                poll_res, rejoin_res, prune_res = await _asyncio.gather(t_poll, t_rejoin, t_prune)
                assert poll_res["ok"] is True
                assert rejoin_res["ok"] is True
                assert "swarm_tasks_deleted" in prune_res
            finally:
                swarm_mod.aiosqlite.connect = orig_connect  # type: ignore[assignment]

        client.portal.call(_verify_interleaved_rollback)
        post_tx_det = client.get(f"/api/v1/swarm/{sid}", headers=web_hdr).json()
        assert post_tx_det["swarm"]["coordinator_epoch"] == 6
        assert post_tx_det["swarm"]["head_seq"] == pre_head
        assert post_tx_det["coordinator_presence"]["node_id"] == "mac"
        tx_peer_after = next(m for m in post_tx_det["members"] if m["name"] == tx_peer)
        assert tx_peer_after["state"] != "killed"
        leases_after = client.get("/api/v1/leases", headers=web_hdr).json()["leases"]
        tx_lease_row = next(item for item in leases_after if item["lease_id"] == lease_tx)
        assert tx_lease_row["holder"] == f"swarm:{sid}:{tx_peer}"

        # /wait 认领第二条 UPDATE 失败时，coordinator 的 pending_takeover 不得提前刷成 claimed_by
        wp_tx = client.post(
            f"/api/v1/swarm/{sid}/takeover",
            headers=web_hdr,
            json={"from_member": tx_peer, "force": True},
        ).json()
        assert wp_tx["coordinator_epoch"] == 7
        assert wp_tx["coordinator_presence"]["pending_attach"] is True

        async def _verify_wait_claim_rollback() -> None:
            orig_connect = swarm_mod.aiosqlite.connect

            def _patched_claim_connect(*args: object, **kwargs: object) -> object:
                async def _open_claim_wrapped() -> object:
                    conn = await orig_connect(*args, **kwargs)  # type: ignore[arg-type]
                    orig_conn_exec = conn.execute

                    def _conn_exec(sql: str, parameters: object = ()) -> object:
                        if "promoted_claimed:" in str(parameters):
                            async def _fail_second_upd() -> object:
                                raise RuntimeError("simulated_second_claim_update_failure")
                            return _fail_second_upd()
                        return orig_conn_exec(sql, parameters)

                    conn.execute = _conn_exec  # type: ignore[method-assign]
                    return conn

                return _open_claim_wrapped()

            fake_req = SimpleNamespace(app=app)
            swarm_mod.aiosqlite.connect = _patched_claim_connect  # type: ignore[assignment]
            try:
                try:
                    await ingest_wait_swarm_board(
                        sid,
                        SwarmWaitRequest(member_name=tx_peer, since=0, timeout_sec=0.05),
                        fake_req,  # type: ignore[arg-type]
                        {"id": "dev-laptop"},
                    )
                    raise AssertionError("expected simulated_second_claim_update_failure")
                except RuntimeError as exc:
                    assert "simulated_second_claim_update_failure" in str(exc)
            finally:
                swarm_mod.aiosqlite.connect = orig_connect  # type: ignore[assignment]

        client.portal.call(_verify_wait_claim_rollback)
        det_still_pending = client.get(f"/api/v1/swarm/{sid}", headers=web_hdr).json()
        assert det_still_pending["coordinator_presence"]["pending_attach"] is True
        assert det_still_pending["coordinator_presence"]["pending_from"] == tx_peer

        # 4d. 并发锁外查杀态竞态回归 (#54)：先占住 write_lock，依次排入升格 mac 席位与 gpu-box-01 同名 join(never)，验证退役席位 node_id 不被篡改且原席位 wait 正常换绑
        race_peer = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"swarm_id": sid, "agent_kind": "codex", "name": "codex-race-mac", "takeover_mode": "never"},
        ).json()["joined_as"]
        assert race_peer == "codex-race-mac"

        async def _verify_promote_vs_rejoin_race() -> tuple[dict, dict]:
            from matrix_swarm.hub.models import SwarmWorkgroupJoinRequest
            from matrix_swarm.hub.swarm import join_workgroup_impl

            fake_req = SimpleNamespace(app=app)
            bus = app.state.swarm_bus
            await bus.write_lock.acquire()
            try:
                t_prom = _asyncio.create_task(
                    takeover_coordinator_impl(
                        fake_req,  # type: ignore[arg-type]
                        sid,
                        target_node="mac",
                        agent_kind="codex",
                        from_member=race_peer,
                        force=True,
                    )
                )
                await _asyncio.sleep(0.02)
                t_feng_join = _asyncio.create_task(
                    join_workgroup_impl(
                        fake_req,  # type: ignore[arg-type]
                        SwarmWorkgroupJoinRequest(
                            swarm_id=sid,
                            name=race_peer,
                            agent_kind="codex",
                            takeover_mode="never",
                        ),
                        caller_node="gpu-box-01",
                    )
                )
                await _asyncio.sleep(0.02)
            finally:
                bus.write_lock.release()
            return await _asyncio.gather(t_prom, t_feng_join)

        prom_out, feng_out = client.portal.call(_verify_promote_vs_rejoin_race)
        assert prom_out["coordinator_epoch"] == 8
        assert feng_out["joined_as"] == f"{race_peer}-2"
        race_wait = client.post(
            f"/ingest/v1/swarm/{sid}/wait",
            headers=mac_hdr,
            json={"member_name": race_peer, "since": 0, "timeout_sec": 0.05},
        ).json()
        assert race_wait["promoted_to_coordinator"] is True
        assert race_wait["coordinator_epoch"] == 8

        # 4e. 跨节点同名并发选名防覆盖与后缀耗尽 409 回归 (#57)：mac 拥有 testpeer，gpu-box-01 与 dev-laptop 并发 join(name='testpeer', never) 分别获 -2 与 -3 且原属主绝不被覆盖
        tp_mac = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"swarm_id": sid, "agent_kind": "codex", "name": "testpeer", "takeover_mode": "never"},
        ).json()
        assert tp_mac["joined_as"] == "testpeer"

        async def _verify_cross_node_suffix_race() -> tuple[dict, dict]:
            from matrix_swarm.hub.models import SwarmWorkgroupJoinRequest
            from matrix_swarm.hub.swarm import join_workgroup_impl

            fake_req = SimpleNamespace(app=app)
            bus = app.state.swarm_bus
            await bus.write_lock.acquire()
            try:
                t_j1 = _asyncio.create_task(
                    join_workgroup_impl(
                        fake_req,  # type: ignore[arg-type]
                        SwarmWorkgroupJoinRequest(
                            swarm_id=sid,
                            name="testpeer",
                            agent_kind="codex",
                            takeover_mode="never",
                        ),
                        caller_node="dev-laptop",
                    )
                )
                t_j2 = _asyncio.create_task(
                    join_workgroup_impl(
                        fake_req,  # type: ignore[arg-type]
                        SwarmWorkgroupJoinRequest(
                            swarm_id=sid,
                            name="testpeer",
                            agent_kind="codex",
                            takeover_mode="never",
                        ),
                        caller_node="gpu-box-01",
                    )
                )
                await _asyncio.sleep(0.03)
            finally:
                bus.write_lock.release()
            return await _asyncio.gather(t_j1, t_j2)

        j1_out, j2_out = client.portal.call(_verify_cross_node_suffix_race)
        assert {j1_out["joined_as"], j2_out["joined_as"]} == {"testpeer-2", "testpeer-3"}
        det_tp = client.get(f"/api/v1/swarm/{sid}", headers=web_hdr).json()
        tp_by_name = {m["name"]: m["node_id"] for m in det_tp["members"]}
        assert tp_by_name["testpeer"] == "mac"
        assert tp_by_name[j1_out["joined_as"]] == "dev-laptop"
        assert tp_by_name[j2_out["joined_as"]] == "gpu-box-01"

        # 4f. 带资源的新增成员并发冲突、INSERT 异常与等写锁取消回滚回归 (#60)：败方仅回收未绑定租约，不误释放胜方租约、不抛 NameError
        async def _verify_resource_add_rollback_and_cancel() -> None:
            from fastapi import HTTPException as _HTTPExc

            fake_req = SimpleNamespace(app=app)
            bus = app.state.swarm_bus

            # (i) 两节点并发同名 add 且各带不同 custom 资源：1 成功 1 报 409 MEMBER_ALREADY_EXISTS，仅胜方租约保持 active
            r_add1, r_add2 = await _asyncio.gather(
                add_swarm_members_impl(
                    fake_req,  # type: ignore[arg-type]
                    sid,
                    SwarmMemberAddRequest(
                        name="res-peer-dup",
                        node_id="dev-laptop",
                        driver="attach",
                        rejoin=False,
                        resources=["custom:dev-laptop:dup-r1"],
                    ),
                    caller_node="dev-laptop",
                ),
                add_swarm_members_impl(
                    fake_req,  # type: ignore[arg-type]
                    sid,
                    SwarmMemberAddRequest(
                        name="res-peer-dup",
                        node_id="gpu-box-01",
                        driver="attach",
                        rejoin=False,
                        resources=["custom:gpu-box-01:dup-r2"],
                    ),
                    caller_node="gpu-box-01",
                ),
                return_exceptions=True,
            )
            oks = [x for x in (r_add1, r_add2) if isinstance(x, dict)]
            errs = [x for x in (r_add1, r_add2) if isinstance(x, _HTTPExc)]
            assert len(oks) == 1 and len(errs) == 1
            assert errs[0].status_code == 409

            # (ii) 等写锁期间被取消：预取的 custom:dev-laptop:cancel-r1 必须被自动释放
            await bus.write_lock.acquire()
            t_cancel = _asyncio.create_task(
                add_swarm_members_impl(
                    fake_req,  # type: ignore[arg-type]
                    sid,
                    SwarmMemberAddRequest(
                        name="res-peer-cancel",
                        node_id="dev-laptop",
                        driver="attach",
                        rejoin=False,
                        resources=["custom:dev-laptop:cancel-r1"],
                    ),
                    caller_node="dev-laptop",
                )
            )
            await _asyncio.sleep(0.04)
            t_cancel.cancel()
            bus.write_lock.release()
            try:
                await t_cancel
            except _asyncio.CancelledError:
                pass

        client.portal.call(_verify_resource_add_rollback_and_cancel)
        active_res_keys = {
            item["resource_key"]
            for item in client.get("/api/v1/leases", headers=web_hdr).json()["leases"]
            if item["status"] == "active"
        }
        assert len(active_res_keys & {"custom:dev-laptop:dup-r1", "custom:gpu-box-01:dup-r2"}) == 1
        assert "custom:dev-laptop:cancel-r1" not in active_res_keys

        # 4g. 租约读回中途取消与同 holder 排队 reused=True 保护回归 (#64)
        async def _verify_readback_cancel_and_reused_guard() -> None:
            from matrix_swarm.hub.leases import acquire_lease_impl
            from matrix_swarm.hub.models import LeaseAcquireRequest

            fake_req = SimpleNamespace(app=app)
            orig_connect = swarm_mod.aiosqlite.connect

            # (i) 申请两项资源，在第二项落库后读回 (SELECT * FROM resource_leases WHERE lease_id = ?) 时取消：两项均须完整回收
            hit_second_readback = _asyncio.Event()
            block_readback = _asyncio.Event()

            def _patched_connect_rb(*args: object, **kwargs: object) -> object:
                async def _open_wrapped() -> object:
                    conn = await orig_connect(*args, **kwargs)  # type: ignore[arg-type]
                    orig_conn_exec = conn.execute

                    def _exec_readback_hook(sql: str, parameters: object = ()) -> object:
                        if "SELECT * FROM resource_leases WHERE lease_id = ?" in sql:
                            async def _maybe_pause() -> object:
                                cur = await orig_conn_exec(sql, parameters)
                                row = await cur.fetchone()
                                await cur.close()
                                cur2 = await orig_conn_exec(sql, parameters)
                                if row is not None and str(row["resource_key"]) == "custom:dev-laptop:rb-r2":
                                    hit_second_readback.set()
                                    await block_readback.wait()
                                return cur2

                            class _Ctx:
                                async def __aenter__(self_inner) -> object:
                                    self_inner._c = await _maybe_pause()
                                    return self_inner._c

                                async def __aexit__(self_inner, *exc: object) -> None:
                                    await self_inner._c.close()

                            return _Ctx()
                        return orig_conn_exec(sql, parameters)

                    conn.execute = _exec_readback_hook  # type: ignore[method-assign]
                    return conn

                return _open_wrapped()

            swarm_mod.aiosqlite.connect = _patched_connect_rb  # type: ignore[assignment]
            try:
                t_rb = _asyncio.create_task(
                    add_swarm_members_impl(
                        fake_req,  # type: ignore[arg-type]
                        sid,
                        SwarmMemberAddRequest(
                            name="res-peer-rb",
                            node_id="dev-laptop",
                            driver="attach",
                            rejoin=False,
                            resources=["custom:dev-laptop:rb-r1", "custom:dev-laptop:rb-r2"],
                        ),
                        caller_node="dev-laptop",
                    )
                )
                await hit_second_readback.wait()
                t_rb.cancel()
                block_readback.set()
                try:
                    await t_rb
                except _asyncio.CancelledError:
                    pass
            finally:
                swarm_mod.aiosqlite.connect = orig_connect  # type: ignore[assignment]

            # (ii) 先占 lease_lock，依次排入同 holder 同资源的独立申请与 add，再注入成员 INSERT 失败：独立申请的租约 (reused=True) 绝不能被误释放
            llock = app.state.lease_lock
            await llock.acquire()
            t_indep = _asyncio.create_task(
                acquire_lease_impl(
                    fake_req,  # type: ignore[arg-type]
                    LeaseAcquireRequest(
                        resource_key="custom:dev-laptop:reused-keep",
                        target_node="dev-laptop",
                        holder=f"swarm:{sid}:res-peer-reused",
                        project="matrix-monitor",
                        task="pre-acquired",
                        ttl_sec=1800,
                    ),
                    caller_node="dev-laptop",
                )
            )
            await _asyncio.sleep(0.01)

            def _patched_connect_fail_insert(*args: object, **kwargs: object) -> object:
                async def _open_wrapped() -> object:
                    conn = await orig_connect(*args, **kwargs)  # type: ignore[arg-type]
                    orig_conn_exec = conn.execute

                    def _exec_fail_member_insert(sql: str, parameters: object = ()) -> object:
                        if "INSERT INTO swarm_members" in sql and "res-peer-reused" in str(parameters):
                            async def _boom() -> object:
                                raise RuntimeError("simulated_member_insert_boom")
                            return _boom()
                        return orig_conn_exec(sql, parameters)

                    conn.execute = _exec_fail_member_insert  # type: ignore[method-assign]
                    return conn

                return _open_wrapped()

            swarm_mod.aiosqlite.connect = _patched_connect_fail_insert  # type: ignore[assignment]
            try:
                t_add_reused = _asyncio.create_task(
                    add_swarm_members_impl(
                        fake_req,  # type: ignore[arg-type]
                        sid,
                        SwarmMemberAddRequest(
                            name="res-peer-reused",
                            node_id="dev-laptop",
                            driver="attach",
                            rejoin=False,
                            resources=["custom:dev-laptop:reused-keep", "custom:dev-laptop:reused-drop"],
                        ),
                        caller_node="dev-laptop",
                    )
                )
                await _asyncio.sleep(0.02)
                llock.release()
                indep_res = await t_indep
                assert indep_res["ok"] is True
                try:
                    await t_add_reused
                    raise AssertionError("expected simulated_member_insert_boom")
                except RuntimeError as exc:
                    assert "simulated_member_insert_boom" in str(exc)
            finally:
                if llock.locked():
                    llock.release()
                swarm_mod.aiosqlite.connect = orig_connect  # type: ignore[assignment]

        client.portal.call(_verify_readback_cancel_and_reused_guard)
        active_res_keys2 = {
            item["resource_key"]
            for item in client.get("/api/v1/leases", headers=web_hdr).json()["leases"]
            if item["status"] == "active"
        }
        assert "custom:dev-laptop:rb-r1" not in active_res_keys2
        assert "custom:dev-laptop:rb-r2" not in active_res_keys2
        assert "custom:dev-laptop:reused-keep" in active_res_keys2
        assert "custom:dev-laptop:reused-drop" not in active_res_keys2

        # 5. 大模型研究主题工作群即使离线 auto 接管也绝不绕过 Opus 5.6 禁用红线
        llm_sw = client.post(
            "/ingest/v1/swarm",
            headers=jiao_hdr,
            json={"title": "大模型预训练架构实验群", "project": "llm-pretrain"},
        ).json()["swarm"]["swarm_id"]
        _asyncio.run(
            app.state.db.execute(
                "UPDATE swarm_members SET heartbeat_at = ? WHERE swarm_id = ? AND name = 'coordinator'",
                (stale_ts, llm_sw),
            )
        )
        _asyncio.run(app.state.db.commit())
        llm_auto_opus56 = client.post(
            "/ingest/v1/swarm/join",
            headers=mac_hdr,
            json={"swarm_id": llm_sw, "agent_kind": "claude", "provider_model": "claude/claude-opus-5-6@max"},
        )
        assert llm_auto_opus56.status_code == 409
        assert llm_auto_opus56.json()["detail"]["code"] == "OPUS56_LLM_RESEARCH_RESTRICTED"
