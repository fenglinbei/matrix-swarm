"""Matrix Swarm Hub 后端全量契约与端到端协同测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time

from httpx import ASGITransport, AsyncClient
import pytest
from starlette.testclient import TestClient

from matrix_swarm.hub.swarm import check_swarms_once
from conftest import auth_headers, create_seeded_test_app as create_app, load_sdk_modules, make_test_settings


def _node_bearer(tokens_file: Path, node_id: str = "dev-laptop") -> dict[str, str]:
    tokens = json.loads(tokens_file.read_text(encoding="utf-8"))
    return {"Authorization": f"Bearer {tokens[node_id]}"}


def test_swarm_hetero_review_routing_and_model_catalog(tmp_path: Path) -> None:
    """验证节点模型目录同步、主控查询列表、默认 hetero-review 跨家族分配 Verifier 及不可用拦截。"""
    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        node_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        web_hdr = auth_headers()

        # 1. dev-laptop 上报三大家族最新模型目录（antigravity cli + codex paseo + claude paseo + muse quota_exhausted）
        sync_resp = client.post(
            "/ingest/v1/swarm/models",
            headers=node_hdr,
            json={
                "replace_all": True,
                "items": [
                    {
                        "provider": "antigravity",
                        "family": "gemini",
                        "driver": "cli",
                        "default_model": "gemini-4-neon-high",
                        "models": [
                            "gemini-4-neon-high",
                            "gemini-helium-high",
                            "gemini-4-carbon-high",
                        ],
                        "status": "available",
                    },
                    {
                        "provider": "codex",
                        "family": "codex",
                        "driver": "paseo",
                        "default_model": "gpt-6.3-astra",
                        "models": ["gpt-6.3-astra", "gpt-6.2-sol"],
                        "status": "available",
                    },
                    {
                        "provider": "claude",
                        "family": "claude",
                        "driver": "paseo",
                        "default_model": "claude-opus-5-5",
                        "models": ["claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5"],
                        "status": "available",
                    },
                    {
                        "provider": "claude",
                        "family": "claude",
                        "driver": "cli",
                        "default_model": "claude-opus-5-6",
                        "models": ["claude-opus-5-6", "claude-opus-5-5"],
                        "status": "available",
                    },
                    {
                        "provider": "muse",
                        "family": "other",
                        "driver": "paseo",
                        "default_model": "muse-1",
                        "models": ["muse-1"],
                        "status": "quota_exhausted",
                        "quota_note": "weekly cap hit",
                    },
                ],
            },
        )
        assert sync_resp.status_code == 200
        models = client.get("/api/v1/swarm/models?node_id=dev-laptop", headers=web_hdr).json()["models"]
        assert len(models) == 5
        assert models[0]["status"] == "available"

        # 2. 创建默认 hetero-review Swarm
        sw = client.post(
            "/ingest/v1/swarm",
            headers=node_hdr,
            json={
                "title": "Hetero Review Pipeline",
                "project": "matrix-monitor",
                "repo_root": "/workspace/demo-repo",
                "coordinator_agent_kind": "antigravity",
                "coordinator_model": "antigravity/gemini-4-neon-high",
            },
        ).json()
        sid = sw["swarm"]["swarm_id"]
        assert sw["swarm"]["model_routing"] == "hetero-review"
        assert "markdown_table" in sw["assignment_summary"]

        # 3a. 添加主执行 author（不传 provider_model -> 默认 antigravity/gemini-4-neon-xhigh + 自动对齐 cli 驱动）
        add_primary = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "core",
                "role": "author",
                "driver": "paseo",
                "workspace_mode": "worktree",
                "owned_paths": ["hub/app/swarm.py"],
                "brief": "Implement core swarm engine.",
            },
        )
        assert add_primary.status_code == 200
        primary_mem = add_primary.json()["members"][0]
        assert primary_mem["provider_model"] == "antigravity/gemini-4-neon-xhigh"
        assert primary_mem["driver"] == "cli"
        assert "默认分工" in primary_mem["selection_source"]

        # 3b. 添加副执行 sub-author（不传 provider_model -> 默认 antigravity/gemini-helium-xhigh）
        add_secondary = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "helper",
                "role": "sub-author",
                "driver": "paseo",
                "workspace_mode": "worktree",
                "owned_paths": ["scripts/setup-swarm-node.py"],
                "brief": "Wire helper script.",
            },
        )
        assert add_secondary.status_code == 200
        assert add_secondary.json()["members"][0]["provider_model"] == "antigravity/gemini-helium-xhigh"

        # 4a. 添加主代码审查 verifier（不传 provider_model -> 默认 codex/gpt-6.3-astra@max）
        add_verifier = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "code-rev",
                "role": "verifier",
                "driver": "paseo",
                "brief": "Run full contract test suite against #1.",
            },
        )
        assert add_verifier.status_code == 200
        ver_mem = add_verifier.json()["members"][0]
        assert ver_mem["model_family"] == "codex"
        assert ver_mem["provider_model"] == "codex/gpt-6.3-astra@max"
        assert ver_mem["driver"] == "paseo"

        # 4b. 添加主视觉审查 visual-verifier（不传 provider_model -> 默认升级为 claude/claude-opus-5-6@max，并自动选中支持 5.6 的 cli 驱动）
        add_visual = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "ui-rev",
                "role": "visual-verifier",
                "driver": "paseo",
                "brief": "Audit UI layout and tokens.",
            },
        )
        assert add_visual.status_code == 200
        vis_mem = add_visual.json()["members"][0]
        assert vis_mem["model_family"] == "claude"
        assert vis_mem["provider_model"] == "claude/claude-opus-5-6@max"
        assert vis_mem["driver"] == "cli"
        assert "`@ui-rev`" in add_visual.json()["assignment_summary"]["markdown_table"]
        assert "严禁使用 Opus 5.6" in add_visual.json()["assignment_summary"]["opus56_compliance_notice"]

        # 4b-2. 大模型研究任务红线保护：自动路由跳过 claude-opus-5-6 回退至 claude-opus-5-5@max (paseo)，显式指定 5.6 则 409 拦截
        add_llm_auto = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "llm-vis",
                "role": "visual-verifier",
                "driver": "paseo",
                "brief": "审查大模型预训练与 RLHF 对齐损失曲线。",
            },
        )
        assert add_llm_auto.status_code == 200
        llm_vis_mem = add_llm_auto.json()["members"][0]
        assert llm_vis_mem["provider_model"] == "claude/claude-opus-5-5@max"
        assert llm_vis_mem["driver"] == "paseo"
        assert "大模型研究避让 Opus 5.6" in llm_vis_mem["selection_source"]

        add_llm_explicit_56 = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "llm-bad",
                "role": "author",
                "driver": "cli",
                "provider_model": "opus",
                "brief": "设计新一代 LLM Pretrain Tokenizer 词表压缩实验。",
            },
        )
        assert add_llm_explicit_56.status_code == 409
        assert add_llm_explicit_56.json()["detail"]["code"] == "OPUS56_LLM_RESEARCH_RESTRICTED"
        assert "claude/claude-opus-5-5@max" in add_llm_explicit_56.json()["detail"]["suggested_models"]

        # 4c. 显式人工指定白名单模型与推理挡位（如 "astra@ultra" 或传 reasoning_effort="medium"）
        add_explicit = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "custom-slice",
                "role": "author",
                "driver": "paseo",
                "provider_model": "astra@ultra",
                "brief": "Custom overridden model and reasoning tier.",
            },
        )
        assert add_explicit.status_code == 200
        assert add_explicit.json()["members"][0]["provider_model"] == "codex/gpt-6.3-astra@ultra"
        assert add_explicit.json()["members"][0]["selection_source"] == "手动指定"

        # 4d. 显式请求已停用模型（Astra 6 / Terra / Sol / Sonnet / Fable）必须返回 409 DISALLOWED_MODEL
        for banned_spec in ("fable", "codex/gpt-6-astra", "codex/gpt-6.1-terra", "codex/gpt-6.2-sol", "claude/claude-sonnet-5-5"):
            banned_res = client.post(
                f"/ingest/v1/swarm/{sid}/members",
                headers=node_hdr,
                json={
                    "name": "banned-try",
                    "role": "author",
                    "driver": "paseo",
                    "provider_model": banned_spec,
                    "brief": "Should be blocked by whitelist.",
                },
            )
            assert banned_res.status_code == 409
            assert banned_res.json()["detail"]["code"] == "DISALLOWED_MODEL"

        # 5. 若显式请求已配额耗尽的 muse，必须返回 409 MODEL_UNAVAILABLE 并附带可用列表
        bad_model = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "extra",
                "role": "author",
                "driver": "paseo",
                "provider_model": "muse/muse-1",
                "brief": "Should be rejected.",
            },
        )
        assert bad_model.status_code == 409
        assert bad_model.json()["detail"]["code"] == "MODEL_UNAVAILABLE"
        assert len(bad_model.json()["detail"]["available_models"]) == 4


def test_swarm_dual_locks_out_of_scope_audit_and_lease_cleanup(tmp_path: Path) -> None:
    """验证 owned_paths 目录树前缀互斥、GPU 租约原子联动、Diff 越界告警与敏感文件脱敏。"""
    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        node_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        web_hdr = auth_headers()

        sw = client.post(
            "/ingest/v1/swarm",
            headers=node_hdr,
            json={
                "title": "Lock & Diff Audit Test",
                "project": "matrix-monitor",
                "repo_root": "/repo/matrix-monitor",
                "merge_policy": "human_approve",
            },
        ).json()
        sid = sw["swarm"]["swarm_id"]

        # 1. 添加持有 web/src/components/swarm 与 gpu:dev-laptop:0 的成员
        r1 = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "ui",
                "role": "author",
                "driver": "attach",
                "agent_kind": "claude",
                "workspace_mode": "worktree",
                "owned_paths": ["web/src/components/swarm"],
                "resources": ["gpu:dev-laptop:0"],
                "brief": "Build SwarmView.",
            },
        )
        assert r1.status_code == 200
        ui_mem = r1.json()["members"][0]
        assert len(ui_mem["lease_ids"]) == 1

        # 确认全局租约表已锁定 gpu:dev-laptop:0
        leases = client.get("/api/v1/leases", headers=web_hdr).json()["leases"]
        assert len(leases) == 1
        assert leases[0]["resource_key"] == "gpu:dev-laptop:0"
        assert leases[0]["holder"] == f"swarm:{sid}:ui"

        # 2. 另一成员尝试申请父目录 web/src/components 或子文件 web/src/components/swarm/SwarmView.tsx -> 409
        conflict = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "ui2",
                "role": "author",
                "driver": "attach",
                "owned_paths": ["web/src/components/swarm/SwarmView.tsx"],
            },
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "PATH_OWNERSHIP_CONFLICT"

        # 3. 上报含越界修改 (package.json) 与敏感文件 (.env) 的 Diff 快照
        raw_patch = (
            "diff --git a/web/src/components/swarm/SwarmView.tsx b/web/src/components/swarm/SwarmView.tsx\n"
            "+++ b/web/src/components/swarm/SwarmView.tsx\n"
            "+export const SwarmView = () => null;\n"
            "diff --git a/.env b/.env\n"
            "+++ b/.env\n"
            "+OPENAI_API_KEY=sk-top-secret-should-never-leak\n"
            "diff --git a/web/package.json b/web/package.json\n"
            "+++ b/web/package.json\n"
            "+  \"extra\": true\n"
        )
        art_resp = client.post(
            f"/ingest/v1/swarm/{sid}/members/ui/artifact",
            headers=node_hdr,
            json={
                "head_commit": "deadbeef12345678",
                "changed_files": [
                    "web/src/components/swarm/SwarmView.tsx",
                    ".env",
                    "web/package.json",
                ],
                "diff_stat": {"insertions": 3, "deletions": 0, "files_count": 3},
                "diff_patch": raw_patch,
                "log_tail": ["npm run typecheck -> ok"],
            },
        )
        assert art_resp.status_code == 200
        art_body = art_resp.json()
        assert "web/package.json" in art_body["out_of_scope_files"]
        assert ".env" in art_body["sensitive_redacted"]
        assert "sk-top-secret-should-never-leak" not in art_body["member"]["diff_patch"]
        assert "REDACTED SENSITIVE FILE DIFF" in art_body["member"]["diff_patch"]

        # 越界合入未带 force=true 时应被 409 拦截
        merge_block = client.post(
            f"/api/v1/swarm/{sid}/members/ui/action",
            headers=web_hdr,
            json={"action": "approve_merge", "force": False},
        )
        assert merge_block.status_code == 409
        assert merge_block.json()["detail"]["code"] == "OUT_OF_SCOPE_REQUIRES_FORCE"

        # 未合入 worktree 不带 force kill 时应保护现场返回 409
        kill_guard = client.patch(
            f"/ingest/v1/swarm/{sid}/members/ui",
            headers=node_hdr,
            json={"action": "kill", "force": False},
        )
        assert kill_guard.status_code == 409
        assert kill_guard.json()["detail"]["code"] == "UNMERGED_WORKTREE"

        # 带 force=true 退役成员后，其占用的 GPU 租约立即自动释放
        kill_ok = client.patch(
            f"/ingest/v1/swarm/{sid}/members/ui",
            headers=node_hdr,
            json={"action": "kill", "force": True},
        )
        assert kill_ok.status_code == 200
        active_leases_after = client.get("/api/v1/leases", headers=web_hdr).json()["leases"]
        assert active_leases_after == []


@pytest.mark.anyio
async def test_swarm_async_wait_doorbell_channels_and_zero_token_stall(tmp_path: Path) -> None:
    """验证异步 swarm_wait 门铃精准唤醒、分片组 @prefix / 频道 @#channel 路由与 90s 零 Token Stall 检测。"""
    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        node_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            sw = (
                await ac.post(
                    "/ingest/v1/swarm",
                    headers=node_hdr,
                    json={"title": "Async Wakeup Test", "project": "matrix-monitor"},
                )
            ).json()
            sid = sw["swarm"]["swarm_id"]

            # 创建子频道 #parser 并加入分片组 shard-1, shard-2 以及独立成员 docs
            await ac.post(
                f"/ingest/v1/swarm/{sid}/channels",
                headers=node_hdr,
                json={"op": "create", "channel": "parser", "topic": "AST & lexer"},
            )
            r_shards = await ac.post(
                f"/ingest/v1/swarm/{sid}/members",
                headers=node_hdr,
                json={
                    "name": "shard",
                    "driver": "attach",
                    "channels": ["parser"],
                    "tasks": ["Fix lexer", "Fix AST"],
                    "brief": "Handle parser slice.",
                },
            )
            assert r_shards.status_code == 200
            assert [m["name"] for m in r_shards.json()["members"]] == ["shard-1", "shard-2"]

            await ac.post(
                f"/ingest/v1/swarm/{sid}/members",
                headers=node_hdr,
                json={"name": "docs", "driver": "attach", "brief": "Update docs."},
            )

            # @#main 应被拒绝 (400)
            bad_main = await ac.post(
                f"/ingest/v1/swarm/{sid}/messages",
                headers=node_hdr,
                json={"author": "coordinator", "channel": "main", "text": "@#main status check"},
            )
            assert bad_main.status_code == 400

            cur_head = (await ac.get(f"/ingest/v1/swarm/{sid}", headers=node_hdr)).json()["swarm"]["head_seq"]

            # 启动 shard-2 与 docs 的阻塞 swarm_wait (mentions_only=True)
            wait_shard2 = asyncio.create_task(
                ac.post(
                    f"/ingest/v1/swarm/{sid}/wait",
                    headers=node_hdr,
                    json={"member_name": "shard-2", "since": cur_head, "mentions_only": True, "timeout_sec": 3.0},
                )
            )
            wait_docs = asyncio.create_task(
                ac.post(
                    f"/ingest/v1/swarm/{sid}/wait",
                    headers=node_hdr,
                    json={"member_name": "docs", "since": cur_head, "mentions_only": True, "timeout_sec": 0.35},
                )
            )
            await asyncio.sleep(0.08)

            # 发送 @#parser 跨频道呼叫（应立即唤醒 shard-2，同时包含邮箱 local@matrix.localhost 不误触发 @matrix；docs 不应被唤醒）
            post_res = await ac.post(
                f"/ingest/v1/swarm/{sid}/messages",
                headers=node_hdr,
                json={
                    "author": "coordinator",
                    "channel": "main",
                    "text": "@#parser Is the AST frozen? Contact local@matrix.localhost if needed, see #1",
                },
            )
            assert post_res.status_code == 200
            msg_obj = post_res.json()["message"]
            assert set(msg_obj["mentions"]) == {"shard-1", "shard-2"}
            assert msg_obj["refs"] == [1]

            res_shard2 = (await wait_shard2).json()
            res_docs = (await wait_docs).json()
            assert res_shard2["woke"] is True
            assert res_shard2["trigger_messages"][0]["seq"] == msg_obj["seq"]
            assert res_docs["woke"] is False

            # 验证 90s 零 Token Stall 自动唤醒 Coordinator（且同一 head_seq 不重复刷屏）
            future_now = int(time.time()) + 120
            stats1 = await check_swarms_once(
                app.state.db,
                app.state.ws_manager,
                bus=app.state.swarm_bus,
                lease_lock=app.state.lease_lock,
                now=future_now,
            )
            assert stats1["stalls_triggered"] == 1

            stats2 = await check_swarms_once(
                app.state.db,
                app.state.ws_manager,
                bus=app.state.swarm_bus,
                lease_lock=app.state.lease_lock,
                now=future_now + 100,
            )
            assert stats2["stalls_triggered"] == 0

            board = (await ac.get(f"/ingest/v1/swarm/{sid}/messages?since={cur_head}", headers=node_hdr)).json()
            assert any(m["tag"] == "[stall]" and "coordinator" in m["mentions"] for m in board["messages"])


def test_swarm_daemon_poll_merge_lifecycle_and_websocket(tmp_path: Path) -> None:
    """验证 Phase 2 matrix-swarmd 任务消费、热切模型、切片合入闭环与 WebSocket 实时帧推送。"""
    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        node_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        web_hdr = auth_headers()

        with client.websocket_connect("/api/ws", headers=web_hdr) as ws:
            snap = ws.receive_json()
            assert snap["type"] == "snapshot"

            sw = client.post(
                "/api/v1/swarm",
                headers=web_hdr,
                json={
                    "title": "Daemon Lifecycle",
                    "project": "matrix-monitor",
                    "home_node": "dev-laptop",
                    "repo_root": "/repo/demo",
                },
            ).json()
            sid = sw["swarm"]["swarm_id"]
            ev1 = ws.receive_json()
            assert ev1["type"] == "swarm_event"
            assert ev1["event"] == "swarm_status"

            # 添加 paseo 后台 Worker -> 自动入队 spawn_worker
            client.post(
                f"/api/v1/swarm/{sid}/members",
                headers=web_hdr,
                json={
                    "name": "impl",
                    "role": "author",
                    "driver": "paseo",
                    "provider_model": "codex/gpt-6.3-astra",
                    "workspace_mode": "worktree",
                    "owned_paths": ["src"],
                    "brief": "Build src/feature.py",
                },
            )

            poll1 = client.post(
                "/ingest/v1/swarm/daemon/poll",
                headers=node_hdr,
                json={"timeout_sec": 0.1, "active_members": []},
            ).json()
            assert len(poll1["tasks"]) == 1
            t_spawn = poll1["tasks"][0]
            assert t_spawn["action"] == "spawn_worker"

            # 模拟首次运行遇到配额耗尽上报 -> 自动标记 blocked(quota) 并在黑板报警
            client.post(
                f"/ingest/v1/swarm/daemon/tasks/{t_spawn['task_id']}/result",
                headers=node_hdr,
                json={
                    "status": "failed",
                    "message": "429 usage limit exceeded",
                    "driver_session_id": "paseo_ag_01",
                    "worktree_path": "/repo/demo/.swarm/wt/impl",
                    "branch_name": f"swarm/{sid}/impl",
                    "block_reason": "quota",
                },
            )
            ov = client.get("/api/v1/overview", headers=web_hdr).json()
            assert ov["cluster"]["active_swarms_count"] == 1
            assert ov["cluster"]["blocked_swarm_alerts_count"] == 1

            # Web 驾驶舱一键热切到 claude/claude-opus-5-5@high -> 解除 quota 阻塞并下发 switch_model 任务
            sw_res = client.post(
                f"/api/v1/swarm/{sid}/members/impl/action",
                headers=web_hdr,
                json={"action": "switch_model", "provider_model": "claude/claude-opus-5-5@high"},
            )
            assert sw_res.status_code == 200
            assert sw_res.json()["member"]["provider_model"] == "claude/claude-opus-5-5@high"
            assert sw_res.json()["member"]["block_reason"] is None

            poll2 = client.post(
                "/ingest/v1/swarm/daemon/poll",
                headers=node_hdr,
                json={"timeout_sec": 0.1, "active_members": [{"swarm_id": sid, "member_name": "impl"}]},
            ).json()
            assert any(t["action"] == "switch_model" for t in poll2["tasks"])
            for t in poll2["tasks"]:
                client.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t['task_id']}/result",
                    headers=node_hdr,
                    json={"status": "succeeded", "head_commit": "abc111222", "member_state": "waiting"},
                )

            # Web 点击 Approve & Merge -> 下发 merge_slice -> 成功后广播 [merged]
            m_req = client.post(
                f"/api/v1/swarm/{sid}/members/impl/action",
                headers=web_hdr,
                json={"action": "approve_merge"},
            )
            assert m_req.status_code == 200
            poll3 = client.post(
                "/ingest/v1/swarm/daemon/poll",
                headers=node_hdr,
                json={"timeout_sec": 0.1},
            ).json()
            t_merge = next(t for t in poll3["tasks"] if t["action"] == "merge_slice")
            client.post(
                f"/ingest/v1/swarm/daemon/tasks/{t_merge['task_id']}/result",
                headers=node_hdr,
                json={
                    "status": "succeeded",
                    "message": "Fast-forwarded cleanly",
                    "merged_commit": "9988776655443322",
                },
            )

            final_detail = client.get(f"/api/v1/swarm/{sid}", headers=web_hdr).json()
            impl_mem = next(m for m in final_detail["members"] if m["name"] == "impl")
            assert impl_mem["merged_commit"] == "9988776655443322"
            assert any(m["tag"] == "[merged]" for m in final_detail["messages"])


@pytest.mark.anyio
async def test_swarm_long_loop_byte_budget_single_seq_wait_dedup_and_epoch_compact(tmp_path: Path) -> None:
    """验证百轮长 Loop 三项防上下文爆炸护栏：24KB 字节预算+单楼层展开、冷启动尾窗防漏新+唤醒去重、[epoch] 阶段归档水位线。"""
    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        node_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            sw = (
                await ac.post(
                    "/ingest/v1/swarm",
                    headers=node_hdr,
                    json={"title": "Long Loop Anti-Bloat Test", "project": "matrix-monitor"},
                )
            ).json()
            sid = sw["swarm"]["swarm_id"]

            await ac.post(
                f"/ingest/v1/swarm/{sid}/members",
                headers=node_hdr,
                json={"name": "worker", "driver": "attach", "brief": "Initial loop baseline target."},
            )

            # 1. 连续写入 95 条较长中间讨论帖 + 1 条里程碑帖，验证 limit=20 & max_bytes=6000 时不漏最新楼层且自动折叠旧长帖
            await ac.post(
                f"/ingest/v1/swarm/{sid}/messages",
                headers=node_hdr,
                json={"author": "coordinator", "text": "[checkpoint] Milestone at early floor."},
            )
            heavy_chunk = "X" * 1800
            for idx in range(1, 96):
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/messages",
                    headers=node_hdr,
                    json={"author": "worker", "text": f"Loop iteration {idx}: {heavy_chunk}"},
                )

            budget_res = (
                await ac.get(
                    f"/ingest/v1/swarm/{sid}/messages?since=0&limit=20&max_bytes=6000",
                    headers=node_hdr,
                )
            ).json()
            returned_seqs = [m["seq"] for m in budget_res["messages"]]
            # 必须同时保留 #1 基线、早期 [checkpoint] (#2) 以及最新的 #97 尾帖（绝不“读旧漏新”）
            assert 1 in returned_seqs
            assert 2 in returned_seqs
            assert budget_res["head"] in returned_seqs
            assert budget_res["omitted_count"] > 70
            assert budget_res["budget_truncated_count"] > 0
            total_returned_bytes = sum(len(m["body"].encode("utf-8")) for m in budget_res["messages"])
            assert total_returned_bytes <= 6500

            # 单楼层按需全文展开：read_board(seq=<folded_seq>, full=true) 返回完整未截断原文
            folded_item = next(m for m in budget_res["messages"] if m.get("truncated"))
            full_one = (
                await ac.get(
                    f"/ingest/v1/swarm/{sid}/messages?seq={folded_item['seq']}&full=true",
                    headers=node_hdr,
                )
            ).json()
            assert len(full_one["messages"]) == 1
            assert not full_one["messages"][0].get("truncated")
            assert len(full_one["messages"][0]["body"]) > 1800

            # 2. 验证 swarm_wait 唤醒载荷去重：长 @worker 触发帖只在 messages 保留全文，trigger_messages 自动瘦身
            cur_head = budget_res["head"]
            wait_task = asyncio.create_task(
                ac.post(
                    f"/ingest/v1/swarm/{sid}/wait",
                    headers=node_hdr,
                    json={"member_name": "worker", "since": cur_head, "mentions_only": True, "timeout_sec": 3.0},
                )
            )
            await asyncio.sleep(0.06)
            long_wake_body = "@worker Please inspect this detailed trace:\n" + ("T" * 1500)
            wake_post = (
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/messages",
                    headers=node_hdr,
                    json={"author": "coordinator", "text": long_wake_body},
                )
            ).json()["message"]
            woke_res = (await wait_task).json()
            assert woke_res["woke"] is True
            assert woke_res["trigger_seqs"] == [wake_post["seq"]]
            assert woke_res["trigger_messages"][0]["deduped_in_messages"] is True
            assert len(woke_res["trigger_messages"][0]["body"]) < 300
            assert len(woke_res["messages"][-1]["body"]) > 1500

            # 3. 验证阶段归档水位线 compact_seq：执行 compact 后，since=0 默认只读 #1 + >= compact_seq 的新阶段消息
            comp_res = (
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/compact",
                    headers=node_hdr,
                    json={"summary": "Phase 1 (95 iterations) verified and archived; starting Phase 2."},
                )
            ).json()
            assert comp_res["ok"] is True
            c_seq = comp_res["compact_seq"]
            assert c_seq > 95

            await ac.post(
                f"/ingest/v1/swarm/{sid}/messages",
                headers=node_hdr,
                json={"author": "worker", "text": "Phase 2 step 1 clean start."},
            )
            after_compact = (
                await ac.get(
                    f"/ingest/v1/swarm/{sid}/messages?since=0",
                    headers=node_hdr,
                )
            ).json()
            after_seqs = [m["seq"] for m in after_compact["messages"]]
            assert after_compact["compact_seq"] == c_seq
            assert after_seqs == [1, c_seq, c_seq + 1]


def test_swarm_member_add_batch_and_wake_timeout_overrides_passthrough(tmp_path: Path) -> None:
    """#185-7: 验证 Hub 在单条 add、批量 add、黑板 @mention 唤醒与显式 action=wake 中完整透传并继承三项超时覆盖参数。"""
    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        node_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        client.post(
            "/ingest/v1/swarm/models",
            headers=node_hdr,
            json={
                "replace_all": True,
                "items": [
                    {
                        "provider": "codex",
                        "family": "codex",
                        "driver": "paseo",
                        "default_model": "gpt-6.3-astra@max",
                        "models": ["gpt-6.3-astra@max"],
                        "status": "available",
                    },
                    {
                        "provider": "antigravity",
                        "family": "gemini",
                        "driver": "cli",
                        "default_model": "gemini-4-neon-xhigh",
                        "models": ["gemini-4-neon-xhigh"],
                        "status": "available",
                    },
                ],
            },
        )
        created = client.post(
            "/ingest/v1/swarm",
            headers=node_hdr,
            json={"title": "Timeout Passthrough Swarm", "project": "matrix-monitor", "repo_root": "/tmp/repo"},
        ).json()
        sid = created["swarm"]["swarm_id"]

        # 1) 单条 add 透传 timeout_sec / max_timeout_sec / idle_timeout_sec
        r_single = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "single-v",
                "role": "verifier",
                "driver": "paseo",
                "provider_model": "codex/gpt-6.3-astra@max",
                "brief": "Single add timeout check",
                "timeout_sec": 1800,
                "max_timeout_sec": 3200,
                "idle_timeout_sec": 480,
            },
        )
        assert r_single.status_code == 200, r_single.text

        # 2) 批量 add 透传
        r_batch = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "members": [
                    {
                        "name": "batch-a",
                        "role": "author",
                        "driver": "cli",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "owned_paths": ["sdk/"],
                        "brief": "Batch add timeout check",
                        "timeout_sec": 2400,
                        "idle_timeout_sec": 600,
                    }
                ]
            },
        )
        assert r_batch.status_code == 200, r_batch.text

        pulled = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"wait_sec": 0, "limit": 10},
        ).json()
        tasks_by_member = {t["member_name"]: t for t in pulled["tasks"]}
        assert tasks_by_member["single-v"]["params"]["timeout_sec"] == 1800.0
        assert tasks_by_member["single-v"]["params"]["max_timeout_sec"] == 3200.0
        assert tasks_by_member["single-v"]["params"]["idle_timeout_sec"] == 480.0
        assert tasks_by_member["batch-a"]["params"]["timeout_sec"] == 2400.0
        assert tasks_by_member["batch-a"]["params"]["idle_timeout_sec"] == 600.0

        # 完成 single-v 与 batch-a 首轮任务使其回到 waiting
        t_sv = tasks_by_member["single-v"]
        done_sv = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_sv['task_id']}/result",
            headers=node_hdr,
            json={
                "status": "succeeded",
                "driver": "paseo",
                "driver_session_id": "p_sv_1",
                "member_state": "waiting",
                "last_seen_seq": 3,
            },
        )
        assert done_sv.status_code == 200
        t_ba = tasks_by_member["batch-a"]
        done_ba = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_ba['task_id']}/result",
            headers=node_hdr,
            json={
                "status": "succeeded",
                "driver": "cli",
                "driver_session_id": "cli_ba_1",
                "member_state": "waiting",
                "last_seen_seq": 3,
            },
        )
        assert done_ba.status_code == 200

        # 3) 黑板普通 @mention 自动唤醒自动继承成员已登记的超时参数
        m_post = client.post(
            f"/ingest/v1/swarm/{sid}/messages",
            headers=node_hdr,
            json={"author": "coordinator", "channel": "main", "text": "@batch-a please continue slice"},
        )
        assert m_post.status_code == 200
        pulled_m = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.02, "max_tasks": 10},
        ).json()
        ba_wake = [t for t in pulled_m["tasks"] if t["member_name"] == "batch-a" and t["action"] == "wake_worker"]
        assert len(ba_wake) == 1
        assert ba_wake[0]["params"]["timeout_sec"] == 2400.0
        assert ba_wake[0]["params"]["idle_timeout_sec"] == 600.0

        # 4) 显式 action="wake" 支持覆盖 timeout_sec / idle_timeout_sec（且自动替换旧 max_timeout_sec）
        w_res = client.post(
            f"/ingest/v1/swarm/{sid}/members/single-v/action",
            headers=node_hdr,
            json={
                "action": "wake",
                "prompt": "Quick re-check",
                "timeout_sec": 120,
                "idle_timeout_sec": 45,
            },
        )
        assert w_res.status_code == 200, w_res.text
        pulled_w = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.02, "max_tasks": 10},
        ).json()
        wake_tasks = [t for t in pulled_w["tasks"] if t["member_name"] == "single-v" and t["action"] == "wake_worker"]
        assert len(wake_tasks) == 1
        wp = wake_tasks[0]["params"]
        assert wp["timeout_sec"] == 120.0
        assert wp["idle_timeout_sec"] == 45.0
        assert "max_timeout_sec" not in wp

        # 5) #188-5: rejoin=True 携带 brief（覆盖 paseo 与 attach 两种驱动）绝不触发三元组/四元组解包错误，且透传超时覆盖
        rj_paseo = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "single-v",
                "role": "verifier",
                "driver": "paseo",
                "rejoin": True,
                "brief": "Rejoined paseo verifier with new timeout",
                "timeout_sec": 300,
            },
        )
        assert rj_paseo.status_code == 200, rj_paseo.text

        add_att = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "peer-att",
                "role": "verifier",
                "driver": "attach",
                "agent_kind": "codex",
                "brief": "Initial attach",
            },
        )
        assert add_att.status_code == 200, add_att.text
        rj_att = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "peer-att",
                "role": "verifier",
                "driver": "attach",
                "agent_kind": "codex",
                "rejoin": True,
                "brief": "Rejoined attach peer",
            },
        )
        assert rj_att.status_code == 200, rj_att.text

        # 6) #188-1a: 预填请求分支但 Paseo 创建冲突失败（回执无 worktree_path、无 branch_name）-> 普通 kill(force=False) 绝不把未创建请求分支作为待清目标下发！
        r_conflict_author = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "conflict-a",
                "role": "author",
                "driver": "paseo",
                "provider_model": "codex/gpt-6.3-astra@max",
                "workspace_mode": "worktree",
                "owned_paths": ["web/"],
                "brief": "Should fail before creating branch",
            },
        )
        assert r_conflict_author.status_code == 200, r_conflict_author.text
        pulled_ca = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.02, "max_tasks": 10},
        ).json()
        ca_spawn = next(t for t in pulled_ca["tasks"] if t["member_name"] == "conflict-a" and t["action"] == "spawn_worker")
        fail_ca = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{ca_spawn['task_id']}/result",
            headers=node_hdr,
            json={
                "status": "failed",
                "message": "WORKSPACE_CREATE_FAILED: branch already exists",
                "data": {"executed_driver": "paseo", "pending_cleanup_targets": []},
            },
        )
        assert fail_ca.status_code == 200, fail_ca.text

        kill_ca = client.patch(
            f"/ingest/v1/swarm/{sid}/members/conflict-a",
            headers=node_hdr,
            json={"action": "kill", "force": False},
        )
        assert kill_ca.status_code == 200, kill_ca.text
        pulled_ca_kill = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.02, "max_tasks": 10},
        ).json()
        ca_kill_tasks = [t for t in pulled_ca_kill["tasks"] if t["member_name"] == "conflict-a" and t["action"] == "kill_worker"]
        assert len(ca_kill_tasks) == 1
        assert ca_kill_tasks[0]["params"]["worktree_path"] is None
        assert ca_kill_tasks[0]["params"]["branch_name"] is None
        assert ca_kill_tasks[0]["params"]["pending_cleanup_targets"] == []

        # 7) #191-2: researcher + inherit 请求携带已有 swarm/* 分支并成功执行 -> Hub 成员表与 kill_worker 绝不认领或下发该分支
        r_res_inh = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "res-inh",
                "role": "researcher",
                "driver": "paseo",
                "provider_model": "codex/gpt-6.3-astra@max",
                "workspace_mode": "inherit",
                "branch_name": f"swarm/{sid}/existing-human-branch",
                "brief": "Read-only research in main repo",
            },
        )
        assert r_res_inh.status_code == 200, r_res_inh.text
        assert r_res_inh.json()["members"][0]["branch_name"] is None
        pulled_ri = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.02, "max_tasks": 10},
        ).json()
        ri_spawn = next(t for t in pulled_ri["tasks"] if t["member_name"] == "res-inh" and t["action"] == "spawn_worker")
        ok_ri = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{ri_spawn['task_id']}/result",
            headers=node_hdr,
            json={
                "status": "succeeded",
                "driver": "paseo",
                "driver_session_id": "p_res_inh_hub",
                "worktree_path": "/tmp/repo",
                "member_state": "waiting",
            },
        )
        assert ok_ri.status_code == 200, ok_ri.text
        kill_ri = client.patch(
            f"/ingest/v1/swarm/{sid}/members/res-inh",
            headers=node_hdr,
            json={"action": "kill", "force": False},
        )
        assert kill_ri.status_code == 200, kill_ri.text
        pulled_ri_kill = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.02, "max_tasks": 10},
        ).json()
        ri_kill = next(t for t in pulled_ri_kill["tasks"] if t["member_name"] == "res-inh" and t["action"] == "kill_worker")
        assert ri_kill["params"]["driver_session_id"] == "p_res_inh_hub"
        assert ri_kill["params"]["branch_name"] is None
        assert all(pt.get("branch_name") is None for pt in ri_kill["params"]["pending_cleanup_targets"])

        # 8) #194-2 (升级路径): 模拟升级前 760f332 add + daemon 为 researcher + inherit 写入的主仓/scratch 回执（照抄既有 swarm/* 分支）
        # 交给新版 Hub 执行普通 kill(force=false) -> 必须过滤掉一切 inherit 来源分支与主仓路径，同时完整保留会话与合法 scratch 回收！
        r_upg_main = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "res-upg-main",
                "role": "researcher",
                "driver": "paseo",
                "provider_model": "codex/gpt-6.3-astra@max",
                "workspace_mode": "inherit",
                "brief": "Legacy 760f332 main repo inherit",
            },
        )
        assert r_upg_main.status_code == 200, r_upg_main.text
        r_upg_sc = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "res-upg-sc",
                "role": "researcher",
                "driver": "paseo",
                "provider_model": "codex/gpt-6.3-astra@max",
                "workspace_mode": "inherit",
                "brief": "Legacy 760f332 scratch inherit",
            },
        )
        assert r_upg_sc.status_code == 200, r_upg_sc.text
        pulled_upg = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.02, "max_tasks": 10},
        ).json()
        upg_main_sp = next(t for t in pulled_upg["tasks"] if t["member_name"] == "res-upg-main" and t["action"] == "spawn_worker")
        upg_sc_sp = next(t for t in pulled_upg["tasks"] if t["member_name"] == "res-upg-sc" and t["action"] == "spawn_worker")

        leg_br_main = f"swarm/{sid}/preexisting-human-1"
        leg_br_sc = f"swarm/{sid}/preexisting-human-2"
        leg_sc_path = f"/tmp/matrix-swarm-scratch/{sid}/res-upg-sc-0123456789ab"

        # 直接向 SQLite 注入 760f332 升级前的历史成员表字段与任务 result/progress/pending_cleanup_targets 分支污染记录
        async def _seed_760f332_legacy_rows() -> None:
            db_conn = app.state.db
            await db_conn.execute(
                "UPDATE swarm_members SET branch_name = ?, worktree_path = ? WHERE swarm_id = ? AND name = ?",
                (leg_br_main, "/tmp/repo", sid, "res-upg-main"),
            )
            await db_conn.execute(
                "UPDATE swarm_members SET branch_name = ?, worktree_path = ? WHERE swarm_id = ? AND name = ?",
                (leg_br_sc, leg_sc_path, sid, "res-upg-sc"),
            )
            await db_conn.execute(
                "UPDATE swarm_tasks SET result_json = ? WHERE task_id = ?",
                (
                    json.dumps(
                        {
                            "progress_driver": "paseo",
                            "progress_driver_session_id": "p_760_main",
                            "progress_worktree_path": "/tmp/repo",
                            "progress_branch_name": leg_br_main,
                        }
                    ),
                    upg_main_sp["task_id"],
                ),
            )
            await db_conn.commit()

        asyncio.run(_seed_760f332_legacy_rows())

        # 旧版 760f332 daemon 上报照抄了既有分支的成功回执
        res_760_main = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{upg_main_sp['task_id']}/result",
            headers=node_hdr,
            json={
                "status": "succeeded",
                "driver": "paseo",
                "driver_session_id": "p_760_main",
                "worktree_path": "/tmp/repo",
                "branch_name": leg_br_main,
                "member_state": "waiting",
                "data": {
                    "executed_driver": "paseo",
                    "pending_cleanup_targets": [
                        {
                            "driver": "paseo",
                            "driver_session_id": "p_760_main",
                            "worktree_path": "/tmp/repo",
                            "branch_name": leg_br_main,
                            "repo_root": "/tmp/repo",
                            "origin_task_id": upg_main_sp["task_id"],
                        }
                    ],
                },
            },
        )
        assert res_760_main.status_code == 200, res_760_main.text

        # 同时直接模拟升级前已完成落库的旧 result_json（跳过新版 result 入口过滤，直测 _collect_member_pending_cleanup_targets 历史过滤！）
        async def _seed_already_finalized_760f332_history() -> None:
            db_conn = app.state.db
            await db_conn.execute(
                "UPDATE swarm_members SET state = 'waiting', driver_session_id = ?, worktree_path = ?, branch_name = ? WHERE swarm_id = ? AND name = ?",
                ("p_760_main", "/tmp/repo", leg_br_main, sid, "res-upg-main"),
            )
            await db_conn.execute(
                "UPDATE swarm_tasks SET status = 'succeeded', result_json = ? WHERE task_id = ?",
                (
                    json.dumps(
                        {
                            "driver": "paseo",
                            "driver_session_id": "p_760_main",
                            "worktree_path": "/tmp/repo",
                            "branch_name": leg_br_main,
                            "progress_driver": "paseo",
                            "progress_driver_session_id": "p_760_main",
                            "progress_worktree_path": "/tmp/repo",
                            "progress_branch_name": leg_br_main,
                            "pending_cleanup_targets": [
                                {
                                    "driver": "paseo",
                                    "driver_session_id": "p_760_main",
                                    "worktree_path": "/tmp/repo",
                                    "branch_name": leg_br_main,
                                    "repo_root": "/tmp/repo",
                                    "origin_task_id": upg_main_sp["task_id"],
                                }
                            ],
                        }
                    ),
                    upg_main_sp["task_id"],
                ),
            )
            await db_conn.execute(
                "UPDATE swarm_members SET state = 'waiting', driver_session_id = ?, worktree_path = ?, branch_name = ? WHERE swarm_id = ? AND name = ?",
                ("p_760_sc", leg_sc_path, leg_br_sc, sid, "res-upg-sc"),
            )
            await db_conn.execute(
                "UPDATE swarm_tasks SET status = 'succeeded', result_json = ? WHERE task_id = ?",
                (
                    json.dumps(
                        {
                            "driver": "paseo",
                            "driver_session_id": "p_760_sc",
                            "worktree_path": leg_sc_path,
                            "branch_name": leg_br_sc,
                            "pending_cleanup_targets": [
                                {
                                    "driver": "paseo",
                                    "driver_session_id": "p_760_sc",
                                    "worktree_path": leg_sc_path,
                                    "branch_name": leg_br_sc,
                                    "repo_root": "",
                                    "origin_task_id": upg_sc_sp["task_id"],
                                }
                            ],
                        }
                    ),
                    upg_sc_sp["task_id"],
                ),
            )
            await db_conn.commit()

        asyncio.run(_seed_already_finalized_760f332_history())

        for upg_m in ("res-upg-main", "res-upg-sc"):
            k_upg = client.patch(
                f"/ingest/v1/swarm/{sid}/members/{upg_m}",
                headers=node_hdr,
                json={"action": "kill", "force": False},
            )
            assert k_upg.status_code == 200, k_upg.text

        pulled_upg_kills = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.02, "max_tasks": 10},
        ).json()
        km_main = next(t for t in pulled_upg_kills["tasks"] if t["member_name"] == "res-upg-main" and t["action"] == "kill_worker")
        assert km_main["params"]["driver_session_id"] == "p_760_main"
        assert km_main["params"]["worktree_path"] is None
        assert km_main["params"]["branch_name"] is None
        assert all(
            pt.get("branch_name") is None and pt.get("worktree_path") is None
            for pt in km_main["params"]["pending_cleanup_targets"]
        )

        km_sc = next(t for t in pulled_upg_kills["tasks"] if t["member_name"] == "res-upg-sc" and t["action"] == "kill_worker")
        assert km_sc["params"]["driver_session_id"] == "p_760_sc"
        assert km_sc["params"]["branch_name"] is None
        assert any(
            pt.get("driver_session_id") == "p_760_sc"
            and pt.get("worktree_path") == leg_sc_path
            and pt.get("branch_name") is None
            for pt in km_sc["params"]["pending_cleanup_targets"]
        )


def test_real_sdk_client_and_daemon_against_inmemory_hub_paseo_spawn_and_cross_repo_downgrade(tmp_path: Path) -> None:
    """#197-1 & #197-4: 真实 MatrixSwarmClient + MatrixSwarmDaemon + PaseoWorkerDriver 对接内存 Hub 正向首启（inherit & worktree）及异仓/异驱动未知来源分支保留验证。"""
    import subprocess as _sp
    import sys as _sys
    from unittest import mock as _mock

    matrix_swarm, matrix_swarmd = load_sdk_modules()

    repo_r1 = tmp_path / "e2e_r1"
    repo_r2 = tmp_path / "e2e_r2"
    repo_r1.mkdir()
    repo_r2.mkdir()
    for rp in (repo_r1, repo_r2):
        _sp.run(["git", "init", "-b", "main"], cwd=str(rp), check=True, capture_output=True)
        _sp.run(["git", "config", "user.email", "t@example.com"], cwd=str(rp), check=True, capture_output=True)
        _sp.run(["git", "config", "user.name", "T"], cwd=str(rp), check=True, capture_output=True)
        (rp / "f.py").write_text("x = 1\n", encoding="utf-8")
        _sp.run(["git", "add", "f.py"], cwd=str(rp), check=True, capture_output=True)
        _sp.run(["git", "commit", "-m", "init"], cwd=str(rp), check=True, capture_output=True)

    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    with TestClient(app) as tc:
        tokens = json.loads(cfg.bootstrap_tokens_path.read_text(encoding="utf-8"))
        real_client = matrix_swarm.MatrixSwarmClient(
            hub_url="http://testserver",
            token=tokens["dev-laptop"],
            node_id="dev-laptop",
        )

        # 仅将 HTTP 传输桥接到内存 TestClient，完整走真实 MatrixSwarmClient.get_swarm / report_task_progress / report_task_result 序列化与查询参数！
        def _inmem_request(
            method: str,
            path: str,
            payload: dict | None = None,
            *,
            query: dict | None = None,
            timeout: float | None = None,
        ) -> dict:
            hdrs = {"Authorization": f"Bearer {real_client.token}"}
            clean_q = {k: v for k, v in (query or {}).items() if v is not None}
            resp = tc.request(method.upper(), path, params=clean_q, json=payload, headers=hdrs)
            if resp.status_code >= 400:
                detail = resp.text
                try:
                    detail = resp.json().get("detail", detail)
                except Exception:
                    pass
                raise matrix_swarm.SwarmApiError(resp.status_code, str(detail))
            return resp.json()

        real_client.request = _inmem_request  # type: ignore[method-assign]
        real_client.request(
            "POST",
            "/ingest/v1/swarm/models",
            {
                "replace_all": True,
                "repos": {"matrix-monitor": str(repo_r1)},
                "items": [
                    {
                        "provider": "codex",
                        "family": "codex",
                        "driver": "paseo",
                        "default_model": "gpt-6.3-astra@max",
                        "models": ["gpt-6.3-astra@max"],
                        "status": "available",
                    }
                ],
            },
        )
        sw = real_client.create_swarm(
            title="E2E Real SDK-Hub Paseo",
            project="matrix-monitor",
            repo_root=str(repo_r1),
            home_node="dev-laptop",
        )["swarm"]
        sid = sw["swarm_id"]

        # 1) #197-1: 真实 add -> poll -> MatrixSwarmDaemon.execute_task（真实 PaseoWorkerDriver），inherit 与 worktree 均正常首启成功！
        real_client.add_member(
            sid,
            name="v_e2e_inh",
            role="verifier",
            driver="paseo",
            provider_model="codex/gpt-6.3-astra@max",
            workspace_mode="inherit",
            brief="Verify E2E inherit",
        )
        wt_e2e_dir = tmp_path / "paseo_e2e_worktrees" / matrix_swarmd.compute_paseo_worktree_slug(sid, "a_e2e_wt")
        wt_e2e_dir.parent.mkdir(parents=True)
        br_e2e = f"swarm/{sid}/a_e2e_wt"
        real_client.add_member(
            sid,
            name="a_e2e_wt",
            role="author",
            driver="paseo",
            provider_model="codex/gpt-6.3-astra@max",
            workspace_mode="worktree",
            owned_paths=["f.py"],
            branch_name=br_e2e,
            brief="Author E2E worktree",
        )

        polled = real_client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.02, "max_tasks": 10})["tasks"]
        assert len(polled) == 2

        with _mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            daemon = matrix_swarmd.MatrixSwarmDaemon(real_client)
        daemon._cleanup_state_path = tmp_path / "e2e_ledger.json"

        orig_run = _sp.run
        paseo_runs_seen: list[str] = []

        def _fake_paseo_run(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    title_v = cmd[cmd.index("--title") + 1]
                    paseo_runs_seen.append(title_v)
                    if "--new-workspace" in cmd:
                        _sp.run(["git", "worktree", "add", "-b", br_e2e, str(wt_e2e_dir), "HEAD"], cwd=str(repo_r1), check=True, capture_output=True)
                        out_j = json.dumps({"Id": "p_e2e_wt_1", "Cwd": str(wt_e2e_dir)})
                    else:
                        out_j = json.dumps({"Id": "p_e2e_inh_1", "Cwd": str(repo_r1)})
                    return _sp.CompletedProcess(cmd, 0, stdout=out_j, stderr="")
                if cmd[1] in ("inspect", "wait"):
                    target_sid = cmd[-1]
                    cwd_v = str(wt_e2e_dir) if target_sid == "p_e2e_wt_1" else str(repo_r1)
                    return _sp.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": target_sid, "Cwd": cwd_v, "Status": "idle"}),
                        stderr="",
                    )
                if cmd[1] in ("logs", "delete", "stop"):
                    return _sp.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_run(cmd, *a, **kw)

        with _mock.patch("matrix_swarmd.subprocess.run", side_effect=_fake_paseo_run):
            for t_item in polled:
                daemon.execute_task(t_item)

        assert len(paseo_runs_seen) == 2
        compact_single = real_client.get_swarm(sid, compact=True, member="v_e2e_inh")
        assert compact_single["members"][0]["state"] == "waiting"
        assert "active_task_id" in compact_single["members"][0]
        assert "task_epoch" in compact_single["members"][0]
        full_sw = real_client.get_swarm(sid)
        by_name = {m["name"]: m for m in full_sw["members"]}
        assert by_name["v_e2e_inh"]["state"] == "waiting"
        assert by_name["v_e2e_inh"]["driver_session_id"] == "p_e2e_inh_1"
        assert by_name["a_e2e_wt"]["state"] == "waiting"
        assert by_name["a_e2e_wt"]["driver_session_id"] == "p_e2e_wt_1"

        # 2) #197-4b & #197-4c:
        # (4b) R1 为 inherit 且新会话 cwd_invalid 自删，R2 同 ID 旧记录为独立工作树+分支且带未知 origin_task_id -> Hub 重派 kill 必须同时保留 R2 目录和 R2 分支！
        # (4c) R1 Paseo inherit 与旧 R2 CLI 同 ID -> Hub 绝不跨驱动/跨仓剥离 R2 CLI 的分支！
        real_client.add_member(
            sid,
            name="v_4bc",
            role="verifier",
            driver="paseo",
            provider_model="codex/gpt-6.3-astra@max",
            workspace_mode="inherit",
            brief="Cross-repo 4b/4c",
        )
        t_4bc = real_client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.02, "max_tasks": 10})["tasks"][0]
        r2_iso_wt = str(repo_r2 / ".swarm" / "worktrees" / "old_swm" / "v_4bc")
        r2_iso_br = "swarm/old_swm/v_4bc_iso"
        r2_cli_br = "swarm/old_swm/v_4bc_cli"
        daemon._report_result(
            t_4bc["task_id"],
            status="succeeded",
            message="ok",
            driver="paseo",
            driver_session_id="same_xdrv_id",
            worktree_path=str(repo_r1),
            branch_name="swarm/should_strip_r1",
            member_state="waiting",
            data={
                "executed_driver": "paseo",
                "pending_cleanup_targets": [
                    {
                        "driver": "cli",
                        "driver_session_id": "",
                        "worktree_path": r2_iso_wt,
                        "branch_name": r2_iso_br,
                        "repo_root": str(repo_r2),
                        "origin_task_id": "unknown_foreign_tid_999",
                    },
                    {
                        "driver": "cli",
                        "driver_session_id": "same_xdrv_id",
                        "worktree_path": None,
                        "branch_name": r2_cli_br,
                        "repo_root": str(repo_r2),
                        "origin_task_id": "unknown_foreign_cli_888",
                    },
                ],
            },
        )
        tc.patch(
            f"/ingest/v1/swarm/{sid}/members/v_4bc",
            headers={"Authorization": f"Bearer {real_client.token}"},
            json={"action": "kill", "force": False},
        )
        tk_4bc = real_client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.02, "max_tasks": 10})["tasks"][0]
        pts_4bc = tk_4bc["params"]["pending_cleanup_targets"]
        assert tk_4bc["params"]["branch_name"] is None
        assert any(
            pt.get("repo_root") == str(repo_r2)
            and pt.get("worktree_path") == r2_iso_wt
            and pt.get("branch_name") == r2_iso_br
            for pt in pts_4bc
        )
        assert any(
            pt.get("driver") == "cli"
            and pt.get("driver_session_id") == "same_xdrv_id"
            and pt.get("repo_root") == str(repo_r2)
            and pt.get("branch_name") == r2_cli_br
            for pt in pts_4bc
        )

        # 3) #200-2 (SDK -> Hub -> 新 daemon E2E): 旧 R2 无 workspace_mode，repo_root 为符号链接而 worktree_path 为同一主仓真实路径；
        # R1 (worktree 模式) 同 ID 新会话 cwd_invalid 自删后上报内存 Hub，换新 daemon 执行 kill 绝不向 R2 调 branch -D！
        import os as _os

        r2_sym_link = tmp_path / "e2e_r2_symlink"
        _os.symlink(str(repo_r2), str(r2_sym_link))
        r2_keep_br = "swarm/e2e_r2/precious_sym_br"
        _sp.run(["git", "branch", r2_keep_br, "HEAD"], cwd=str(repo_r2), check=True, capture_output=True)

        real_client.add_member(
            sid,
            name="a_sym_r1",
            role="author",
            driver="paseo",
            provider_model="codex/gpt-6.3-astra@max",
            workspace_mode="worktree",
            owned_paths=["f2.py"],
            brief="Symlink main repo alias test",
        )
        t_sym_sp = real_client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.02, "max_tasks": 10})["tasks"][0]
        daemon._add_persisted_pending_target(
            sid,
            "a_sym_r1",
            {
                "driver": "paseo",
                "driver_session_id": "sid_sym_e2e",
                "worktree_path": str(repo_r2.resolve()),
                "branch_name": r2_keep_br,
                "repo_root": str(r2_sym_link),
                "origin_task_id": "untracked_old_r2_task",
            },
        )

        def _bad_cwd_sym_run(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    return _sp.CompletedProcess(cmd, 0, stdout=json.dumps({"Id": "sid_sym_e2e", "Cwd": "/unregistered/bad/path"}), stderr="")
                if cmd[1] == "delete":
                    return _sp.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_run(cmd, *a, **kw)

        with _mock.patch("matrix_swarmd.subprocess.run", side_effect=_bad_cwd_sym_run):
            daemon.execute_task(t_sym_sp)

        tc.patch(
            f"/ingest/v1/swarm/{sid}/members/a_sym_r1",
            headers={"Authorization": f"Bearer {real_client.token}"},
            json={"action": "kill", "force": False},
        )
        pulled_sym_kills = real_client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.02, "max_tasks": 10})["tasks"]
        with _mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            fresh_daemon = matrix_swarmd.MatrixSwarmDaemon(real_client)
        fresh_daemon._cleanup_state_path = tmp_path / "fresh_e2e_ledger.json"
        for kt in pulled_sym_kills:
            with _mock.patch("matrix_swarmd.subprocess.run", side_effect=_bad_cwd_sym_run):
                fresh_daemon.execute_task(kt)
        assert matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo_r2), r2_keep_br)

        # 4) #203-3 (跨机路径隔离 + 消失路径防 500 E2E):
        # ① 同一路径字符串在 Hub 本机是指向主仓的符号链接，但在远端执行节点是独立登记工作树：Hub 必须保留原始候选，交由节点全新 daemon 执行真正清理！
        hub_view_root = tmp_path / "hub_local_fs"
        node_view_root = tmp_path / "node_local_fs"
        hub_view_root.mkdir()
        node_view_root.mkdir()
        logical_mount = tmp_path / "logical_cluster_mount"

        # 先在节点视图准备真实主仓与独立登记工作树
        node_repo = node_view_root / "proj"
        node_repo.mkdir()
        _sp.run(["git", "init", "-b", "main"], cwd=str(node_repo), check=True, capture_output=True)
        _sp.run(["git", "config", "user.email", "t@example.com"], cwd=str(node_repo), check=True, capture_output=True)
        _sp.run(["git", "config", "user.name", "T"], cwd=str(node_repo), check=True, capture_output=True)
        (node_repo / "x.py").write_text("x = 1\n", encoding="utf-8")
        _sp.run(["git", "add", "x.py"], cwd=str(node_repo), check=True, capture_output=True)
        _sp.run(["git", "commit", "-m", "init"], cwd=str(node_repo), check=True, capture_output=True)

        # Hub 视角：logical_mount 指向 hub_view_root，其中 .swarm/worktrees/xhost_wt 是指向主仓 proj 的符号链接！
        hub_proj = hub_view_root / "proj"
        (hub_proj / ".swarm" / "worktrees").mkdir(parents=True)
        _os.symlink(str(hub_proj), str(hub_proj / ".swarm" / "worktrees" / "xhost_wt"))
        _os.symlink(str(hub_view_root), str(logical_mount))

        logical_repo_str = str(logical_mount / "proj")
        logical_wt_str = str(logical_mount / "proj" / ".swarm" / "worktrees" / "xhost_wt")
        xhost_br = f"swarm/{sid}/a_xhost"
        assert _os.path.samefile(logical_repo_str, logical_wt_str)

        sw_xh = real_client.create_swarm(
            title="Cross-Host Symlink Test",
            project="xhost-p",
            repo_root=logical_repo_str,
            home_node="dev-laptop",
        )
        sid_xh = sw_xh["swarm"]["swarm_id"]
        xhost_br = f"swarm/{sid_xh}/a_xhost"
        real_client.add_member(
            sid_xh,
            name="a_xhost",
            role="author",
            driver="paseo",
            provider_model="codex/gpt-6.3-astra@max",
            workspace_mode="worktree",
            owned_paths=["x.py"],
            brief="Cross-host independent worktree",
        )
        t_xh_sp = real_client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.02, "max_tasks": 10})["tasks"][0]

        # Worker 上报的 worktree_path / branch_name 在 Hub 落账时仍处于 Hub 视角（logical_wt_str 在 Hub 本地 samefile 于 logical_repo_str）
        daemon._report_result(
            t_xh_sp["task_id"],
            status="succeeded",
            message="ok",
            driver="paseo",
            driver_session_id="p_xh_1",
            worktree_path=logical_wt_str,
            branch_name=xhost_br,
            member_state="waiting",
            data={
                "executed_driver": "paseo",
                "pending_cleanup_targets": [
                    {
                        "driver": "paseo",
                        "driver_session_id": "p_xh_1",
                        "worktree_path": logical_wt_str,
                        "branch_name": xhost_br,
                        "repo_root": logical_repo_str,
                        "workspace_mode": "worktree",
                        "origin_task_id": t_xh_sp["task_id"],
                    }
                ],
            },
        )

        # Hub 生成 kill_worker 任务时（仍处于 Hub 视角！），绝不能因 Hub 本地 samefile 剥掉 logical_wt_str 和 xhost_br！
        tc.patch(
            f"/ingest/v1/swarm/{sid_xh}/members/a_xhost",
            headers={"Authorization": f"Bearer {real_client.token}"},
            json={"action": "kill", "force": False},
        )
        tk_xh = real_client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.02, "max_tasks": 10})["tasks"][0]
        assert tk_xh["params"]["worktree_path"] == logical_wt_str
        assert tk_xh["params"]["branch_name"] == xhost_br

        # 切换到远端节点视角：logical_mount 指向 node_view_root，在节点上创建该独立登记工作树并由全新 daemon 执行 kill -> 工作树与分支均被真正清理！
        _os.unlink(str(logical_mount))
        _os.symlink(str(node_view_root), str(logical_mount))
        _sp.run(["git", "worktree", "add", "-b", xhost_br, logical_wt_str, "HEAD"], cwd=logical_repo_str, check=True, capture_output=True)
        assert Path(logical_wt_str).is_dir()
        assert not _os.path.samefile(logical_repo_str, logical_wt_str)

        with _mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            node_fresh_daemon = matrix_swarmd.MatrixSwarmDaemon(real_client)
        node_fresh_daemon._cleanup_state_path = tmp_path / "node_fresh_xh_ledger.json"
        with _mock.patch("matrix_swarmd.subprocess.run", side_effect=_bad_cwd_sym_run):
            node_fresh_daemon.execute_task(tk_xh)
        assert not Path(logical_wt_str).exists()
        assert not matrix_swarmd.GitWorktreeManager.local_branch_exists(logical_repo_str, xhost_br)

        # ② inherit 任务上报 `/result` 时，即便恶意/竞争注入 os.path.samefile 抛 FileNotFoundError，Hub 也绝不访问本地文件系统、绝不抛 500！
        real_client.add_member(
            sid_xh,
            name="v_no500",
            role="verifier",
            driver="paseo",
            provider_model="codex/gpt-6.3-astra@max",
            workspace_mode="inherit",
            brief="Verify Hub result never calls samefile or 500s",
        )
        t_no500 = real_client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.02, "max_tasks": 10})["tasks"][0]
        with _mock.patch("os.path.samefile", side_effect=FileNotFoundError("vanished after exists")):
            resp_no500 = tc.post(
                f"/ingest/v1/swarm/daemon/tasks/{t_no500['task_id']}/result",
                headers={"Authorization": f"Bearer {real_client.token}"},
                json={
                    "status": "succeeded",
                    "message": "ok",
                    "driver": "paseo",
                    "driver_session_id": "p_no500_1",
                    "worktree_path": logical_repo_str,
                    "branch_name": "swarm/should_strip",
                    "member_state": "waiting",
                    "data": {
                        "executed_driver": "paseo",
                        "pending_cleanup_targets": [
                            {
                                "driver": "paseo",
                                "driver_session_id": "p_no500_1",
                                "worktree_path": "/vanished/remote/path",
                                "branch_name": "swarm/old_foreign/br",
                                "repo_root": "/other/remote/repo",
                                "origin_task_id": "foreign_tid_no500",
                            }
                        ],
                    },
                },
            )
        assert resp_no500.status_code == 200
        assert resp_no500.json().get("ok") is True

        # 5) #212-2 (真实 SDK 对接内存 Hub E2E): 首启报失败且无 ID 后，Hub 分别派发 wake_worker 与 switch_model（均无旧 session_id，实际走冷启动 spawn）：
        # 当 paseo run 返回 REQUEST_OUTCOME_UNKNOWN、ls 唯一命中 Status=failed、后续 inspect 返回 idle 时，两者均必须报 failed（进入 blocked 且唤醒游标不从 1 推进到 2）！
        real_client.request(
            "POST",
            "/ingest/v1/swarm/models",
            {
                "replace_all": True,
                "repos": {"matrix-monitor": str(repo_r1)},
                "items": [
                    {
                        "provider": "codex",
                        "family": "codex",
                        "driver": "paseo",
                        "default_model": "gpt-6.3-astra@max",
                        "models": ["gpt-6.3-astra@max", "gpt-6.3-astra@high"],
                        "status": "available",
                    }
                ],
            },
        )
        sw_wm = real_client.create_swarm(
            title="Wake & Switch Model Reconciled Fail",
            project="matrix-monitor",
            repo_root=str(repo_r1),
            home_node="dev-laptop",
        )["swarm"]
        sid_wm = sw_wm["swarm_id"]

        for idx_wm, mode_wm in enumerate(("wake_after_no_id", "switch_model_after_no_id"), start=1):
            mem_wm = f"v_wm_{idx_wm}"
            real_client.add_member(
                sid_wm,
                name=mem_wm,
                role="verifier",
                driver="paseo",
                provider_model="codex/gpt-6.3-astra@max",
                workspace_mode="inherit",
                brief=f"Initial brief {mode_wm}",
            )
            t_init_wm = real_client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.02, "max_tasks": 10})["tasks"][0]
            # 先将首启报失败且无 driver_session_id
            tc.post(
                f"/ingest/v1/swarm/daemon/tasks/{t_init_wm['task_id']}/result",
                headers={"Authorization": f"Bearer {real_client.token}"},
                json={"status": "failed", "message": "initial cold fail", "member_state": "blocked", "block_reason": "error"},
            )
            sw_before = real_client.get_swarm(sid_wm, compact=True, verbose=True, member=mem_wm)
            cur_before = int(sw_before["members"][0].get("last_seen_seq") or 0)

            if mode_wm == "wake_after_no_id":
                real_client.post_message(sid_wm, text=f"@{mem_wm} followup check", author="coordinator", channel="main")
            else:
                tc.patch(
                    f"/ingest/v1/swarm/{sid_wm}/members/{mem_wm}",
                    headers={"Authorization": f"Bearer {real_client.token}"},
                    json={"action": "model", "provider_model": "codex/gpt-6.3-astra@high"},
                )

            t_next_wm = real_client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.02, "max_tasks": 10})["tasks"][0]
            assert t_next_wm["action"] == ("wake_worker" if mode_wm == "wake_after_no_id" else "switch_model")
            nonce_wm: dict[str, str] = {}

            def _unknown_ls_fail_insp_idle(cmd, *a, _m=mem_wm, _ix=idx_wm, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    if cmd[1] == "run":
                        for arg_s in cmd:
                            if isinstance(arg_s, str) and arg_s.startswith("MATRIX_SWARM_SPAWN_NONCE="):
                                nonce_wm["v"] = arg_s.split("=", 1)[1]
                        return _sp.CompletedProcess(cmd, 1, stdout="", stderr="Error: REQUEST_OUTCOME_UNKNOWN")
                    if cmd[1] == "ls":
                        nv = nonce_wm["v"]
                        return _sp.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps(
                                [
                                    {
                                        "AgentId": f"p_wm_fail_{_ix}",
                                        "Title": f"[{sid_wm}] @{_m} [{nv}]",
                                        "Cwd": str(repo_r1),
                                        "Status": "failed",
                                        "Env": {"MATRIX_SWARM_SPAWN_NONCE": nv},
                                    }
                                ]
                            ),
                            stderr="",
                        )
                    if cmd[1] in ("inspect", "wait"):
                        return _sp.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps({"Id": f"p_wm_fail_{_ix}", "Cwd": str(repo_r1), "Status": "idle"}),
                            stderr="",
                        )
                    if cmd[1] == "logs":
                        return _sp.CompletedProcess(cmd, 0, stdout="Error: turn crashed", stderr="")
                return orig_run(cmd, *a, **kw)

            with _mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                wm_daemon = matrix_swarmd.MatrixSwarmDaemon(real_client)
            wm_daemon._cleanup_state_path = tmp_path / f"wm_ledger_{idx_wm}.json"
            with _mock.patch("matrix_swarmd.subprocess.run", side_effect=_unknown_ls_fail_insp_idle), \
                 _mock.patch("matrix_swarmd.find_cli_binary", return_value=None):
                wm_daemon.execute_task(t_next_wm)

            sw_after = real_client.get_swarm(sid_wm, compact=True, verbose=True, member=mem_wm)
            m_after = sw_after["members"][0]
            assert m_after["state"] == "blocked", f"mode={mode_wm} unexpectedly entered {m_after['state']}"
            assert int(m_after.get("last_seen_seq") or 0) == cur_before, f"mode={mode_wm} advanced cursor on failed session"
