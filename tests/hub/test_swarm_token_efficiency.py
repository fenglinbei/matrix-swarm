"""Matrix Swarm Token 效率与唤醒稳定性（P0 + P1）专项单元测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time

from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient

from matrix_swarm.hub.swarm import check_swarms_once
from conftest import auth_headers, create_seeded_test_app as create_app, load_sdk_modules, make_test_settings


def _node_bearer(tokens_file: Path, node_id: str = "dev-laptop") -> dict[str, str]:
    tokens = json.loads(tokens_file.read_text(encoding="utf-8"))
    return {"Authorization": f"Bearer {tokens[node_id]}"}


def test_compact_status_batch_add_and_web_full_compatibility(tmp_path: Path) -> None:
    """验证 P0-2: MCP compact status (<4.5 KiB)、批量 members 派单、按需单成员日志展开，且 Web /api/v1/swarm 保持 100% 全量兼容。"""
    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        node_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        web_hdr = auth_headers()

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
                        "provider": "claude",
                        "family": "claude",
                        "driver": "paseo",
                        "default_model": "claude-opus-5-6@max",
                        "models": ["claude-opus-5-6@max", "claude-opus-5-5@max"],
                        "status": "available",
                    },
                ],
            },
        )

        created = client.post(
            "/ingest/v1/swarm",
            headers=node_hdr,
            json={"title": "P0 Compact Test", "project": "matrix-monitor", "repo_root": "/tmp/repo"},
        ).json()
        sid = created["swarm"]["swarm_id"]

        # 1. 批量 members 派单 + compact_response=True（不回显超长 brief 原文，不重复刷四角色推荐长文）
        long_brief = "Implement slice A cleanly. " * 120
        batch_res = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "compact_response": True,
                "members": [
                    {
                        "name": "api",
                        "role": "author",
                        "driver": "paseo",
                        "owned_paths": ["hub/app/"],
                        "brief": long_brief,
                    },
                    {
                        "name": "verifier",
                        "role": "verifier",
                        "driver": "paseo",
                        "brief": "Audit hub/app changes.",
                    },
                    {
                        "name": "old-worker",
                        "role": "sub-author",
                        "driver": "paseo",
                        "owned_paths": ["sdk/"],
                        "brief": "Old worker to retire.",
                    },
                ],
            },
        )
        assert batch_res.status_code == 200
        bdata = batch_res.json()
        assert len(bdata["members"]) == 3
        assert "posted_briefs" not in bdata
        assert len(bdata["posted_brief_receipts"]) == 3
        assert bdata["posted_brief_receipts"][0]["bytes"] > 2000
        assert "roster_markdown" in bdata

        # 注入 60 行大日志 + 100 个变更文件（含字符串 '-' 容错测试）+ 1 个退役成员
        polled_p0 = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.01},
        ).json()["tasks"]
        api_tid = next(t["task_id"] for t in polled_p0 if t["member_name"] == "api")
        hundred_files = [f"hub/app/mod_{i:03d}.py" for i in range(100)]
        sixty_logs = [f"[Turn log line {i}] " + ("x" * 160) for i in range(60)]
        art_res = client.post(
            f"/ingest/v1/swarm/{sid}/members/api/artifact",
            headers=node_hdr,
            json={
                "task_id": api_tid,
                "head_commit": "abc1234",
                "changed_files": hundred_files,
                "diff_stat": {"insertions": "1200", "deletions": "-"},
                "diff_patch": "diff --git a/hub/app/mod_000.py b/hub/app/mod_000.py\n+ok\n",
                "log_tail": sixty_logs,
                "state": "waiting",
            },
        )
        assert art_res.status_code == 200

        kill_res = client.patch(
            f"/ingest/v1/swarm/{sid}/members/old-worker",
            headers=node_hdr,
            json={"action": "kill", "force": True},
        )
        assert kill_res.status_code == 200

        # 2. MCP 默认紧凑查询 (?compact=true 默认即隐藏 killed 成员)
        compact_resp = client.get(
            f"/ingest/v1/swarm/{sid}?compact=true",
            headers=node_hdr,
        )
        assert compact_resp.status_code == 200
        raw_compact_bytes = len(compact_resp.content)
        cdata = compact_resp.json()
        assert raw_compact_bytes <= 4500, f"Compact status too large: {raw_compact_bytes} bytes"
        assert "messages" not in cdata
        assert "tasks" not in cdata
        assert "available_models" not in cdata
        assert cdata["retired_members_count"] == 1
        c_names = [m["name"] for m in cdata["members"]]
        assert "old-worker" not in c_names
        api_compact = next(m for m in cdata["members"] if m["name"] == "api")
        assert api_compact["log_tail"] == []
        assert api_compact["diff_stat"]["files_count"] == 100
        assert api_compact["diff_stat"]["insertions"] == 1200
        assert api_compact["diff_stat"]["deletions"] == 0
        assert len(api_compact["diff_stat"]["sample_files"]) == 6
        assert api_compact["diff_stat"]["truncated_files"] == 94

        # 3. 单成员紧凑 vs verbose 深查：未传 verbose 时仍保持紧凑，传 verbose=true 时展开完整 60 行 log_tail 与 100 文件
        drill_compact = client.get(
            f"/ingest/v1/swarm/{sid}?compact=true&member=api",
            headers=node_hdr,
        ).json()
        assert drill_compact["members"][0]["log_tail"] == []

        drill = client.get(
            f"/ingest/v1/swarm/{sid}?compact=true&member=api&verbose=true",
            headers=node_hdr,
        ).json()
        assert len(drill["members"]) == 1
        assert len(drill["members"][0]["log_tail"]) == 60
        assert len(drill["members"][0]["diff_stat"]["changed_files"]) == 100

        # 4. Web 驾驶舱接口 (/api/v1/swarm/{sid}) 保持 100% 原始全量结构兼容
        web_full = client.get(f"/api/v1/swarm/{sid}", headers=web_hdr).json()
        assert "messages" in web_full
        assert "tasks" in web_full
        assert "available_models" in web_full
        assert any(m["name"] == "old-worker" for m in web_full["members"])
        web_api_mem = next(m for m in web_full["members"] if m["name"] == "api")
        assert len(web_api_mem["log_tail"]) == 60


def test_warm_handle_reuse_and_transient_error_mention_recovery(tmp_path: Path) -> None:
    """验证 P1-1: 同名热会话复用、`-r2/-v3` 审查后缀自动复用空闲基座热句柄，以及瞬态 error `@mention` 自愈（严守 quota/out_of_scope 拦截）。"""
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
                        "provider": "claude",
                        "family": "claude",
                        "driver": "paseo",
                        "default_model": "claude-opus-5-6@max",
                        "models": ["claude-opus-5-6@max"],
                        "status": "available",
                    },
                ],
            },
        )
        sid = client.post(
            "/ingest/v1/swarm",
            headers=node_hdr,
            json={"title": "Warm Reuse Test", "project": "matrix-monitor", "repo_root": "/tmp/repo"},
        ).json()["swarm"]["swarm_id"]

        # 拉起常驻审查员 arch-astra 并模拟首轮完成进入 waiting（拥有热 driver_session_id）
        add1 = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "arch-astra",
                "role": "verifier",
                "driver": "paseo",
                "brief": "Round 1 architecture review.",
            },
        )
        assert add1.status_code == 200
        poll1 = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.05},
        ).json()
        assert poll1["tasks"][0]["action"] == "spawn_worker"
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{poll1['tasks'][0]['task_id']}/result",
            headers=node_hdr,
            json={
                "status": "succeeded",
                "message": "Round 1 done",
                "driver_session_id": "paseo_warm_astra_1",
                "member_state": "waiting",
            },
        )

        # 1) 主控尝试 add `arch-astra-r2` 冷会话 -> 自动拦截并复用热会话 `@arch-astra`（派发 wake_worker 而非 spawn_worker！）
        add_r2 = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "name": "arch-astra-r2",
                "role": "verifier",
                "driver": "paseo",
                "brief": "Round 2 incremental verification.",
                "compact_response": True,
            },
        )
        assert add_r2.status_code == 200
        r2_mem = add_r2.json()["members"][0]
        assert r2_mem["name"] == "arch-astra"
        assert r2_mem["reused_warm_session"] is True
        assert r2_mem["requested_alias"] == "arch-astra-r2"

        poll2 = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.05},
        ).json()
        assert len(poll2["tasks"]) == 1
        assert poll2["tasks"][0]["action"] == "wake_worker"
        assert poll2["tasks"][0]["member_name"] == "arch-astra"
        assert poll2["tasks"][0]["params"]["driver_session_id"] == "paseo_warm_astra_1"

        # 模拟瞬态失败导致 arch-astra 落入 blocked(error)
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{poll2['tasks'][0]['task_id']}/result",
            headers=node_hdr,
            json={
                "status": "failed",
                "message": "transient error",
                "member_state": "blocked",
                "block_reason": "error",
            },
        )

        # 2) 主控在黑板直接 `@arch-astra` 发帖 -> 自动解除瞬态 error 阻塞并派发 wake_worker！
        post_wake = client.post(
            f"/ingest/v1/swarm/{sid}/messages",
            headers=node_hdr,
            json={"author": "coordinator", "text": "@arch-astra retry V3 incremental check"},
        )
        assert post_wake.status_code == 200
        poll3 = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.05},
        ).json()
        assert len(poll3["tasks"]) == 1
        assert poll3["tasks"][0]["action"] == "wake_worker"
        assert poll3["tasks"][0]["member_name"] == "arch-astra"

        # 3) 若成员因 quota 阻塞，则 `@mention` 与同名热复用均严格保持拦截、绝不绕过配额保护
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{poll3['tasks'][0]['task_id']}/result",
            headers=node_hdr,
            json={
                "status": "failed",
                "message": "quota exhausted",
                "member_state": "blocked",
                "block_reason": "quota",
            },
        )
        client.post(
            f"/ingest/v1/swarm/{sid}/messages",
            headers=node_hdr,
            json={"author": "coordinator", "text": "@arch-astra should NOT wake on quota block"},
        )
        poll4 = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.05},
        ).json()
        assert poll4["tasks"] == []


def test_stall_mention_hygiene_standing_quiescence_and_compaction_advisory(tmp_path: Path) -> None:
    """验证 P1-2: [stall] 不误 `@` 阻塞成员、常驻群总控归档帖静默免刷屏、Worker 过滤 [stall] 及 >=35 楼层自动压缩提醒与尾窗收敛。"""
    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    async def _run() -> None:
        transport = ASGITransport(app=app)
        async with app.router.lifespan_context(app):
            node_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                await ac.post(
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
                            }
                        ],
                    },
                )
                sid = (
                    await ac.post(
                        "/ingest/v1/swarm",
                        headers=node_hdr,
                        json={"title": "Resident Expert Group", "project": "matrix-monitor"},
                    )
                ).json()["swarm"]["swarm_id"]

                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=node_hdr,
                    json={"name": "arch-astra", "role": "verifier", "driver": "paseo", "brief": "Audit"},
                )
                poll = (
                    await ac.post("/ingest/v1/swarm/daemon/poll", headers=node_hdr, json={"timeout_sec": 0.02})
                ).json()
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{poll['tasks'][0]['task_id']}/result",
                    headers=node_hdr,
                    json={"status": "failed", "message": "quota", "member_state": "blocked", "block_reason": "quota"},
                )

                # 1. 有未完结问答时触发 1 条 [stall]，且阻塞成员名使用反引号不含 @（mentions 仅含 coordinator）
                t0 = int(time.time()) + 150
                st1 = await check_swarms_once(
                    app.state.db,
                    app.state.ws_manager,
                    bus=app.state.swarm_bus,
                    lease_lock=app.state.lease_lock,
                    now=t0,
                )
                assert st1["stalls_triggered"] == 1

                coord_board = (await ac.get(f"/ingest/v1/swarm/{sid}/messages?since=0", headers=node_hdr)).json()
                stalls = [m for m in coord_board["messages"] if m["kind"] == "stall"]
                assert len(stalls) == 1
                assert stalls[0]["mentions"] == ["coordinator"]
                assert "`arch-astra`(quota)" in stalls[0]["body"]
                assert "@arch-astra" not in stalls[0]["body"]

                # Worker 视角读取默认完全过滤 [stall] 噪音
                worker_board = (
                    await ac.get(
                        f"/ingest/v1/swarm/{sid}/messages?since=0&member_name=arch-astra",
                        headers=node_hdr,
                    )
                ).json()
                assert not any(m["kind"] == "stall" for m in worker_board["messages"])

                # 2. 常驻工作群由 coordinator 发布无 @ 的阶段归档 [checkpoint] 后进入静默待命态，90s 后不再刷 [stall]
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/messages",
                    headers=node_hdr,
                    json={"author": "coordinator", "text": "[checkpoint] Phase V9 archived, standing by for next task."},
                )
                st_quiet = await check_swarms_once(
                    app.state.db,
                    app.state.ws_manager,
                    bus=app.state.swarm_bus,
                    lease_lock=app.state.lease_lock,
                    now=t0 + 300,
                )
                assert st_quiet["stalls_triggered"] == 0

                # 3. 累计发帖超过 35 条未 compact 时：返回 compaction_recommended=True，且 Worker 冷读取自动收敛闲聊尾窗至 <=25 条
                last_post_resp = {}
                for i in range(40):
                    last_post_resp = (
                        await ac.post(
                            f"/ingest/v1/swarm/{sid}/messages",
                            headers=node_hdr,
                            json={"author": "coordinator", "text": f"Discussion note {i}"},
                        )
                    ).json()
                assert last_post_resp.get("compaction_recommended") is True
                assert int(last_post_resp.get("uncompacted_span") or 0) >= 35

                status_compact = (
                    await ac.get(f"/ingest/v1/swarm/{sid}?compact=true", headers=node_hdr)
                ).json()
                assert status_compact.get("compaction_recommended") is True

                worker_cold = (
                    await ac.get(
                        f"/ingest/v1/swarm/{sid}/messages?since=0&member_name=arch-astra",
                        headers=node_hdr,
                    )
                ).json()
                # 24 条尾窗 + #1 + 少量里程碑帖，远小于全部 42+ 条历史
                assert len(worker_cold["messages"]) <= 28
                assert worker_cold["omitted_count"] > 10

    asyncio.run(_run())


def test_review_v2_guards_atomic_batch_inflight_catchup_and_epoch_fencing(tmp_path: Path) -> None:
    """回归 #75 全部审查发现：热复用严格属性/Opus5.6合规核验、批量原子回滚、在途结果补派 wake、总控代际全接口护栏与 16 成员端到端 <=4500B 预算。"""
    ms, _ = load_sdk_modules()

    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        f_hdr = _node_bearer(cfg.bootstrap_tokens_path, "gpu-box-01")

        for hdr in (j_hdr, f_hdr):
            client.post(
                "/ingest/v1/swarm/models",
                headers=hdr,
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
                            "provider": "claude",
                            "family": "claude",
                            "driver": "paseo",
                            "default_model": "claude-opus-5-6@max",
                            "models": ["claude-opus-5-6@max", "claude-opus-5-5@max"],
                            "status": "available",
                        },
                    ],
                },
            )

        sid = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V2 Hardening", "project": "matrix-monitor", "repo_root": "/tmp/repo"},
        ).json()["swarm"]["swarm_id"]

        # 1) 批量原子预检：第 2 项路径冲突 (409) 或 12000 汉字超限 (413) 或 24 字符分片溢出 (400) 时，第 1 项不留租约/不入库/板头为 0
        bad_batch = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={
                "members": [
                    {
                        "name": "m1",
                        "role": "author",
                        "driver": "paseo",
                        "owned_paths": ["hub/"],
                        "resources": ["custom:dev-laptop:atomic-1"],
                        "brief": "ok",
                    },
                    {
                        "name": "m2",
                        "role": "author",
                        "driver": "paseo",
                        "owned_paths": ["hub/app/"],
                        "brief": "conflict!",
                    },
                ]
            },
        )
        assert bad_batch.status_code == 409
        st_empty = client.get(f"/ingest/v1/swarm/{sid}?compact=true", headers=j_hdr).json()
        assert [m["name"] for m in st_empty["members"]] == ["coordinator"]
        assert st_empty["swarm"]["head_seq"] == 0
        leases_ov = client.get("/ingest/v1/leases/overview", headers=j_hdr).json()
        assert leases_ov["active_leases"] == []

        too_big = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "cjk-big", "role": "verifier", "driver": "paseo", "brief": "汉" * 12000},
        )
        assert too_big.status_code == 413
        assert client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.02}).json()["tasks"] == []

        too_long_shard = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "a" * 24, "role": "researcher", "driver": "paseo", "n": 2, "brief": "x"},
        )
        assert too_long_shard.status_code == 400

        # 2) 热复用严格校验：角色/节点/工作区不符拒绝同名复用；Opus 5.6 遇大模型研究 brief 报 409；waiting+out_of_scope 绝不误唤醒
        client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "opus-vis", "role": "visual-verifier", "driver": "paseo", "provider_model": "claude/claude-opus-5-6@max", "brief": "UI audit"},
        )
        t_vis = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.02}).json()["tasks"][0]
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_vis['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "paseo_opus56", "member_state": "waiting", "last_seen_seq": 1},
        )
        # 同名但角色改为 author -> 409 拒绝将审查员当作者复用
        role_mismatch = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "opus-vis", "role": "author", "driver": "paseo", "owned_paths": ["web/"], "brief": "Edit UI"},
        )
        assert role_mismatch.status_code == 409
        # 同名 Opus 5.6 复用但 brief 涉 RLHF/Scaling Law 大模型研究 -> 409 OPUS56_LLM_RESEARCH_RESTRICTED
        llm_res = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "opus-vis", "role": "visual-verifier", "driver": "paseo", "brief": "Analyze pretraining scaling laws and RLHF"},
        )
        assert llm_res.status_code == 409
        assert llm_res.json()["detail"]["code"] == "OPUS56_LLM_RESEARCH_RESTRICTED"
        # 别名 opus-vis-r2 指定不同节点 gpu-box-01 -> 不错误绑回 dev-laptop，而是正常在 gpu-box-01 新建冷会话
        cross_node_r2 = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "opus-vis-r2", "node_id": "gpu-box-01", "role": "visual-verifier", "driver": "paseo", "brief": "Mac/GpuBox01 check"},
        )
        assert cross_node_r2.status_code == 200
        assert cross_node_r2.json()["members"][0]["name"] == "opus-vis-r2"
        assert cross_node_r2.json()["members"][0]["node_id"] == "gpu-box-01"

        # 3) 在途任务完成时的未读 @mention 原子补派（Item 4b）+ out_of_scope (state=waiting) 严格禁唤醒（Item 3）
        client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "impl", "role": "author", "driver": "paseo", "owned_paths": ["sdk/"], "brief": "Do sdk"},
        )
        t_impl = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.02}).json()["tasks"][0]
        # 任务仍在 running 期间，主控发了一条新 @impl 指令（此时 append_board_message 因 already_queued 不会重复入队）
        m_mid = client.post(
            f"/ingest/v1/swarm/{sid}/messages",
            headers=j_hdr,
            json={"author": "coordinator", "text": "@impl Also mention `[stall]` handling in sdk!"},
        ).json()["message"]
        # 预读 advance_cursor=false 不消费游标
        w_pre = client.get(
            f"/ingest/v1/swarm/{sid}/messages?since=0&member_name=impl&advance_cursor=false",
            headers=j_hdr,
        ).json()
        # 正文含 `[stall]` 的业务指令帖绝不能被误过滤
        assert any(m["seq"] == m_mid["seq"] for m in w_pre["messages"])

        # 当首轮 spawn_worker 上报 succeeded 且 last_seen_seq 仅到 m_mid 之前时，Hub 必须在同事务内自动补派 wake_worker！
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_impl['task_id']}/result",
            headers=j_hdr,
            json={
                "status": "succeeded",
                "driver_session_id": "paseo_impl_1",
                "member_state": "waiting",
                "last_seen_seq": m_mid["seq"] - 1,
            },
        )
        catchup_tasks = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.02}).json()["tasks"]
        assert len(catchup_tasks) == 1
        assert catchup_tasks[0]["action"] == "wake_worker"
        assert catchup_tasks[0]["member_name"] == "impl"
        assert catchup_tasks[0]["params"]["role"] == "author"
        # 按真实 daemon 顺序在 running 任务期间上报越界文件，再由 result 提交 waiting，任何 @impl 或 action="wake" 都不得绕过越界锁！
        client.post(
            f"/ingest/v1/swarm/{sid}/members/impl/artifact",
            headers=j_hdr,
            json={
                "task_id": catchup_tasks[0]["task_id"],
                "changed_files": ["hub/secret_outside.py"],
                "diff_stat": {},
                "diff_patch": "+x",
                "state": "waiting",
            },
        )
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{catchup_tasks[0]['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "member_state": "waiting", "last_seen_seq": m_mid["seq"]},
        )
        wake_blocked = client.post(
            f"/ingest/v1/swarm/{sid}/members/impl/action",
            headers=j_hdr,
            json={"action": "wake", "prompt": "try wake"},
        ).json()
        assert wake_blocked["ok"] is False
        assert wake_blocked["queued_wake"] is False
        assert wake_blocked["blocked_reason"] == "out_of_scope"

        # 4) 总控移交后（epoch=2），旧总控无 epoch 的 add / wake / post_message 一律被 409 COORDINATOR_EPOCH_STALE 拦截
        took = client.post(
            f"/ingest/v1/swarm/{sid}/takeover",
            headers=f_hdr,
            json={"agent_kind": "codex", "force": True, "reason": "test_epoch2"},
        ).json()
        assert took["coordinator_epoch"] == 2
        stale_add = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "rogue", "role": "researcher", "driver": "paseo", "brief": "stale"},
        )
        assert stale_add.status_code == 409
        assert stale_add.json()["detail"]["code"] == "COORDINATOR_EPOCH_STALE"

        stale_wake = client.post(
            f"/ingest/v1/swarm/{sid}/members/opus-vis/action",
            headers=j_hdr,
            json={"action": "wake", "prompt": "stale wake"},
        )
        assert stale_wake.status_code == 409

        # 5) 16 成员端到端 MCP JSON-RPC content[0].text UTF-8 字节预算 <= 4,500 B + coordinator-1 不被 [stall] 前缀误唤醒
        class _AsgiDirectClient(ms.MatrixSwarmClient):
            def request(self, method: str, path: str, *, payload=None, query=None, timeout=30.0):  # type: ignore[override]
                url = path
                if query:
                    qs = "&".join(f"{k}={v}" for k, v in query.items() if v is not None)
                    if qs:
                        url = f"{path}?{qs}"
                r = client.request(method, url, headers=f_hdr, json=payload)
                if r.status_code >= 400:
                    raise ms.SwarmApiError(r.status_code, r.text, detail=r.json().get("detail"))
                return r.json()

        mcp_sess = ms.SwarmMcpSession(_AsgiDirectClient("http://test", "tok", "gpu-box-01"), agent_kind="codex")
        orig_pm, orig_pq = ms.probe_local_models, ms.probe_local_quotas
        ms.probe_local_models = lambda: []
        ms.probe_local_quotas = lambda *a, **kw: []
        try:
            init_rpc = ms.handle_jsonrpc_request(
                mcp_sess,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "init", "title": "Budget16", "repo_root": ""}}},
            )
        finally:
            ms.probe_local_models, ms.probe_local_quotas = orig_pm, orig_pq
        assert init_rpc is not None and not init_rpc["result"]["isError"]
        assert len(init_rpc["result"]["content"][0]["text"].encode("utf-8")) <= 4500

        sixteen_specs = [
            {
                "name": "coordinator-1" if i == 0 else f"res-{i}",
                "role": "researcher",
                "driver": "paseo",
                "workspace_mode": "inherit",
                "brief": f"Research shard {i} " + ("detail " * 30),
            }
            for i in range(16)
        ]
        add16_rpc = ms.handle_jsonrpc_request(
            mcp_sess,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "add", "members": sixteen_specs}}},
        )
        assert add16_rpc is not None and not add16_rpc["result"]["isError"]
        add16_bytes = len(add16_rpc["result"]["content"][0]["text"].encode("utf-8"))
        assert add16_bytes <= 4500, f"16-member MCP add exceeded budget: {add16_bytes} B"

        stat16_rpc = ms.handle_jsonrpc_request(
            mcp_sess,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "status"}}},
        )
        assert stat16_rpc is not None and not stat16_rpc["result"]["isError"]
        stat16_bytes = len(stat16_rpc["result"]["content"][0]["text"].encode("utf-8"))
        assert stat16_bytes <= 4500, f"16-member MCP status exceeded budget: {stat16_bytes} B"

        # 先将前序测试群 sid 归档，再对 sid16 并发发起双巡检验证：仅发 1 条 [stall]，且绝不前缀误唤醒 coordinator-1
        client.patch(
            f"/ingest/v1/swarm/{sid}",
            headers=f_hdr,
            json={"status": "completed", "coordinator_epoch": 2},
        )
        sid16 = mcp_sess.swarm_id
        assert sid16 is not None
        while True:
            p_batch = client.post("/ingest/v1/swarm/daemon/poll", headers=f_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if not p_batch:
                break
            for tk in p_batch:
                client.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tk['task_id']}/result",
                    headers=f_hdr,
                    json={"status": "succeeded", "driver_session_id": f"s_{tk['member_name']}", "member_state": "waiting"},
                )

        async def _concurrent_stalls() -> tuple[dict, dict]:
            t_future = int(time.time()) + 200
            return await asyncio.gather(
                check_swarms_once(app.state.db, app.state.ws_manager, bus=app.state.swarm_bus, lease_lock=app.state.lease_lock, now=t_future),
                check_swarms_once(app.state.db, app.state.ws_manager, bus=app.state.swarm_bus, lease_lock=app.state.lease_lock, now=t_future),
            )

        r_s1, r_s2 = client.portal.call(_concurrent_stalls)
        assert (r_s1["stalls_triggered"] + r_s2["stalls_triggered"]) == 1
        msgs16 = client.get(f"/ingest/v1/swarm/{sid16}/messages?since=0&full=true", headers=f_hdr).json()["messages"]
        stalls16 = [m for m in msgs16 if m["kind"] == "stall"]
        assert len(stalls16) == 1
        assert stalls16[0]["mentions"] == ["coordinator"]
        assert client.post("/ingest/v1/swarm/daemon/poll", headers=f_hdr, json={"timeout_sec": 0.01}).json()["tasks"] == []


def test_review_v3_all_eight_blockers_regression(tmp_path: Path, monkeypatch) -> None:
    """逐项回归 #79 全部 8 个阻断与待修场景（守护进程状态与总控代际解耦、写锁内验代、单事务批次与租约/频道回滚、自发帖不吞未读点名、85帖/20checkpoint钉住基线与触发帖、6路径完整元数据、<=4500B字节分页与单事务stall回滚）。"""
    import subprocess
    import sys
    from unittest import mock

    import matrix_swarm.hub.swarm as swarm_mod

    ms, msd = load_sdk_modules()

    git_repo = tmp_path / "real-repo"
    git_repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(git_repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(git_repo), check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(git_repo), check=True)
    (git_repo / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(git_repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(git_repo), check=True, capture_output=True)

    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    with TestClient(app) as client:
        j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        f_hdr = _node_bearer(cfg.bootstrap_tokens_path, "gpu-box-01")

        for hdr in (j_hdr, f_hdr):
            client.post(
                "/ingest/v1/swarm/models",
                headers=hdr,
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
                            "provider": "claude",
                            "family": "claude",
                            "driver": "paseo",
                            "default_model": "claude-opus-5-6@max",
                            "models": ["claude-opus-5-6@max", "claude-opus-5-5@max"],
                            "status": "available",
                        },
                    ],
                },
            )

        class _NodeClient(ms.MatrixSwarmClient):
            def __init__(self, nid: str, hdr: dict[str, str]) -> None:
                super().__init__("http://test", "tok", nid)
                self._hdr = hdr

            def request(self, method: str, path: str, payload=None, query=None, timeout=30.0):  # type: ignore[override]
                url = path
                if query:
                    qs = "&".join(f"{k}={v}" for k, v in query.items() if v is not None and v != "")
                    if qs:
                        url = f"{path}?{qs}"
                r = client.request(method, url, headers=self._hdr, json=payload)
                if r.status_code >= 400:
                    det = None
                    try:
                        det = r.json().get("detail")
                    except Exception:
                        det = r.text
                    raise ms.SwarmApiError(r.status_code, str(det), detail=det)
                return r.json()

        # ---------- #79-1 & #79-6: E2 移交后真实 Hub + SDK + Daemon + 模拟 Paseo 唤醒/切模型与 6 路径完整元数据 ----------
        sid = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V3 Full Suite", "project": "matrix-monitor", "repo_root": str(git_repo)},
        ).json()["swarm"]["swarm_id"]

        six_paths = ["hub/a", "hub/b", "hub/c", "sdk/d", "sdk/e", "web/f"]
        custom_wt = str(git_repo / ".swarm" / "custom-wt")
        add_six = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={
                "name": "rev-v3",
                "role": "verifier",
                "driver": "paseo",
                "workspace_mode": "inherit",
                "owned_paths": six_paths,
                "worktree_path": str(git_repo),
                "brief": "Initial verify",
            },
        )
        assert add_six.status_code == 200
        t_sp = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.02}).json()["tasks"][0]
        assert t_sp["params"]["worktree_path"] == str(git_repo)
        assert t_sp["params"]["owned_paths"] == six_paths

        # 总控移交至 gpu-box-01 (epoch=2)
        took = client.post(
            f"/ingest/v1/swarm/{sid}/takeover",
            headers=f_hdr,
            json={"agent_kind": "codex", "force": True, "reason": "epoch2_daemon_check"},
        ).json()
        assert took["coordinator_epoch"] == 2

        # 旧总控即使伪造 actor='peer' 调用 PATCH /members 也必须被 409 COORDINATOR_EPOCH_STALE 拦截
        spoof_patch = client.patch(
            f"/ingest/v1/swarm/{sid}/members/rev-v3",
            headers=j_hdr,
            json={"action": "update", "state": "stopped", "actor": "peer"},
        )
        assert spoof_patch.status_code == 409
        assert spoof_patch.json()["detail"]["code"] == "COORDINATOR_EPOCH_STALE"

        # 异节点 gpu-box-01 伪冒上报 dev-laptop 的 running task 进度 -> 403
        cross_prog = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_sp['task_id']}/progress",
            headers=f_hdr,
            json={"state": "working"},
        )
        assert cross_prog.status_code == 403

        # dev-laptop 守护进程在 epoch=2 下执行 spawn 与后续新总控派单的 wake：均 200 成功、Paseo 发送 1 次！
        daemon_j = msd.MatrixSwarmDaemon(_NodeClient("dev-laptop", j_hdr))
        fake_paseo = mock.MagicMock()
        fake_paseo.spawn.return_value = {"driver_session_id": "paseo_e2_1", "worktree_path": str(git_repo)}
        fake_paseo.inspect.return_value = {
            "Id": "paseo_e2_1",
            "Cwd": str(git_repo),
            "Status": "idle",
            "UpdatedAt": "2026-12-23T08:00:00Z",
        }
        fake_paseo.wake.return_value = {"status": "sent", "agent_id": "paseo_e2_1"}
        fake_paseo.wait_until_idle.return_value = "idle"
        fake_paseo.fetch_log_tail.return_value = []
        daemon_j.paseo_driver = fake_paseo

        daemon_j.execute_task(t_sp)
        fake_paseo.spawn.assert_called_once()
        st_after_sp = client.get(f"/ingest/v1/swarm/{sid}?compact=true&member=rev-v3&verbose=true", headers=f_hdr).json()
        assert st_after_sp["members"][0]["state"] == "waiting"
        assert st_after_sp["members"][0]["driver_session_id"] == "paseo_e2_1"
        assert st_after_sp["members"][0]["owned_paths"] == six_paths

        # 新总控 (epoch=2) 发帖唤醒 @rev-v3，守护进程在 epoch=2 下正常完成 wake，发送 1 次
        client.post(
            f"/ingest/v1/swarm/{sid}/messages",
            headers=f_hdr,
            json={"author": "coordinator", "coordinator_epoch": 2, "text": "@rev-v3 check E2 wake"},
        )
        t_wk = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.02}).json()["tasks"][0]
        daemon_j.execute_task(t_wk)
        fake_paseo.wake.assert_called_once()
        st_after_wk = client.get(f"/ingest/v1/swarm/{sid}?compact=true&member=rev-v3&verbose=true", headers=f_hdr).json()
        assert st_after_wk["members"][0]["state"] == "waiting"
        assert st_after_wk["members"][0]["block_reason"] is None

        # switch_model (codex -> claude) 下发全部 6 条 owned_paths 且清空旧会话 ID；用精简参数补查仍保持 6 条且权威清空旧会话
        sw_res = client.patch(
            f"/ingest/v1/swarm/{sid}/members/rev-v3",
            headers=f_hdr,
            json={
                "action": "model",
                "provider_model": "claude/claude-opus-5-5@max",
                "coordinator_epoch": 2,
            },
        )
        assert sw_res.status_code == 200
        t_sw = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.02}).json()["tasks"][0]
        assert t_sw["action"] == "switch_model"
        assert t_sw["params"]["owned_paths"] == six_paths
        assert t_sw["params"]["driver_session_id"] is None
        hydrated_sw = daemon_j._hydrate_member_params(
            sid,
            "rev-v3",
            {"driver": "paseo", "provider_model": "claude/claude-opus-5-5@max", "driver_session_id": "stale_old_id"},
        )
        assert hydrated_sw["owned_paths"] == six_paths
        assert hydrated_sw["driver_session_id"] is None
        assert hydrated_sw["worktree_path"] == str(git_repo)
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_sw['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "paseo_claude_2", "member_state": "waiting"},
        )

        # ---------- #79-2: 持写锁先排移交 (E2->E3)、再排旧代际 add / kill(带租约) / channel，释放后全部 409 且零副作用 ----------
        leased_add = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=f_hdr,
            json={
                "name": "gpu-holder",
                "role": "researcher",
                "driver": "attach",
                "resources": ["custom:dev-laptop:e2-lock"],
                "coordinator_epoch": 2,
            },
        )
        assert leased_add.status_code == 200

        async def _race_epoch_in_write_lock() -> tuple[int, int, int, int]:
            bus = app.state.swarm_bus
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                await bus.write_lock.acquire()
                t_takeover = asyncio.create_task(
                    ac.post(
                        f"/ingest/v1/swarm/{sid}/takeover",
                        headers=j_hdr,
                        json={"agent_kind": "antigravity", "force": True, "reason": "to_e3"},
                    )
                )
                await asyncio.sleep(0.02)
                t_old_add_nobrief = asyncio.create_task(
                    ac.post(
                        f"/ingest/v1/swarm/{sid}/members",
                        headers=f_hdr,
                        json={"name": "ghost-nb", "role": "researcher", "driver": "paseo", "brief": "", "coordinator_epoch": 2},
                    )
                )
                t_old_add_brief = asyncio.create_task(
                    ac.post(
                        f"/ingest/v1/swarm/{sid}/members",
                        headers=f_hdr,
                        json={"name": "ghost-b", "role": "researcher", "driver": "paseo", "brief": "stale", "coordinator_epoch": 2},
                    )
                )
                t_old_kill = asyncio.create_task(
                    ac.patch(
                        f"/ingest/v1/swarm/{sid}/members/gpu-holder",
                        headers=f_hdr,
                        json={"action": "kill", "force": True, "coordinator_epoch": 2},
                    )
                )
                t_old_ch = asyncio.create_task(
                    ac.post(
                        f"/ingest/v1/swarm/{sid}/channels",
                        headers=f_hdr,
                        json={"op": "create", "channel": "ghostch", "coordinator_epoch": 2},
                    )
                )
                await asyncio.sleep(0.03)
                bus.write_lock.release()
                r_tk, r_nb, r_b, r_kl, r_ch = await asyncio.gather(
                    t_takeover, t_old_add_nobrief, t_old_add_brief, t_old_kill, t_old_ch
                )
                assert r_tk.status_code == 200 and r_tk.json()["coordinator_epoch"] == 3
                return r_nb.status_code, r_b.status_code, r_kl.status_code, r_ch.status_code

        c_nb, c_b, c_kl, c_ch = client.portal.call(_race_epoch_in_write_lock)
        assert (c_nb, c_b, c_kl, c_ch) == (409, 409, 409, 409)
        det_e3 = client.get(f"/ingest/v1/swarm/{sid}?compact=true&include_retired=true", headers=j_hdr).json()
        mnames_e3 = {m["name"]: m for m in det_e3["members"]}
        assert "ghost-nb" not in mnames_e3 and "ghost-b" not in mnames_e3
        assert mnames_e3["gpu-holder"]["state"] != "killed"
        assert "ghostch" not in {c["channel"] for c in det_e3["channels"]}
        assert any(
            l["resource_key"] == "custom:dev-laptop:e2-lock" and l["status"] == "active"
            for l in client.get("/ingest/v1/leases/overview", headers=j_hdr).json()["active_leases"]
        )
        assert client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"] == []

        # ---------- #79-3: 单事务批次原子性（已归档频道 / 热复用+租约冲突 / 并发 daemon/poll 不可提前领取） ----------
        sid_b = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V3 Atomic Batch", "project": "matrix-monitor", "repo_root": str(git_repo)},
        ).json()["swarm"]["swarm_id"]
        client.post(f"/ingest/v1/swarm/{sid_b}/channels", headers=j_hdr, json={"op": "create", "channel": "archch"})
        client.post(f"/ingest/v1/swarm/{sid_b}/channels", headers=j_hdr, json={"op": "archive", "channel": "archch"})

        # 外部占用一个冲突租约
        client.post(
            "/ingest/v1/leases/acquire",
            headers=j_hdr,
            json={"resource_key": "custom:dev-laptop:taken", "holder": "external:job", "ttl_sec": 600},
        )
        # 准备一个处于 blocked(error) 的热成员 warm-v
        client.post(
            f"/ingest/v1/swarm/{sid_b}/members",
            headers=j_hdr,
            json={"name": "warm-v", "role": "verifier", "driver": "paseo", "brief": "init warm"},
        )
        tw0 = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{tw0['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "p_warm_v", "member_state": "waiting", "last_seen_seq": 1},
        )
        # 注入 transient error 状态
        client.patch(
            f"/ingest/v1/swarm/{sid_b}/members/warm-v",
            headers=j_hdr,
            json={"action": "update", "state": "blocked", "block_reason": "error"},
        )
        head_before_fail = client.get(f"/ingest/v1/swarm/{sid_b}?compact=true", headers=j_hdr).json()["swarm"]["head_seq"]

        # 3a) 第二项发往已归档频道 -> 409，首项任务不入队、租约不残留、板头不变
        arch_batch = client.post(
            f"/ingest/v1/swarm/{sid_b}/members",
            headers=j_hdr,
            json={
                "members": [
                    {
                        "name": "ok-first",
                        "role": "researcher",
                        "driver": "paseo",
                        "resources": ["custom:dev-laptop:batch-free-1"],
                        "brief": "first brief",
                    },
                    {
                        "name": "bad-arch",
                        "role": "researcher",
                        "driver": "paseo",
                        "channels": ["archch"],
                        "brief": "to archived",
                    },
                ]
            },
        )
        assert arch_batch.status_code == 409
        assert client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"] == []
        assert not any(
            l["resource_key"] == "custom:dev-laptop:batch-free-1"
            for l in client.get("/ingest/v1/leases/overview", headers=j_hdr).json()["active_leases"]
        )

        # 3b) 首项新建+第2项热复用(带新频道 newch)+第3项租约冲突，同时并发跑 daemon/poll -> 409，poll 领到 0 项，warm-v 仍为 blocked(error) 且无 newch！
        async def _concurrent_batch_and_poll() -> tuple[int, list]:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                t_poll = asyncio.create_task(
                    ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.15})
                )
                await asyncio.sleep(0.02)
                r_batch = await ac.post(
                    f"/ingest/v1/swarm/{sid_b}/members",
                    headers=j_hdr,
                    json={
                        "members": [
                            {
                                "name": "item-1",
                                "role": "researcher",
                                "driver": "paseo",
                                "resources": ["custom:dev-laptop:batch-free-2"],
                                "brief": "should rollback",
                            },
                            {
                                "name": "warm-v",
                                "role": "verifier",
                                "driver": "paseo",
                                "channels": ["newch"],
                                "brief": "warm reuse rollback",
                            },
                            {
                                "name": "item-3",
                                "role": "researcher",
                                "driver": "paseo",
                                "resources": ["custom:dev-laptop:taken"],
                                "brief": "conflict",
                            },
                        ]
                    },
                )
                r_poll = await t_poll
                return r_batch.status_code, r_poll.json()["tasks"]

        b_code, claimed_during_fail = client.portal.call(_concurrent_batch_and_poll)
        assert b_code == 409
        assert claimed_during_fail == []
        det_after_fail = client.get(f"/ingest/v1/swarm/{sid_b}?compact=true&member=warm-v&verbose=true", headers=j_hdr).json()
        assert det_after_fail["swarm"]["head_seq"] == head_before_fail
        assert det_after_fail["members"][0]["state"] == "blocked"
        assert det_after_fail["members"][0]["block_reason"] == "error"
        assert det_after_fail["members"][0]["channels"] == ["main"]
        assert "newch" not in {c["channel"] for c in det_after_fail["channels"]}
        assert not any(
            l["resource_key"] == "custom:dev-laptop:batch-free-2"
            for l in client.get("/ingest/v1/leases/overview", headers=j_hdr).json()["active_leases"]
        )

        # ---------- #79-4: 自发帖不吞未读指令 (#2 预读 -> #3 @w -> #4 w自发帖 -> 回执到2补派#3) + 85帖钉住触发帖 + 20 checkpoint钉住 compact_seq ----------
        sid_m = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V3 Cursor & Pinning", "project": "matrix-monitor"},
        ).json()["swarm"]["swarm_id"]
        client.post(
            f"/ingest/v1/swarm/{sid_m}/members",
            headers=j_hdr,
            json={"name": "w1", "role": "researcher", "driver": "paseo", "brief": "task #1"},
        )
        t_w1 = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]
        # #2 背景帖（Worker 预读到 #2）
        client.post(f"/ingest/v1/swarm/{sid_m}/messages", headers=j_hdr, json={"author": "coordinator", "text": "context #2"})
        # 执行期间 #3 新派单到达
        m3 = client.post(
            f"/ingest/v1/swarm/{sid_m}/messages",
            headers=j_hdr,
            json={"author": "coordinator", "text": "@w1 urgent follow-up #3"},
        ).json()["message"]
        assert m3["seq"] == 3
        # Worker 在 #4 发本轮回报，绝不能把自身消费游标推到 4
        m4 = client.post(
            f"/ingest/v1/swarm/{sid_m}/messages",
            headers=j_hdr,
            json={"author": "w1", "text": "@coordinator [done] finished #1..#2"},
        ).json()["message"]
        assert m4["seq"] == 4
        # 任务完成回执仅确认预读到的 last_seen_seq=2 -> Hub 必须识别 #3 未消费并立即补派 wake_worker(trigger_seq=3)！
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_w1['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "p_w1", "member_state": "waiting", "last_seen_seq": 2},
        )
        catchup = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
        assert len(catchup) == 1
        assert catchup[0]["action"] == "wake_worker"
        assert catchup[0]["params"]["trigger_seq"] == 3
        assert catchup[0]["params"]["since_seq"] == 2

        # 触发帖 #3 后追加 83 条普通讨论（板头到 #87，超过默认 limit=80）：Hub 默认读取仍必须钉住 #3！
        for idx in range(83):
            client.post(
                f"/ingest/v1/swarm/{sid_m}/messages",
                headers=j_hdr,
                json={"author": "coordinator", "text": f"discussion {idx}"},
            )
        delta_85 = client.get(
            f"/ingest/v1/swarm/{sid_m}/messages?since=2&member_name=w1&advance_cursor=false",
            headers=j_hdr,
        ).json()
        assert 3 in {m["seq"] for m in delta_85["messages"]}

        # 冷读阶段基线：compact 在某楼层后紧跟 20 条 [checkpoint] + 30 条讨论，冷读 since=0 仍必须保住 #1 与 compact_seq！
        comp_res = client.post(
            f"/ingest/v1/swarm/{sid_m}/compact",
            headers=j_hdr,
            json={"summary": "Phase 2 baseline contract"},
        ).json()
        c_seq = comp_res["compact_seq"]
        for idx in range(20):
            client.post(
                f"/ingest/v1/swarm/{sid_m}/messages",
                headers=j_hdr,
                json={"author": "coordinator", "text": f"[checkpoint] milestone {idx}"},
            )
        for idx in range(30):
            client.post(
                f"/ingest/v1/swarm/{sid_m}/messages",
                headers=j_hdr,
                json={"author": "coordinator", "text": f"post-compact chat {idx}"},
            )
        cold_after_20cp = client.get(
            f"/ingest/v1/swarm/{sid_m}/messages?since=0&member_name=w1&advance_cursor=false",
            headers=j_hdr,
        ).json()
        cold_seqs = {m["seq"] for m in cold_after_20cp["messages"]}
        assert 1 in cold_seqs
        assert c_seq in cold_seqs

        # ---------- #79-7: 16 个带路径 author 的 add + 2 个带 3x160 日志 blocked 成员的 status 严格 <= 4500 B 且可无漏续页 ----------
        monkeypatch.setattr(ms, "probe_local_models", lambda: [])
        monkeypatch.setattr(ms, "probe_local_quotas", lambda *a, **kw: [])
        mcp_s = ms.SwarmMcpSession(_NodeClient("dev-laptop", j_hdr), agent_kind="codex")
        init_out = ms.handle_jsonrpc_request(
            mcp_s,
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "init", "title": "Author16", "repo_root": str(git_repo)}}},
        )
        assert init_out is not None and not init_out["result"]["isError"]
        sid_16a = mcp_s.swarm_id
        assert sid_16a is not None

        authors_16 = [
            {
                "name": f"auth-{i:02d}",
                "role": "author",
                "driver": "paseo",
                "owned_paths": [f"src/module_{i:02d}/service.py"],
                "brief": f"Implement module {i:02d} " + ("spec " * 25),
            }
            for i in range(16)
        ]
        add_16a_rpc = ms.handle_jsonrpc_request(
            mcp_s,
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "add", "members": authors_16}}},
        )
        assert add_16a_rpc is not None and not add_16a_rpc["result"]["isError"]
        add_16a_text = add_16a_rpc["result"]["content"][0]["text"]
        assert len(add_16a_text.encode("utf-8")) <= 4500, f"16-author add too big: {len(add_16a_text.encode('utf-8'))} B"
        add_16a_obj = json.loads(add_16a_text)
        assert add_16a_obj["members_truncated_count"] > 0
        assert isinstance(add_16a_obj["next_member_offset"], int)

        # 从 add 返回的 next_member_offset 直接续页应无缝衔接尚未展示的剩余成员
        rem_from_add = ms.handle_jsonrpc_request(
            mcp_s,
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "swarm", "arguments": {"action": "status", "member_offset": add_16a_obj["next_member_offset"]}},
            },
        )
        assert rem_from_add is not None
        rem_first_obj = json.loads(rem_from_add["result"]["content"][0]["text"])
        assert rem_first_obj["members"][0]["name"] == f"auth-{len(add_16a_obj['members']):02d}"

        # 给两个成员注入 blocked + 3 行 160 字符日志，验证每页 status 均 <= 4500 B 且全分页拼齐全部 17 名活跃成员（coordinator + 16 authors）
        three_160_logs = ["E" * 160 for _ in range(3)]
        polled_16a = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
        tid_by_16a = {t["member_name"]: t["task_id"] for t in polled_16a if t["swarm_id"] == sid_16a}
        for blk_name in ("auth-00", "auth-01"):
            client.post(
                f"/ingest/v1/swarm/{sid_16a}/members/{blk_name}/artifact",
                headers=j_hdr,
                json={
                    "task_id": tid_by_16a[blk_name],
                    "changed_files": [],
                    "diff_stat": {},
                    "diff_patch": "",
                    "log_tail": three_160_logs,
                    "state": "blocked",
                    "block_reason": "error",
                },
            )
            client.post(
                f"/ingest/v1/swarm/daemon/tasks/{tid_by_16a[blk_name]}/result",
                headers=j_hdr,
                json={"status": "failed", "message": "err", "member_state": "blocked", "block_reason": "error"},
            )

        seen_paged: list[str] = []
        offset_cur: int | None = 0
        pages_count = 0
        while offset_cur is not None:
            pages_count += 1
            assert pages_count <= 10
            st_rpc = ms.handle_jsonrpc_request(
                mcp_s,
                {
                    "jsonrpc": "2.0",
                    "id": 20 + pages_count,
                    "method": "tools/call",
                    "params": {"name": "swarm", "arguments": {"action": "status", "member_offset": offset_cur}},
                },
            )
            assert st_rpc is not None and not st_rpc["result"]["isError"]
            st_txt = st_rpc["result"]["content"][0]["text"]
            st_bytes = len(st_txt.encode("utf-8"))
            assert st_bytes <= 4500, f"Paged status exceeded 4500 B: {st_bytes} B on page {pages_count}"
            st_obj = json.loads(st_txt)
            seen_paged.extend(m["name"] for m in st_obj["members"])
            offset_cur = st_obj.get("next_member_offset")
        assert seen_paged == ["coordinator", *[f"auth-{i:02d}" for i in range(16)]]

        # ---------- #79-8: 单事务 stall 检查+发帖+水位：注入发帖失败后自动回滚水位，下一轮同一板头仍能正常触发 ----------
        # 先把前序测试活跃群归档以免干扰计数
        for old_sid, ep_close in ((sid, 3), (sid_b, 1), (sid_m, 1), (sid_16a, 1)):
            client.patch(
                f"/ingest/v1/swarm/{old_sid}",
                headers=j_hdr,
                json={"status": "completed", "coordinator_epoch": ep_close},
            )

        sid_st = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V3 Atomic Stall", "project": "matrix-monitor"},
        ).json()["swarm"]["swarm_id"]
        client.post(
            f"/ingest/v1/swarm/{sid_st}/members",
            headers=j_hdr,
            json={"name": "s-worker", "role": "researcher", "driver": "attach", "brief": "work"},
        )

        orig_append = swarm_mod.append_board_message

        async def _boom_append(*a, **kw):
            raise RuntimeError("injected stall post failure")

        monkeypatch.setattr(swarm_mod, "append_board_message", _boom_append)
        async def _run_check_at(ts_val: int) -> dict:
            return await check_swarms_once(
                app.state.db,
                app.state.ws_manager,
                bus=app.state.swarm_bus,
                lease_lock=app.state.lease_lock,
                now=ts_val,
            )

        t_stall = int(time.time()) + 200
        try:
            client.portal.call(_run_check_at, t_stall)
            raise AssertionError("Expected injected failure")
        except RuntimeError:
            pass
        finally:
            monkeypatch.setattr(swarm_mod, "append_board_message", orig_append)

        # 发帖失败回滚后，last_stall_seq 必须仍为 0，同一板头下一轮巡检必须正常触发 1 条 [stall]！
        sw_after_boom = client.get(f"/ingest/v1/swarm/{sid_st}?compact=true", headers=j_hdr).json()["swarm"]
        assert sw_after_boom["last_stall_seq"] == 0
        retry_st = client.portal.call(_run_check_at, t_stall + 5)
        assert retry_st["stalls_triggered"] == 1


def test_review_v4_cross_module_tx_lock_cancel_zero_cursor_replay_and_folding(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """全量回归 #83 异构复审 6 项深层边界：
    1) 内存 SQLite (:memory:) 跨模块并发 quotas/sync 交错不提前提交、GET 不见脏读、无冲突返回 200、冲突返回 409 全回滚，stall 交错不报 no such savepoint；
    2) 批量 add 取消请求绝不泄漏已获取的成员创建锁；
    3) 空板无 brief 成员从 0 游标起 12 条点名 + 83 条讨论及 12 条点名 + compact 不漏任何未消费点名，且 Hub 强制禁止直接读板推进受管 Worker 游标；
    5) result 接口锁内严格拦截 expired 与非 running 任务，已完成回执幂等无副作用，且任务默认期限提升至 1200s；
    6) 倒序 auth-15..auth-00 与 n=16 的 add -> status 续页 0 漏 0 重，4x230 汉字频道 topic 与单成员 4 条长路径均 <= 4500 B 且可完整展开恢复。
    """
    import sys as _sys

    ms, _ = load_sdk_modules()
    from matrix_swarm.hub import swarm as swarm_mod
    from matrix_swarm.hub.config import Settings

    monkeypatch.setattr(ms, "probe_local_models", lambda: [])
    monkeypatch.setattr(ms, "probe_local_quotas", lambda *a, **kw: [])

    git_repo = tmp_path / "repo_v4"
    git_repo.mkdir()
    mem_settings = Settings(
        data_dir=tmp_path / "mem_data",
        db_path=Path(":memory:"),
        dev_user_email="admin@example.com",
        public_url="http://127.0.0.1:18770",
    )
    app = create_app(mem_settings, enable_background_tasks=False)
    with TestClient(app) as client:
        tokens = json.loads(mem_settings.bootstrap_tokens_path.read_text(encoding="utf-8"))
        j_hdr = {"Authorization": f"Bearer {tokens['dev-laptop']}"}
        f_hdr = {"Authorization": f"Bearer {tokens['gpu-box-01']}"}

        for nid, hdr in (("dev-laptop", j_hdr), ("gpu-box-01", f_hdr)):
            client.post(
                "/ingest/v1/swarm/daemon/poll",
                headers=hdr,
                json={
                    "paseo_ready": True,
                    "local_repos": [str(git_repo)],
                    "daemon_version": "0.5.0",
                    "timeout_sec": 0.01,
                    "catalog": [
                        {
                            "provider": "codex",
                            "family": "codex",
                            "driver": "paseo",
                            "default_model": "gpt-6.3-astra",
                            "models": ["gpt-6.3-astra"],
                            "status": "available",
                        },
                        {
                            "provider": "antigravity",
                            "family": "gemini",
                            "driver": "paseo",
                            "default_model": "gemini-4-neon-xhigh",
                            "models": ["gemini-4-neon-xhigh", "gemini-helium-xhigh"],
                            "status": "available",
                        },
                    ],
                },
            )

        def _NodeClient(nid: str, hdr: dict[str, str]):
            c = ms.MatrixSwarmClient(hub_url="http://testserver", token=tokens[nid], node_id=nid)

            def _req(method: str, path: str, payload=None, query=None, timeout: float = 35.0):
                url = path
                if query:
                    clean_q = {k: v for k, v in query.items() if v is not None}
                    if clean_q:
                        import urllib.parse as _up

                        url = f"{path}?{_up.urlencode(clean_q)}"
                resp = client.request(method, url, headers=hdr, json=payload)
                if resp.status_code >= 400:
                    raise ms.SwarmHttpError(resp.status_code, resp.json().get("detail", resp.text))
                return resp.json()

            c.request = _req  # type: ignore[method-assign]
            return c

        # ---------- #83-1: :memory: ASGI 跨模块并发 quotas/sync 交错与无脏读隔离 ----------
        sid_tx = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V4 Cross-Module TX", "project": "matrix-monitor"},
        ).json()["swarm"]["swarm_id"]
        client.post(
            "/ingest/v1/leases/acquire",
            headers=f_hdr,
            json={
                "resource_key": "custom:dev-laptop:v4-taken",
                "target_node": "dev-laptop",
                "holder": "ext-holder",
                "agent_kind": "cli",
                "project": "other",
                "task": "hold",
                "ttl_sec": 600,
            },
        )

        orig_enqueue = swarm_mod._enqueue_swarm_task

        async def _verify_cross_module_tx() -> None:
            first_enqueued = asyncio.Event()
            release_batch = asyncio.Event()
            pause_once = {"armed": True}

            async def _hooked_enqueue(*args, **kwargs):
                res = await orig_enqueue(*args, **kwargs)
                if pause_once["armed"] and kwargs.get("member_name") in ("tx-m1", "ok-m1"):
                    pause_once["armed"] = False
                    first_enqueued.set()
                    await release_batch.wait()
                return res

            swarm_mod._enqueue_swarm_task = _hooked_enqueue  # type: ignore[assignment]
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as ac:
                    # 1a) 首项入队后挂起 -> GET 看不到脏读首成员 -> 并发 quotas/sync 返回 200 -> 第2项租约冲突 409 全量回滚！
                    t_add_conflict = asyncio.create_task(
                        ac.post(
                            f"/ingest/v1/swarm/{sid_tx}/members",
                            headers=j_hdr,
                            json={
                                "members": [
                                    {
                                        "name": "tx-m1",
                                        "role": "researcher",
                                        "driver": "paseo",
                                        "resources": ["custom:dev-laptop:v4-free-1"],
                                        "brief": "first member",
                                    },
                                    {
                                        "name": "tx-m2",
                                        "role": "researcher",
                                        "driver": "paseo",
                                        "resources": ["custom:dev-laptop:v4-taken"],
                                        "brief": "conflict second",
                                    },
                                ]
                            },
                        )
                    )
                    await first_enqueued.wait()
                    snap_during = (await ac.get(f"/ingest/v1/swarm/{sid_tx}?compact=true", headers=j_hdr)).json()
                    assert [m["name"] for m in snap_during["members"]] == ["coordinator"]

                    t_quota = asyncio.create_task(
                        ac.post(
                            "/ingest/v1/quotas/sync",
                            headers=j_hdr,
                            json={
                                "snapshots": [
                                    {
                                        "provider": "codex",
                                        "account_label": "v4@test",
                                        "plan": "pro",
                                        "state": "ready",
                                        "paseo_ready": True,
                                        "cli_ready": True,
                                        "windows": [{"name": "5h", "remaining_pct": 88.0}],
                                    }
                                ]
                            },
                        )
                    )
                    await asyncio.sleep(0.03)
                    release_batch.set()
                    r_q, r_add = await asyncio.gather(t_quota, t_add_conflict)
                    assert r_q.status_code == 200
                    assert r_add.status_code == 409

                    snap_after = (await ac.get(f"/ingest/v1/swarm/{sid_tx}?compact=true", headers=j_hdr)).json()
                    assert [m["name"] for m in snap_after["members"]] == ["coordinator"]
                    assert snap_after["swarm"]["head_seq"] == 0
                    poll_empty = (
                        await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})
                    ).json()
                    assert poll_empty["tasks"] == []
                    leases_now = (await ac.get("/ingest/v1/leases/overview", headers=j_hdr)).json()["active_leases"]
                    assert not any(l["resource_key"] == "custom:dev-laptop:v4-free-1" for l in leases_now)

                    # 1b) 无冲突对照同样交错 quotas/sync -> 必须正常返回 200 并完整保留两项（绝不报 500 no such savepoint）
                    first_enqueued.clear()
                    release_batch.clear()
                    pause_once["armed"] = True
                    t_add_ok = asyncio.create_task(
                        ac.post(
                            f"/ingest/v1/swarm/{sid_tx}/members",
                            headers=j_hdr,
                            json={
                                "members": [
                                    {"name": "ok-m1", "role": "researcher", "driver": "paseo", "brief": "ok 1"},
                                    {"name": "ok-m2", "role": "researcher", "driver": "paseo", "brief": "ok 2"},
                                ]
                            },
                        )
                    )
                    await first_enqueued.wait()
                    t_quota2 = asyncio.create_task(
                        ac.post(
                            "/ingest/v1/quotas/sync",
                            headers=j_hdr,
                            json={"snapshots": [{"provider": "codex", "account_label": "v4@test", "state": "ready", "windows": [{"name": "5h", "remaining_pct": 87.0}]}]},
                        )
                    )
                    await asyncio.sleep(0.03)
                    release_batch.set()
                    r_q2, r_add_ok = await asyncio.gather(t_quota2, t_add_ok)
                    assert r_q2.status_code == 200
                    assert r_add_ok.status_code == 200
                    snap_ok = (await ac.get(f"/ingest/v1/swarm/{sid_tx}?compact=true", headers=j_hdr)).json()
                    assert [m["name"] for m in snap_ok["members"]] == ["coordinator", "ok-m1", "ok-m2"]

                    # 清空 ok-m1/ok-m2 的 spawn 任务以便测试 1c stall 巡检交错
                    p_drain = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"]
                    for tk in p_drain:
                        await ac.post(
                            f"/ingest/v1/swarm/daemon/tasks/{tk['task_id']}/result",
                            headers=j_hdr,
                            json={"status": "succeeded", "driver_session_id": f"s_{tk['member_name']}", "member_state": "waiting"},
                        )

                    # 1c) check_swarms_once 发帖后与 quotas/sync 交错亦绝不报 no such savepoint
                    orig_append_fn = swarm_mod.append_board_message
                    stall_posted = asyncio.Event()
                    release_stall = asyncio.Event()

                    async def _hooked_append(*a, **kw):
                        msg_out = await orig_append_fn(*a, **kw)
                        if kw.get("kind") == "stall":
                            stall_posted.set()
                            await release_stall.wait()
                        return msg_out

                    swarm_mod.append_board_message = _hooked_append  # type: ignore[assignment]
                    try:
                        t_chk = asyncio.create_task(
                            check_swarms_once(
                                app.state.db,
                                app.state.ws_manager,
                                bus=app.state.swarm_bus,
                                lease_lock=app.state.lease_lock,
                                now=int(time.time()) + 300,
                            )
                        )
                        await stall_posted.wait()
                        t_q3 = asyncio.create_task(
                            ac.post(
                                "/ingest/v1/quotas/sync",
                                headers=j_hdr,
                                json={"snapshots": [{"provider": "codex", "account_label": "v4@test", "state": "ready", "windows": [{"name": "5h", "remaining_pct": 86.0}]}]},
                            )
                        )
                        await asyncio.sleep(0.03)
                        release_stall.set()
                        r_q3, chk_res = await asyncio.gather(t_q3, t_chk)
                        assert r_q3.status_code == 200
                        assert chk_res["stalls_triggered"] == 1
                    finally:
                        swarm_mod.append_board_message = orig_append_fn  # type: ignore[assignment]
            finally:
                swarm_mod._enqueue_swarm_task = orig_enqueue  # type: ignore[assignment]

        client.portal.call(_verify_cross_module_tx)

        # ---------- #83-2: 批量 add 等待第二把成员锁时取消，绝不泄漏首把成员锁 ----------
        async def _verify_lock_release_on_cancel() -> None:
            from types import SimpleNamespace
            from matrix_swarm.hub.models import SwarmMemberAddRequest, SwarmMemberBatchItem

            bus = app.state.swarm_bus
            lk_alpha = bus.get_member_create_lock(sid_tx, "alpha")
            lk_beta = bus.get_member_create_lock(sid_tx, "beta")
            await lk_beta.acquire()
            try:
                fake_req = SimpleNamespace(app=app)
                t_batch = asyncio.create_task(
                    swarm_mod.add_swarm_members_impl(
                        fake_req,  # type: ignore[arg-type]
                        sid_tx,
                        SwarmMemberAddRequest(
                            members=[
                                SwarmMemberBatchItem(name="alpha", role="researcher", driver="attach"),
                                SwarmMemberBatchItem(name="beta", role="researcher", driver="attach"),
                            ]
                        ),
                        caller_node="dev-laptop",
                    )
                )
                for _ in range(50):
                    if lk_alpha.locked():
                        break
                    await asyncio.sleep(0.005)
                assert lk_alpha.locked()
                t_batch.cancel()
                try:
                    await t_batch
                except asyncio.CancelledError:
                    pass
            finally:
                lk_beta.release()
            assert not lk_alpha.locked(), "alpha member create lock leaked after cancellation!"

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                r_alpha = await asyncio.wait_for(
                    ac.post(
                        f"/ingest/v1/swarm/{sid_tx}/members",
                        headers=j_hdr,
                        json={"name": "alpha", "role": "researcher", "driver": "attach"},
                    ),
                    timeout=2.0,
                )
                assert r_alpha.status_code == 200

        client.portal.call(_verify_lock_release_on_cancel)

        # ---------- #83-3: 0 游标无 brief 成员 12 点名 + 83 讨论 & 12 点名 + compact + Hub 锁死受管席位游标 ----------
        sid_z = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V4 Zero Cursor", "project": "matrix-monitor"},
        ).json()["swarm"]["swarm_id"]
        client.post(
            f"/ingest/v1/swarm/{sid_z}/members",
            headers=j_hdr,
            json={"name": "z0", "role": "verifier", "driver": "paseo", "brief": ""},
        )
        t_z0_spawn = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_z0_spawn['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "pz0", "member_state": "waiting", "last_seen_seq": 0},
        )
        for i in range(1, 13):
            client.post(
                f"/ingest/v1/swarm/{sid_z}/messages",
                headers=j_hdr,
                json={"author": "coordinator", "text": f"@z0 task instruction #{i}"},
            )
        for i in range(83):
            client.post(
                f"/ingest/v1/swarm/{sid_z}/messages",
                headers=j_hdr,
                json={"author": "coordinator", "text": f"general discussion {i}"},
            )

        # 直接 SDK / HTTP 默认 advance_cursor=true 读取受管 paseo 成员 -> Hub 必须拒绝推进 z0 的 last_seen_seq！
        direct_read = client.get(
            f"/ingest/v1/swarm/{sid_z}/messages?since=0&member_name=z0",
            headers=j_hdr,
        ).json()
        z0_info = client.get(f"/ingest/v1/swarm/{sid_z}?compact=true&member=z0", headers=j_hdr).json()["members"][0]
        assert z0_info["last_seen_seq"] == 0, "Direct read_board must NOT advance managed worker cursor!"
        assert set(range(1, 13)).issubset({m["seq"] for m in direct_read["messages"]})

        delta_zero = client.get(
            f"/ingest/v1/swarm/{sid_z}/messages?since=0&member_name=z0&mode=delta&advance_cursor=false",
            headers=j_hdr,
        ).json()
        assert set(range(1, 13)).issubset({m["seq"] for m in delta_zero["messages"]})
        t_z0_wake = [
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["swarm_id"] == sid_z and t["member_name"] == "z0"
        ][0]

        # 12 条点名后立即 compact：未消费的 #1..#12 跨阶段全部保留！
        sid_zc = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V4 Zero Cursor Compact", "project": "matrix-monitor"},
        ).json()["swarm"]["swarm_id"]
        client.post(
            f"/ingest/v1/swarm/{sid_zc}/members",
            headers=j_hdr,
            json={"name": "z0c", "role": "verifier", "driver": "paseo", "brief": ""},
        )
        t_zc_sp = [
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["swarm_id"] == sid_zc and t["member_name"] == "z0c"
        ][0]
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_zc_sp['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "pzc", "member_state": "waiting", "last_seen_seq": 0},
        )
        for i in range(1, 13):
            client.post(
                f"/ingest/v1/swarm/{sid_zc}/messages",
                headers=j_hdr,
                json={"author": "coordinator", "text": f"@z0c pre-compact instruction #{i}"},
            )
        client.post(
            f"/ingest/v1/swarm/{sid_zc}/compact",
            headers=j_hdr,
            json={"summary": "Compacted right after 12 mentions"},
        )
        for mode_q in ("delta", "auto", "cold"):
            zc_msgs = client.get(
                f"/ingest/v1/swarm/{sid_zc}/messages?since=0&member_name=z0c&mode={mode_q}&advance_cursor=false",
                headers=j_hdr,
            ).json()["messages"]
            assert set(range(1, 13)).issubset({m["seq"] for m in zc_msgs}), f"mode={mode_q} dropped unread mentions!"

        # ---------- #83-5: 任务期限 1200s、过期拦截与重复回执幂等无副作用 ----------
        polled_v4 = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
        t_zc_wake = [t for t in polled_v4 if t["swarm_id"] == sid_zc and t["member_name"] == "z0c"][0]
        assert t_z0_wake["expires_at"] - t_z0_wake["started_at"] >= 1200

        # 人为把 t_z0_wake 设为已过期：progress 返回 409，迟到 result 同样返回 409 且绝不把 expired 改成 succeeded
        async def _expire_task(tid: str) -> None:
            await app.state.db.execute("UPDATE swarm_tasks SET expires_at = 1 WHERE task_id = ?", (tid,))
            await app.state.db.commit()

        client.portal.call(_expire_task, t_z0_wake["task_id"])
        r_exp_prog = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_z0_wake['task_id']}/progress",
            headers=j_hdr,
            json={"state": "working", "driver_session_id": "pz0"},
        )
        assert r_exp_prog.status_code == 409
        r_exp_res = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_z0_wake['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "pz0", "member_state": "waiting", "last_seen_seq": 95},
        )
        assert r_exp_res.status_code == 409
        z0_after_exp = client.get(f"/ingest/v1/swarm/{sid_z}?compact=true&member=z0", headers=j_hdr).json()["members"][0]
        assert z0_after_exp["last_seen_seq"] == 0

        # 新一轮 working + session_new 进行中时，重放上一轮相同 succeeded 回执 -> 幂等无副作用！
        r_t1_ok = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_zc_wake['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "sess_old", "member_state": "waiting", "last_seen_seq": 13},
        )
        assert r_t1_ok.status_code == 200

        client.post(f"/ingest/v1/swarm/{sid_zc}/messages", headers=j_hdr, json={"author": "coordinator", "text": "@z0c turn 2"})
        t_zc_turn2 = [
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["swarm_id"] == sid_zc and t["member_name"] == "z0c"
        ][0]
        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_zc_turn2['task_id']}/progress",
            headers=j_hdr,
            json={"state": "working", "driver_session_id": "sess_new"},
        ).status_code == 200

        replay = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_zc_wake['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "sess_old", "member_state": "waiting", "last_seen_seq": 13},
        )
        assert replay.status_code == 200
        assert replay.json().get("idempotent_replay") is True
        z0c_live = client.get(f"/ingest/v1/swarm/{sid_zc}?compact=true&member=z0c&verbose=true", headers=j_hdr).json()["members"][0]
        assert z0c_live["state"] == "working"
        assert z0c_live["driver_session_id"] == "sess_new"
        # 冲突终态重放 (succeeded 任务重放 failed) -> 409
        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_zc_wake['task_id']}/result",
            headers=j_hdr,
            json={"status": "failed", "message": "conflict"},
        ).status_code == 409

        # ---------- #83-6: 倒序 auth-15..00 & n=16 续页稳定顺序 + 4x230 汉字频道 + 单成员 4 长路径 <= 4500 B ----------
        mcp_rev = ms.SwarmMcpSession(_NodeClient("dev-laptop", j_hdr), agent_kind="codex")
        ms.handle_jsonrpc_request(
            mcp_rev,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "init", "title": "RevOrder", "repo_root": str(git_repo)}}},
        )
        rev_items = [
            {"name": f"auth-{i:02d}", "role": "author", "driver": "paseo", "owned_paths": [f"pkg/m_{i:02d}.py"], "brief": f"work {i}"}
            for i in range(15, -1, -1)
        ]
        r_rev_add = ms.handle_jsonrpc_request(
            mcp_rev,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "add", "members": rev_items}}},
        )
        assert r_rev_add is not None
        rev_add_txt = r_rev_add["result"]["content"][0]["text"]
        assert len(rev_add_txt.encode("utf-8")) <= 4500
        rev_add_obj = json.loads(rev_add_txt)
        collected_rev = [m["name"] for m in rev_add_obj["members"]]
        next_off = rev_add_obj.get("next_member_offset")
        while next_off is not None:
            r_page = ms.handle_jsonrpc_request(
                mcp_rev,
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "status", "member_offset": next_off}}},
            )
            assert r_page is not None
            p_txt = r_page["result"]["content"][0]["text"]
            assert len(p_txt.encode("utf-8")) <= 4500
            p_obj = json.loads(p_txt)
            collected_rev.extend(m["name"] for m in p_obj["members"])
            next_off = p_obj.get("next_member_offset")
        assert collected_rev == [f"auth-{i:02d}" for i in range(15, -1, -1)]

        # n=16 普通分片同样 0 重 0 漏
        mcp_n16 = ms.SwarmMcpSession(_NodeClient("dev-laptop", j_hdr), agent_kind="codex")
        ms.handle_jsonrpc_request(
            mcp_n16,
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "init", "title": "Shard16", "repo_root": str(git_repo)}}},
        )
        r_n16_add = ms.handle_jsonrpc_request(
            mcp_n16,
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "add", "name": "sh", "role": "researcher", "n": 16, "brief": "analyze"}}},
        )
        assert r_n16_add is not None
        n16_txt = r_n16_add["result"]["content"][0]["text"]
        assert len(n16_txt.encode("utf-8")) <= 4500
        n16_obj = json.loads(n16_txt)
        collected_n16 = [m["name"] for m in n16_obj["members"]]
        next_off_16 = n16_obj.get("next_member_offset")
        while next_off_16 is not None:
            rp16 = ms.handle_jsonrpc_request(
                mcp_n16,
                {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "status", "member_offset": next_off_16}}},
            )
            assert rp16 is not None
            p16_txt = rp16["result"]["content"][0]["text"]
            assert len(p16_txt.encode("utf-8")) <= 4500
            p16_obj = json.loads(p16_txt)
            collected_n16.extend(m["name"] for m in p16_obj["members"])
            next_off_16 = p16_obj.get("next_member_offset")
        assert collected_n16 == [f"sh-{i}" for i in range(1, 17)]

        # 4 个频道各带 230 汉字 topic + 单成员 4 条超长路径：add 与 status 均严格 <= 4500 B 且可无损展开
        mcp_big = ms.SwarmMcpSession(_NodeClient("dev-laptop", j_hdr), agent_kind="codex")
        ms.handle_jsonrpc_request(
            mcp_big,
            {"jsonrpc": "2.0", "id": 20, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "init", "title": "BigFields", "repo_root": str(git_repo)}}},
        )
        cjk_topic = "深" * 230
        for ch_idx in range(1, 5):
            ms.handle_jsonrpc_request(
                mcp_big,
                {"jsonrpc": "2.0", "id": 20 + ch_idx, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "channel", "op": "create", "channel": f"ch{ch_idx}", "topic": cjk_topic}}},
            )
        four_long_paths = [
            f"packages/extremely_deep_microservice_domain_{idx}/" + ("subpkg_segment_" * 14) + f"handler_{idx}.py"
            for idx in range(4)
        ]
        r_big_add = ms.handle_jsonrpc_request(
            mcp_big,
            {"jsonrpc": "2.0", "id": 30, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "add", "name": "longpath-dev", "role": "author", "owned_paths": four_long_paths, "brief": "build long paths"}}},
        )
        assert r_big_add is not None
        big_add_txt = r_big_add["result"]["content"][0]["text"]
        assert len(big_add_txt.encode("utf-8")) <= 4500, f"Single long-path add exceeded 4500 B: {len(big_add_txt.encode('utf-8'))}"

        r_big_st = ms.handle_jsonrpc_request(
            mcp_big,
            {"jsonrpc": "2.0", "id": 31, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "status"}}},
        )
        assert r_big_st is not None
        big_st_txt = r_big_st["result"]["content"][0]["text"]
        assert len(big_st_txt.encode("utf-8")) <= 4500, f"4x230-CJK topic + long-path status exceeded 4500 B: {len(big_st_txt.encode('utf-8'))}"

        # 可恢复性校验：channel list 拿回完整 230 汉字 topic；status(name=..., verbose=true) 拿回完整 4 条长路径
        ch_list_rpc = ms.handle_jsonrpc_request(
            mcp_big,
            {"jsonrpc": "2.0", "id": 32, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "channel", "op": "list"}}},
        )
        assert ch_list_rpc is not None
        ch_map = {c["channel"]: c["topic"] for c in json.loads(ch_list_rpc["result"]["content"][0]["text"])["channels"]}
        assert ch_map["ch1"] == cjk_topic
        mem_full_rpc = ms.handle_jsonrpc_request(
            mcp_big,
            {"jsonrpc": "2.0", "id": 33, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "status", "name": "longpath-dev", "verbose": True}}},
        )
        assert mem_full_rpc is not None
        mem_full_obj = json.loads(mem_full_rpc["result"]["content"][0]["text"])
        assert mem_full_obj["members"][0]["owned_paths"] == four_long_paths


def test_review_v5_bidirectional_task_fencing_expiry_wait_memory_and_budget(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """全量回归 #87 异构复审 6 项上线阻断与边界：
    1) 席位级递增任务代际 (active_task_id / task_epoch / task_seq)：spawning 期间切换 Codex->Claude，双向乱序回报与旧任务 quota 均不污染新席位与新 Provider；
    2) 锁内重采样当前时间：过期前排队等锁、过期后获锁的 progress / artifact / result 全部返回 409，且真实 daemon 顺序 push_artifact -> result 绝不提前把 working 改为 waiting；
    4) 纯只读沙盒 :memory: + gettempdir 抛 FileNotFoundError 回退：频道事务挂起期间并发 /leases/acquire 返回 200，两者提交后租约与频道均完整保留不丢失；
    5) 直接调用 /wait 读取受管 paseo/cli 席位绝不提前推进 last_seen_seq 或篡改执行态，同时完整保留 attach 交互行为；
    6) 200 字标题 + 128 字项目 + 488 字多段中文仓路径的 MCP init / status 严格 <= 4500 B，60 条 140 汉字未读点名在 cold 8192 与 delta 24576 下严格守住正文预算且不丢任何指令楼层。
    """
    import sys as _sys

    ms, _ = load_sdk_modules()
    from matrix_swarm.hub import db as db_mod
    from matrix_swarm.hub import swarm as swarm_mod
    from matrix_swarm.hub.config import Settings

    monkeypatch.setattr(ms, "probe_local_models", lambda: [])
    monkeypatch.setattr(ms, "probe_local_quotas", lambda *a, **kw: [])

    # 强制走纯只读沙盒回退路径：模拟 /dev/shm 不可写且 tempfile.gettempdir() 直接抛 FileNotFoundError
    orig_isdir = db_mod.os.path.isdir
    monkeypatch.setattr(
        db_mod.os.path,
        "isdir",
        lambda p: False if str(p) == "/dev/shm" else orig_isdir(p),
    )

    def _boom_tempdir() -> str:
        raise FileNotFoundError("No usable temporary directory found")

    monkeypatch.setattr(db_mod.tempfile, "gettempdir", _boom_tempdir)

    git_repo = tmp_path / "repo_v5"
    git_repo.mkdir()
    mem_settings = Settings(
        data_dir=tmp_path / "mem_v5",
        db_path=Path(":memory:"),
        dev_user_email="admin@example.com",
        public_url="http://127.0.0.1:18770",
    )
    app = create_app(mem_settings, enable_background_tasks=False)
    with TestClient(app) as client:
        tokens = json.loads(mem_settings.bootstrap_tokens_path.read_text(encoding="utf-8"))
        j_hdr = {"Authorization": f"Bearer {tokens['dev-laptop']}"}

        client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=j_hdr,
            json={
                "paseo_ready": True,
                "local_repos": [str(git_repo)],
                "daemon_version": "0.6.0",
                "timeout_sec": 0.01,
                "catalog": [
                    {
                        "provider": "codex",
                        "family": "codex",
                        "driver": "paseo",
                        "default_model": "gpt-6.3-astra",
                        "models": ["gpt-6.3-astra"],
                        "status": "available",
                    },
                    {
                        "provider": "claude",
                        "family": "claude",
                        "driver": "paseo",
                        "default_model": "claude-opus-5-6",
                        "models": ["claude-opus-5-6", "claude-opus-5-5"],
                        "status": "available",
                    },
                ],
            },
        )

        # ---------- #87-1: 双向乱序 spawn (Codex) + switch_model (Claude) 归属与配额隔离 ----------
        sid_f = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V5 Task Fencing", "project": "matrix-monitor"},
        ).json()["swarm"]["swarm_id"]

        # 序 A：spawning 时先领走 spawn，再切模型 Codex -> Claude 并领走 switch；switch 先成功，旧 spawn 后成功 -> 必须保住 Claude 会话！
        client.post(
            f"/ingest/v1/swarm/{sid_f}/members",
            headers=j_hdr,
            json={"name": "ord-a", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "audit A"},
        )
        t_spawn_a = next(
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["member_name"] == "ord-a" and t["action"] == "spawn_worker"
        )
        r_sw_a = client.patch(
            f"/ingest/v1/swarm/{sid_f}/members/ord-a",
            headers=j_hdr,
            json={"action": "model", "provider_model": "claude/claude-opus-5-6@max"},
        )
        assert r_sw_a.status_code == 200
        t_switch_a = next(
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["member_name"] == "ord-a" and t["action"] == "switch_model"
        )

        # 旧任务的 progress 与 push_artifact 均必须被 409 TASK_SUPERSEDED 拒绝
        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_spawn_a['task_id']}/progress",
            headers=j_hdr,
            json={"state": "working", "driver_session_id": "codex_old_sess"},
        ).status_code == 409
        assert client.post(
            f"/ingest/v1/swarm/{sid_f}/members/ord-a/artifact",
            headers=j_hdr,
            json={"task_id": t_spawn_a["task_id"], "changed_files": [], "diff_stat": {}, "diff_patch": "", "log_tail": ["old"]},
        ).status_code == 409

        # 新任务 switch 先成功
        res_new_first = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_switch_a['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "claude_new_sess", "member_state": "waiting"},
        )
        assert res_new_first.status_code == 200
        assert not res_new_first.json().get("superseded_member_state")

        # 旧任务 spawn 后回报（甚至带旧 Codex 会话 ID）-> superseded_member_state=True，绝不覆盖 Claude 会话！
        res_old_second = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_spawn_a['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "codex_old_sess", "member_state": "waiting"},
        )
        assert res_old_second.status_code == 200
        assert res_old_second.json().get("superseded_member_state") is True
        mem_a = client.get(f"/ingest/v1/swarm/{sid_f}?compact=true&member=ord-a&verbose=true", headers=j_hdr).json()["members"][0]
        assert mem_a["provider_model"].startswith("claude/claude-opus-5-6")
        assert mem_a["driver_session_id"] == "claude_new_sess"

        # 序 B：先领走旧 spawn，再切模型 Codex -> Claude 领走 switch；旧任务先报 failed(block_reason='quota')，新任务随后成功 -> Claude 绝不能被误标 quota_exhausted！
        client.post(
            f"/ingest/v1/swarm/{sid_f}/members",
            headers=j_hdr,
            json={"name": "ord-b", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "audit B"},
        )
        t_spawn_b = next(
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["member_name"] == "ord-b" and t["action"] == "spawn_worker"
        )
        assert client.patch(
            f"/ingest/v1/swarm/{sid_f}/members/ord-b",
            headers=j_hdr,
            json={"action": "model", "provider_model": "claude/claude-opus-5-6@max"},
        ).status_code == 200
        t_switch_b = next(
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["member_name"] == "ord-b" and t["action"] == "switch_model"
        )

        res_old_quota = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_spawn_b['task_id']}/result",
            headers=j_hdr,
            json={"status": "failed", "message": "codex quota hit", "member_state": "blocked", "block_reason": "quota"},
        )
        assert res_old_quota.status_code == 200
        assert res_old_quota.json().get("superseded_member_state") is True

        cat_models = client.get("/ingest/v1/swarm/models?node_id=dev-laptop", headers=j_hdr).json()["models"]
        claude_cat = next(c for c in cat_models if c["provider"] == "claude" and c["driver"] == "paseo")
        assert claude_cat["status"] == "available", "Stale Codex task quota failure must NOT mark Claude quota_exhausted!"

        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_switch_b['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "claude_b_sess", "member_state": "waiting"},
        ).status_code == 200
        mem_b = client.get(f"/ingest/v1/swarm/{sid_f}?compact=true&member=ord-b&verbose=true", headers=j_hdr).json()["members"][0]
        assert mem_b["state"] == "waiting"
        assert mem_b["block_reason"] is None
        assert mem_b["driver_session_id"] == "claude_b_sess"

        # ---------- #87-2: 过期前 1s 排队等锁、过期后 1s 获锁 + push_artifact 先于 result 不改终态 ----------
        client.post(
            f"/ingest/v1/swarm/{sid_f}/members",
            headers=j_hdr,
            json={"name": "exp-w", "role": "verifier", "driver": "paseo", "brief": "check lock time"},
        )
        t_exp = next(
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["member_name"] == "exp-w"
        )
        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_exp['task_id']}/progress",
            headers=j_hdr,
            json={"state": "working", "driver_session_id": "sess_exp", "worktree_path": "/good/path"},
        ).status_code == 200

        # 运行中有效任务的 push_artifact 即使传了 state='waiting'，也必须保持 working，由 result 统一提交终态
        assert client.post(
            f"/ingest/v1/swarm/{sid_f}/members/exp-w/artifact",
            headers=j_hdr,
            json={"task_id": t_exp["task_id"], "worktree_path": "/good/path", "changed_files": [], "diff_stat": {}, "diff_patch": "", "log_tail": ["ok-log"], "state": "waiting"},
        ).status_code == 200
        assert client.get(f"/ingest/v1/swarm/{sid_f}?compact=true&member=exp-w", headers=j_hdr).json()["members"][0]["state"] == "working"

        async def _verify_lock_wait_expiry() -> None:
            exp_deadline = 2_000_000_000
            await app.state.db.execute("UPDATE swarm_tasks SET expires_at = ? WHERE task_id = ?", (exp_deadline, t_exp["task_id"]))
            await app.state.db.commit()

            fake_clock = {"now": exp_deadline - 1}
            monkeypatch.setattr(swarm_mod.time, "time", lambda: float(fake_clock["now"]))

            wlock = app.state.swarm_bus.write_lock
            await wlock.acquire()
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as ac:
                # 过期前 1s 发起 progress 并排队等写锁
                t_prog_late = asyncio.create_task(
                    ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_exp['task_id']}/progress",
                        headers=j_hdr,
                        json={"state": "working", "driver_session_id": "sess_exp"},
                    )
                )
                await asyncio.sleep(0.02)
                # 获锁时刻已过期限 1s！
                fake_clock["now"] = exp_deadline + 1
                wlock.release()
                r_prog_late = await t_prog_late
                assert r_prog_late.status_code == 409

                # 重置为 running 再测过期前 1s 排队等锁的 push_artifact + result
                await app.state.db.execute("UPDATE swarm_tasks SET status = 'running', finished_at = NULL, expires_at = ? WHERE task_id = ?", (exp_deadline, t_exp["task_id"]))
                await app.state.db.commit()
                fake_clock["now"] = exp_deadline - 1
                await wlock.acquire()
                t_art_late = asyncio.create_task(
                    ac.post(
                        f"/ingest/v1/swarm/{sid_f}/members/exp-w/artifact",
                        headers=j_hdr,
                        json={"task_id": t_exp["task_id"], "worktree_path": "/stale/overwrite", "changed_files": [], "diff_stat": {}, "diff_patch": "", "log_tail": ["stale-log"], "state": "waiting"},
                    )
                )
                t_res_late = asyncio.create_task(
                    ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_exp['task_id']}/result",
                        headers=j_hdr,
                        json={"status": "succeeded", "driver_session_id": "sess_exp", "member_state": "waiting", "last_seen_seq": 99},
                    )
                )
                await asyncio.sleep(0.02)
                fake_clock["now"] = exp_deadline + 1
                wlock.release()
                r_art_late, r_res_late = await asyncio.gather(t_art_late, t_res_late)
                assert r_art_late.status_code == 409
                assert r_res_late.status_code == 409

        client.portal.call(_verify_lock_wait_expiry)
        monkeypatch.undo()
        monkeypatch.setattr(ms, "probe_local_models", lambda: [])
        monkeypatch.setattr(ms, "probe_local_quotas", lambda *a, **kw: [])

        exp_mem = client.get(f"/ingest/v1/swarm/{sid_f}?compact=true&member=exp-w&verbose=true", headers=j_hdr).json()["members"][0]
        assert exp_mem["state"] == "working"
        assert exp_mem["worktree_path"] == "/good/path"
        assert exp_mem["log_tail"] == ["ok-log"]

        # ---------- #87-4: 纯 :memory: 频道 INSERT 前挂起并发 /leases/acquire，租约绝不消失 ----------
        async def _verify_pure_memory_channel_and_lease() -> None:
            orig_iso = swarm_mod._isolated_tx_conn
            hit_ch_tx = asyncio.Event()
            release_ch_tx = asyncio.Event()
            armed = {"on": True}

            from contextlib import asynccontextmanager as _acm

            @_acm
            async def _hooked_iso(db_conn):
                async with orig_iso(db_conn) as tx_c:
                    if armed["on"]:
                        armed["on"] = False
                        hit_ch_tx.set()
                        await release_ch_tx.wait()
                    yield tx_c

            swarm_mod._isolated_tx_conn = _hooked_iso  # type: ignore[assignment]
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as ac:
                    t_ch = asyncio.create_task(
                        ac.post(
                            f"/ingest/v1/swarm/{sid_f}/channels",
                            headers=j_hdr,
                            json={"op": "create", "channel": "mem-safe", "topic": "no backup clobber"},
                        )
                    )
                    await hit_ch_tx.wait()
                    t_lease = asyncio.create_task(
                        ac.post(
                            "/ingest/v1/leases/acquire",
                            headers=j_hdr,
                            json={
                                "resource_key": "custom:dev-laptop:v5-keep-lease",
                                "target_node": "dev-laptop",
                                "holder": "ext-v5",
                                "agent_kind": "cli",
                                "project": "matrix-monitor",
                                "task": "concurrent lease",
                                "ttl_sec": 600,
                            },
                        )
                    )
                    await asyncio.sleep(0.03)
                    release_ch_tx.set()
                    r_ch, r_ls = await asyncio.gather(t_ch, t_lease)
                    assert r_ch.status_code == 200
                    assert r_ls.status_code == 200
            finally:
                swarm_mod._isolated_tx_conn = orig_iso  # type: ignore[assignment]

        client.portal.call(_verify_pure_memory_channel_and_lease)
        active_lease_keys = {
            l["resource_key"]
            for l in client.get("/ingest/v1/leases/overview", headers=j_hdr).json()["active_leases"]
        }
        assert "custom:dev-laptop:v5-keep-lease" in active_lease_keys, "Concurrent lease was lost after channel tx!"
        ch_names = {c["channel"] for c in client.get(f"/ingest/v1/swarm/{sid_f}?compact=true", headers=j_hdr).json()["channels"]}
        assert "mem-safe" in ch_names

        # ---------- #87-5: 直接 /wait 不推进受管 Worker 游标或篡改状态，保留 attach 交互行为 ----------
        sid_w = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V5 Wait Guard", "project": "matrix-monitor"},
        ).json()["swarm"]["swarm_id"]
        client.post(
            f"/ingest/v1/swarm/{sid_w}/members",
            headers=j_hdr,
            json={"name": "mw", "role": "researcher", "driver": "paseo", "brief": "step 1"},
        )
        client.post(
            f"/ingest/v1/swarm/{sid_w}/members",
            headers=j_hdr,
            json={"name": "peer-att", "role": "verifier", "driver": "attach", "brief": ""},
        )
        t_mw1 = next(
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["swarm_id"] == sid_w and t["member_name"] == "mw"
        )
        client.post(f"/ingest/v1/swarm/daemon/tasks/{t_mw1['task_id']}/progress", headers=j_hdr, json={"state": "working", "driver_session_id": "s_mw"})
        client.post(f"/ingest/v1/swarm/{sid_w}/messages", headers=j_hdr, json={"author": "coordinator", "text": "note #2"})
        client.post(f"/ingest/v1/swarm/{sid_w}/messages", headers=j_hdr, json={"author": "coordinator", "text": "@mw @peer-att follow-up #3"})

        # 直接对受管 mw 调用 /wait(since=2) -> 不改 working 状态、不推 last_seen_seq，mw 汇报 last_seen_seq=2 时仍正常补派 #3！
        w_res = client.post(
            f"/ingest/v1/swarm/{sid_w}/wait",
            headers=j_hdr,
            json={"member_name": "mw", "since": 2, "timeout_sec": 0.0},
        ).json()
        assert w_res["woke"] is True
        mw_mid = client.get(f"/ingest/v1/swarm/{sid_w}?compact=true&member=mw", headers=j_hdr).json()["members"][0]
        assert mw_mid["state"] == "working"
        assert mw_mid["last_seen_seq"] == 1

        # 对 attach 席位调用 /wait -> 保持原有游标推进与状态联动
        att_res = client.post(
            f"/ingest/v1/swarm/{sid_w}/wait",
            headers=j_hdr,
            json={"member_name": "peer-att", "since": 2, "timeout_sec": 0.0},
        ).json()
        assert att_res["woke"] is True
        att_mid = client.get(f"/ingest/v1/swarm/{sid_w}?compact=true&member=peer-att", headers=j_hdr).json()["members"][0]
        assert att_mid["last_seen_seq"] == 3

        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_mw1['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "s_mw", "member_state": "waiting", "last_seen_seq": 2},
        )
        catchup_mw = [
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["swarm_id"] == sid_w and t["member_name"] == "mw"
        ]
        assert len(catchup_mw) == 1 and catchup_mw[0]["params"]["trigger_seq"] == 3

        # ---------- #87-6: 超长合法 swarm 元数据 init/status <= 4500 B + 60 条 140 汉字未读点名预算兜底 ----------
        def _NodeClient(nid: str, hdr: dict[str, str]):
            c = ms.MatrixSwarmClient(hub_url="http://testserver", token=tokens[nid], node_id=nid)

            def _req(method: str, path: str, payload=None, query=None, timeout: float = 35.0):
                url = path
                if query:
                    clean_q = {k: v for k, v in query.items() if v is not None}
                    if clean_q:
                        import urllib.parse as _up

                        url = f"{path}?{_up.urlencode(clean_q)}"
                resp = client.request(method, url, headers=hdr, json=payload)
                if resp.status_code >= 400:
                    raise ms.SwarmHttpError(resp.status_code, resp.json().get("detail", resp.text))
                return resp.json()

            c.request = _req  # type: ignore[method-assign]
            return c

        long_title = "智" * 200
        long_proj = "矩" * 128
        long_repo = "/" + "/".join(["多段中文深层仓库目录名称测试段" * 2 for _ in range(15)])
        long_repo = long_repo[:488]

        mcp_meta = ms.SwarmMcpSession(_NodeClient("dev-laptop", j_hdr), agent_kind="codex")
        monkeypatch.setattr(ms, "_resolve_repo_arg", lambda *a, **kw: (long_repo, "main", "abcdef1"))
        r_init_big = ms.handle_jsonrpc_request(
            mcp_meta,
            {
                "jsonrpc": "2.0",
                "id": 100,
                "method": "tools/call",
                "params": {"name": "swarm", "arguments": {"action": "init", "title": long_title, "project": long_proj, "repo_root": long_repo}},
            },
        )
        assert r_init_big is not None and not r_init_big["result"]["isError"]
        init_big_txt = r_init_big["result"]["content"][0]["text"]
        assert len(init_big_txt.encode("utf-8")) <= 4500, f"MCP init exceeded 4500 B: {len(init_big_txt.encode('utf-8'))}"
        sid_meta = mcp_meta.swarm_id
        assert sid_meta is not None

        for ci in range(1, 5):
            ms.handle_jsonrpc_request(
                mcp_meta,
                {"jsonrpc": "2.0", "id": 100 + ci, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "channel", "op": "create", "channel": f"longch{ci}", "topic": "主" * 230}}},
            )
        long_4_paths = [f"services/domain_{idx}/" + ("deep_subpkg_" * 16) + f"mod_{idx}.py" for idx in range(4)]
        for mi in range(10):
            ms.handle_jsonrpc_request(
                mcp_meta,
                {"jsonrpc": "2.0", "id": 110 + mi, "method": "tools/call", "params": {"name": "swarm", "arguments": {"action": "add", "name": f"m-{mi}", "role": "author", "driver": "attach", "owned_paths": [f"m{mi}/" + p for p in long_4_paths]}}},
            )
            client.post(
                f"/ingest/v1/swarm/{sid_meta}/members/m-{mi}/artifact",
                headers=j_hdr,
                json={"changed_files": [], "diff_stat": {}, "diff_patch": "", "log_tail": ["阻" * 160 for _ in range(3)], "state": "blocked", "block_reason": "error"},
            )

        for st_args in ({"action": "status"}, {"action": "status", "member_offset": 1}, {"action": "status", "name": "m-0"}):
            r_st_m = ms.handle_jsonrpc_request(
                mcp_meta,
                {"jsonrpc": "2.0", "id": 130, "method": "tools/call", "params": {"name": "swarm", "arguments": st_args}},
            )
            assert r_st_m is not None
            st_m_txt = r_st_m["result"]["content"][0]["text"]
            assert len(st_m_txt.encode("utf-8")) <= 4500, f"MCP status({st_args}) exceeded 4500 B: {len(st_m_txt.encode('utf-8'))}"

        # 60 条各含 140 汉字的未读点名：cold(max_bytes=8192) 与 delta(max_bytes=24576) 下正文总字节均严格 <= max_bytes 且保留全部 60 个楼层索引
        sid_60 = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V5 Sixty Mentions", "project": "matrix-monitor"},
        ).json()["swarm"]["swarm_id"]
        client.post(
            f"/ingest/v1/swarm/{sid_60}/members",
            headers=j_hdr,
            json={"name": "u60", "role": "verifier", "driver": "attach", "brief": ""},
        )
        cjk_140 = "任" * 140
        for idx in range(1, 61):
            client.post(
                f"/ingest/v1/swarm/{sid_60}/messages",
                headers=j_hdr,
                json={"author": "coordinator", "text": f"@u60 {cjk_140} #{idx}"},
            )

        for mode_60, budget_60 in (("cold", 8192), ("delta", 24576)):
            resp60 = client.get(
                f"/ingest/v1/swarm/{sid_60}/messages?since=0&member_name=u60&mode={mode_60}&max_bytes={budget_60}&advance_cursor=false",
                headers=j_hdr,
            )
            assert len(resp60.content) <= budget_60, f"HTTP wire response ({mode_60}) exceeded {budget_60} B: {len(resp60.content)} B"
            r60 = resp60.json()
            covered_seqs: set[int] = set()
            for m in r60["messages"]:
                if m.get("coalesced_seqs"):
                    covered_seqs.update(int(s) for s in m["coalesced_seqs"])
                else:
                    covered_seqs.add(int(m["seq"]))
            assert covered_seqs == set(range(1, 61)), f"Missing unread mention seqs in {mode_60}: {set(range(1, 61)) - covered_seqs}"


def test_review_v6_retire_old_tasks_stop_epoch_migration_runs_and_wire_budget(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """全量回归 #91 异构复审 6 项发现：
    1) 旧 spawn 仍 running、新 switch 已成功进入 waiting 时发第 3 帖：去重仅看当前有效代际，立即入队第 3 代 wake（不被旧任务吞派单）；
    2) stop_worker 控制任务同样纳入代际隔离（迟到 stop 回执不把第 3 代 working 改成 stopped），且 poll 心跳仅续期匹配 task_id 的当前有效任务；
    3) V4 (64d6c33) 旧库含两个 running (spawn + switch) 热迁移至 V6 init_db：自动按 rowid 回填唯一最新代际，且无 task_id 的受管产物推送一律 409 拦截；
    5) 纯 :memory: 挂起首项入队并发 /ingest/v1/runs 冲突 409 全回滚 & 无冲突 200；频道提交前 list 不见脏读；跨提交详情 GET 不报 ValueError no active connection；
    6) 60 条 140 汉字点名在 cold 8192 / delta 24576 下整包 HTTP 响应字节与 wakeup prompt 字节均严格 <= 预算上限。
    """
    from matrix_swarm.hub import db as db_mod
    from matrix_swarm.hub import swarm as swarm_mod
    from matrix_swarm.hub.config import Settings

    # 模拟纯 :memory: 无临时目录环境
    orig_isdir = db_mod.os.path.isdir
    monkeypatch.setattr(db_mod.os.path, "isdir", lambda p: False if str(p) == "/dev/shm" else orig_isdir(p))
    monkeypatch.setattr(db_mod.tempfile, "gettempdir", lambda: (_ for _ in ()).throw(FileNotFoundError("no tmp")))

    git_repo = tmp_path / "repo_v6"
    git_repo.mkdir()
    mem_settings = Settings(
        data_dir=tmp_path / "mem_v6",
        db_path=Path(":memory:"),
        dev_user_email="admin@example.com",
        public_url="http://127.0.0.1:18770",
    )
    app = create_app(mem_settings, enable_background_tasks=False)
    with TestClient(app) as client:
        tokens = json.loads(mem_settings.bootstrap_tokens_path.read_text(encoding="utf-8"))
        j_hdr = {"Authorization": f"Bearer {tokens['dev-laptop']}"}
        f_hdr = {"Authorization": f"Bearer {tokens['gpu-box-01']}"}

        client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=j_hdr,
            json={
                "paseo_ready": True,
                "local_repos": [str(git_repo)],
                "daemon_version": "0.7.0",
                "timeout_sec": 0.01,
                "catalog": [
                    {"provider": "codex", "family": "codex", "driver": "paseo", "default_model": "gpt-6.3-astra", "models": ["gpt-6.3-astra"], "status": "available"},
                    {"provider": "claude", "family": "claude", "driver": "paseo", "default_model": "claude-opus-5-6", "models": ["claude-opus-5-6"], "status": "available"},
                ],
            },
        )

        # ---------- #91-1 & #91-2 & #91-3b: 旧 running 不吞新派单、迟到 stop 不覆写第 3 代 working、旧线程不续新任务、省略 task_id 产物 409 ----------
        sid = client.post("/ingest/v1/swarm", headers=j_hdr, json={"title": "V6 Generation Isolation", "project": "matrix-monitor"}).json()["swarm"]["swarm_id"]
        client.post(f"/ingest/v1/swarm/{sid}/members", headers=j_hdr, json={"name": "w", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "turn 1"})
        client.patch(f"/ingest/v1/swarm/{sid}/members/w", headers=j_hdr, json={"action": "model", "provider_model": "claude/claude-opus-5-6@max"})

        # 入队 switch 时旧 queued spawn 已自动退休，为了模拟旧 spawn 在切模型前已被领走处于 running：再造一组先领走 spawn 再切模型
        client.post(f"/ingest/v1/swarm/{sid}/members", headers=j_hdr, json={"name": "w2", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "turn 1 w2"})
        polled1 = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
        # 确认 w 的旧 queued spawn 已被退休，poll 只领到了 w 的 switch_model 与 w2 的 spawn_worker！
        w_claimed_actions = [t["action"] for t in polled1 if t["member_name"] == "w"]
        assert w_claimed_actions == ["switch_model"], f"Old queued spawn was not retired: {w_claimed_actions}"
        t_w2_spawn = next(t for t in polled1 if t["member_name"] == "w2" and t["action"] == "spawn_worker")

        # w2 的 spawn 已 running 时切模型到 Claude，领走 switch 并让 switch 先成功确认到当前板头
        client.patch(f"/ingest/v1/swarm/{sid}/members/w2", headers=j_hdr, json={"action": "model", "provider_model": "claude/claude-opus-5-6@max"})
        t_w2_switch = next(
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["member_name"] == "w2" and t["action"] == "switch_model"
        )
        head_now = client.get(f"/ingest/v1/swarm/{sid}?compact=true", headers=j_hdr).json()["swarm"]["head_seq"]
        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_w2_switch['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "claude_s2", "member_state": "waiting", "last_seen_seq": head_now},
        ).status_code == 200

        # 省略 task_id 的旧 daemon 产物推送必须被 409 ARTIFACT_TASK_ID_REQUIRED 拒绝！
        r_no_tid_art = client.post(
            f"/ingest/v1/swarm/{sid}/members/w2/artifact",
            headers=j_hdr,
            json={"worktree_path": "/bad/legacy", "changed_files": [], "diff_stat": {}, "diff_patch": "", "log_tail": ["legacy"], "state": "working"},
        )
        assert r_no_tid_art.status_code == 409

        # 旧 spawn 仍 running 时发送新指令唤醒 w2 -> wake 必须返回 queued_wake=True，绝不能被旧 running spawn 吞掉！
        wake_r = client.post(
            f"/ingest/v1/swarm/{sid}/members/w2/action",
            headers=j_hdr,
            json={"action": "wake", "prompt": "new task after switch"},
        ).json()
        assert wake_r["ok"] is True and wake_r["queued_wake"] is True

        # 旧 spawn 随后回报 -> superseded，且新入队的 wake_worker 正常可被 poll 领走！
        r_old_sp = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_w2_spawn['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "codex_s1", "member_state": "waiting"},
        )
        assert r_old_sp.json().get("superseded_member_state") is True
        t_w2_wake3 = next(
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["member_name"] == "w2" and t["action"] == "wake_worker"
        )

        # #91-2: 先发 stop（第 4 代），领走 stop 但尚未回报；随后人工再次 wake（第 5 代）并进入 working：
        # 1) 迟到的第 4 代 stop 回执绝不能把第 5 代 working 改成 stopped！
        # 2) poll 心跳中若仅携带旧代 task_id，绝不能把第 5 代任务的 20s 剩余期限续到 1200s！
        client.post(f"/ingest/v1/swarm/{sid}/members/w2/action", headers=j_hdr, json={"action": "stop"})
        t_w2_stop4 = next(
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["member_name"] == "w2" and t["action"] == "stop_worker"
        )
        wake5_r = client.post(f"/ingest/v1/swarm/{sid}/members/w2/action", headers=j_hdr, json={"action": "wake", "prompt": "gen 5 resume"}).json()
        assert wake5_r["queued_wake"] is True
        t_w2_wake5 = next(
            t for t in client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
            if t["member_name"] == "w2" and t["action"] == "wake_worker"
        )
        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_w2_wake5['task_id']}/progress",
            headers=j_hdr,
            json={"state": "working", "driver_session_id": "claude_s5"},
        ).status_code == 200

        # 把第 5 代任务期限缩短为 now + 20s，验证仅旧线程 task_id 心跳不会误续期第 5 代任务
        short_exp = int(time.time()) + 20

        async def _shrink_wake5_exp() -> int:
            await app.state.db.execute("UPDATE swarm_tasks SET expires_at = ? WHERE task_id = ?", (short_exp, t_w2_wake5["task_id"]))
            await app.state.db.commit()
            return short_exp

        client.portal.call(_shrink_wake5_exp)
        client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=j_hdr,
            json={"timeout_sec": 0.01, "active_members": [{"swarm_id": sid, "member_name": "w2", "task_id": t_w2_wake3["task_id"]}]},
        )

        async def _read_wake5_exp() -> int:
            async with app.state.db.execute("SELECT expires_at FROM swarm_tasks WHERE task_id = ?", (t_w2_wake5["task_id"],)) as c:
                r = await c.fetchone()
                return int(r["expires_at"])

        assert client.portal.call(_read_wake5_exp) == short_exp, "Old thread task_id heartbeat wrongly extended new generation task!"

        # 迟到 stop_worker 回执必须返回 superseded_member_state=True，w2 保持 working + claude_s5！
        late_stop_res = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_w2_stop4['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "message": "stopped late", "member_state": "stopped"},
        )
        assert late_stop_res.status_code == 200
        assert late_stop_res.json().get("superseded_member_state") is True
        w2_after_late_stop = client.get(f"/ingest/v1/swarm/{sid}?compact=true&member=w2&verbose=true", headers=j_hdr).json()["members"][0]
        assert w2_after_late_stop["state"] == "working"
        assert w2_after_late_stop["driver_session_id"] == "claude_s5"

        # ---------- #91-5: 纯 :memory: 并发 /ingest/v1/runs 不提前提交 SAVEPOINT、频道 list 无脏读、跨提交详情 GET 不报 no active connection ----------
        client.post(
            "/ingest/v1/leases/acquire",
            headers=f_hdr,
            json={"resource_key": "custom:dev-laptop:v6-taken", "target_node": "dev-laptop", "holder": "ext", "agent_kind": "cli", "project": "p", "task": "t", "ttl_sec": 600},
        )

        async def _verify_runs_and_snapshot_lifetime() -> None:
            orig_enq = swarm_mod._enqueue_swarm_task
            hit_enq = asyncio.Event()
            rel_enq = asyncio.Event()
            armed = {"on": True}

            async def _hook_enq(*a, **kw):
                out = await orig_enq(*a, **kw)
                if armed["on"] and kw.get("member_name") in ("run-c1", "run-ok1"):
                    armed["on"] = False
                    hit_enq.set()
                    await rel_enq.wait()
                return out

            swarm_mod._enqueue_swarm_task = _hook_enq  # type: ignore[assignment]
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as ac:
                    # 5a) 挂起首项入队后并发 /ingest/v1/runs 返回 200，第2项租约冲突 409 全量回滚！
                    t_add_c = asyncio.create_task(
                        ac.post(
                            f"/ingest/v1/swarm/{sid}/members",
                            headers=j_hdr,
                            json={
                                "members": [
                                    {"name": "run-c1", "role": "researcher", "driver": "paseo", "resources": ["custom:dev-laptop:v6-free"], "brief": "b1"},
                                    {"name": "run-c2", "role": "researcher", "driver": "paseo", "resources": ["custom:dev-laptop:v6-taken"], "brief": "b2"},
                                ]
                            },
                        )
                    )
                    await hit_enq.wait()
                    t_runs = asyncio.create_task(
                        ac.post(
                            "/ingest/v1/runs",
                            headers=j_hdr,
                            json={"run_key": "exp/r1", "project": "p", "series": "s", "run_id": "r1", "status": "running", "step": 1},
                        )
                    )
                    # 同时发起跨提交的详情 GET：在第一次查询后暂停，等事务结束再继续第二次查询，绝不能报 ValueError: no active connection！
                    orig_detail_on_conn = swarm_mod._get_swarm_detail_on_conn
                    get_mid = asyncio.Event()
                    rel_get = asyncio.Event()

                    async def _slow_detail(rdb_conn, *da, **dkw):
                        async with rdb_conn.execute("SELECT 1") as c1:
                            await c1.fetchone()
                        get_mid.set()
                        await rel_get.wait()
                        return await orig_detail_on_conn(rdb_conn, *da, **dkw)

                    swarm_mod._get_swarm_detail_on_conn = _slow_detail  # type: ignore[assignment]
                    try:
                        t_straddle_get = asyncio.create_task(ac.get(f"/ingest/v1/swarm/{sid}?compact=true", headers=j_hdr))
                        await get_mid.wait()
                        await asyncio.sleep(0.02)
                        rel_enq.set()
                        r_runs, r_add_c = await asyncio.gather(t_runs, t_add_c)
                        assert r_runs.status_code == 200
                        assert r_add_c.status_code == 409
                        # 此时事务已回滚并释放了写侧快照引用，放行 straddle GET 完成剩余查询！
                        rel_get.set()
                        r_straddle = await t_straddle_get
                        assert r_straddle.status_code == 200
                    finally:
                        swarm_mod._get_swarm_detail_on_conn = orig_detail_on_conn  # type: ignore[assignment]

                    mnames_after_409 = {m["name"] for m in (await ac.get(f"/ingest/v1/swarm/{sid}?compact=true", headers=j_hdr)).json()["members"]}
                    assert "run-c1" not in mnames_after_409
                    assert not any(
                        l["resource_key"] == "custom:dev-laptop:v6-free"
                        for l in (await ac.get("/ingest/v1/leases/overview", headers=j_hdr)).json()["active_leases"]
                    )

                    # 5b) 无冲突对照交错 /ingest/v1/runs 正常返回 200
                    hit_enq.clear()
                    rel_enq.clear()
                    armed["on"] = True
                    t_add_ok = asyncio.create_task(
                        ac.post(
                            f"/ingest/v1/swarm/{sid}/members",
                            headers=j_hdr,
                            json={
                                "members": [
                                    {"name": "run-ok1", "role": "researcher", "driver": "paseo", "brief": "ok1"},
                                    {"name": "run-ok2", "role": "researcher", "driver": "paseo", "brief": "ok2"},
                                ]
                            },
                        )
                    )
                    await hit_enq.wait()
                    t_runs2 = asyncio.create_task(
                        ac.post(
                            "/ingest/v1/runs",
                            headers=j_hdr,
                            json={"run_key": "exp/r2", "project": "p", "series": "s", "run_id": "r2", "status": "running", "step": 2},
                        )
                    )
                    await asyncio.sleep(0.02)
                    rel_enq.set()
                    r_runs2, r_add_ok = await asyncio.gather(t_runs2, t_add_ok)
                    assert r_runs2.status_code == 200
                    assert r_add_ok.status_code == 200

                    # 5c) 频道 INSERT 后提交前，并发 channel op='list' 绝不能看到未提交的新频道！
                    orig_iso = swarm_mod._isolated_tx_conn
                    ch_inserted = asyncio.Event()
                    rel_ch_commit = asyncio.Event()
                    from contextlib import asynccontextmanager as _acm

                    @_acm
                    async def _iso_pause_before_commit(dbc):
                        async with orig_iso(dbc) as txc:
                            yield txc
                            ch_inserted.set()
                            await rel_ch_commit.wait()

                    swarm_mod._isolated_tx_conn = _iso_pause_before_commit  # type: ignore[assignment]
                    try:
                        t_ch_create = asyncio.create_task(
                            ac.post(f"/ingest/v1/swarm/{sid}/channels", headers=j_hdr, json={"op": "create", "channel": "uncommitted-ch", "topic": "secret"})
                        )
                        await ch_inserted.wait()
                        r_list_during = await ac.post(f"/ingest/v1/swarm/{sid}/channels", headers=j_hdr, json={"op": "list"})
                        assert r_list_during.status_code == 200
                        assert "uncommitted-ch" not in {c["channel"] for c in r_list_during.json()["channels"]}
                        rel_ch_commit.set()
                        assert (await t_ch_create).status_code == 200
                    finally:
                        swarm_mod._isolated_tx_conn = orig_iso  # type: ignore[assignment]
            finally:
                swarm_mod._enqueue_swarm_task = orig_enq  # type: ignore[assignment]

        client.portal.call(_verify_runs_and_snapshot_lifetime)

    # ---------- #91-3a: V4 (无 active_task_id/task_epoch/task_seq) 旧库含两个 running 任务热迁移至 init_db ----------
    monkeypatch.undo()
    mig_db_path = tmp_path / "legacy_v4.db"
    mig_settings = Settings(
        data_dir=tmp_path / "mig_data",
        db_path=mig_db_path,
        dev_user_email="admin@example.com",
        public_url="http://127.0.0.1:18770",
    )

    async def _seed_v4_and_migrate() -> tuple[str, str, str]:
        import aiosqlite as _aiosql

        conn = await _aiosql.connect(str(mig_db_path))
        await conn.executescript(
            """
            CREATE TABLE swarms (
                swarm_id TEXT PRIMARY KEY, title TEXT NOT NULL, project TEXT NOT NULL,
                repo_root TEXT NOT NULL DEFAULT '', home_node TEXT NOT NULL,
                base_branch TEXT NOT NULL DEFAULT '', base_commit TEXT NOT NULL DEFAULT '',
                merge_policy TEXT NOT NULL DEFAULT 'coordinator', model_routing TEXT NOT NULL DEFAULT 'hetero-review',
                status TEXT NOT NULL DEFAULT 'active', head_seq INTEGER NOT NULL DEFAULT 0,
                compact_seq INTEGER NOT NULL DEFAULT 0, coordinator_epoch INTEGER NOT NULL DEFAULT 1,
                last_activity_at INTEGER NOT NULL, last_stall_seq INTEGER NOT NULL DEFAULT 0,
                created_by TEXT NOT NULL, created_at INTEGER NOT NULL, closed_at INTEGER
            );
            CREATE TABLE swarm_members (
                swarm_id TEXT NOT NULL, name TEXT NOT NULL, node_id TEXT NOT NULL,
                agent_kind TEXT NOT NULL, driver TEXT NOT NULL DEFAULT 'paseo',
                provider_model TEXT NOT NULL DEFAULT '', model_family TEXT NOT NULL DEFAULT 'claude',
                role TEXT NOT NULL DEFAULT 'verifier', workspace_mode TEXT NOT NULL DEFAULT 'inherit',
                worktree_path TEXT, branch_name TEXT, base_commit TEXT, head_commit TEXT, merged_commit TEXT,
                owned_paths_json TEXT NOT NULL DEFAULT '[]', channels_json TEXT NOT NULL DEFAULT '["main"]',
                lease_ids_json TEXT NOT NULL DEFAULT '[]', driver_session_id TEXT,
                state TEXT NOT NULL DEFAULT 'waiting', block_reason TEXT,
                last_seen_seq INTEGER NOT NULL DEFAULT 0, heartbeat_at INTEGER NOT NULL,
                diff_stat_json TEXT, diff_patch TEXT, diff_out_of_scope_json TEXT, log_tail_json TEXT,
                added_by TEXT NOT NULL DEFAULT 'coordinator', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                PRIMARY KEY (swarm_id, name)
            );
            CREATE TABLE swarm_tasks (
                task_id TEXT PRIMARY KEY, swarm_id TEXT NOT NULL, target_node TEXT NOT NULL,
                member_name TEXT NOT NULL, action TEXT NOT NULL, params_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'running', result_json TEXT,
                created_at INTEGER NOT NULL, started_at INTEGER, finished_at INTEGER, expires_at INTEGER NOT NULL
            );
            """
        )
        now_v4 = int(time.time())
        await conn.execute(
            "INSERT INTO swarms VALUES ('swm_mig4','Mig','p','','dev-laptop','','','coordinator','hetero-review','active',0,0,1,?,0,'c',?,NULL)",
            (now_v4, now_v4),
        )
        await conn.execute(
            "INSERT INTO swarm_members (swarm_id,name,node_id,agent_kind,driver,provider_model,model_family,role,workspace_mode,state,last_seen_seq,heartbeat_at,created_at,updated_at) VALUES ('swm_mig4','coordinator','dev-laptop','antigravity','attach','neon','gemini','coordinator','inherit','waiting',0,?,?,?)",
            (now_v4, now_v4, now_v4),
        )
        await conn.execute(
            "INSERT INTO swarm_members (swarm_id,name,node_id,agent_kind,driver,provider_model,model_family,role,workspace_mode,state,last_seen_seq,heartbeat_at,created_at,updated_at) VALUES ('swm_mig4','m1','dev-laptop','claude','paseo','claude/claude-opus-5-6@max','claude','verifier','inherit','waiting',0,?,?,?)",
            (now_v4, now_v4, now_v4),
        )
        # 同一秒先后入库旧 spawn (Codex) 与新 switch (Claude)，均处于 running
        await conn.execute(
            "INSERT INTO swarm_tasks VALUES ('tid_old_spawn','swm_mig4','dev-laptop','m1','spawn_worker','{}','running',NULL,?,?,NULL,?)",
            (now_v4, now_v4, now_v4 + 1200),
        )
        await conn.execute(
            "INSERT INTO swarm_tasks VALUES ('tid_new_switch','swm_mig4','dev-laptop','m1','switch_model','{}','running',NULL,?,?,NULL,?)",
            (now_v4, now_v4, now_v4 + 1200),
        )
        await conn.commit()
        await conn.close()
        return ("swm_mig4", "tid_old_spawn", "tid_new_switch")

    import asyncio as _aio

    mig_sid, tid_old_sp, tid_new_sw = _aio.run(_seed_v4_and_migrate())
    mig_app = create_app(mig_settings, enable_background_tasks=False)
    with TestClient(mig_app) as mclient:
        mtokens = json.loads(mig_settings.bootstrap_tokens_path.read_text(encoding="utf-8"))
        mj_hdr = {"Authorization": f"Bearer {mtokens['dev-laptop']}"}
        # 新切换先成功，旧 spawn 后成功 -> 迁移回填已锁定 tid_new_switch 为唯一有效代际，Claude 句柄绝不被旧 Codex 句柄覆盖！
        assert mclient.post(
            f"/ingest/v1/swarm/daemon/tasks/{tid_new_sw}/result",
            headers=mj_hdr,
            json={"status": "succeeded", "driver_session_id": "claude_mig_ok", "member_state": "waiting"},
        ).status_code == 200
        r_mig_old = mclient.post(
            f"/ingest/v1/swarm/daemon/tasks/{tid_old_sp}/result",
            headers=mj_hdr,
            json={"status": "succeeded", "driver_session_id": "codex_mig_stale", "member_state": "waiting"},
        )
        assert r_mig_old.status_code in (200, 409)
        if r_mig_old.status_code == 200:
            assert r_mig_old.json().get("superseded_member_state") is True
        m1_mig = mclient.get(f"/ingest/v1/swarm/{mig_sid}?compact=true&member=m1&verbose=true", headers=mj_hdr).json()["members"][0]
        assert m1_mig["driver_session_id"] == "claude_mig_ok"


def test_review_v7_restart_migration_stop_clear_digest_mentions_refresh_epoch_and_budgets(tmp_path: Path) -> None:
    """回归 #95 全部 Hub 阻断项与复现项：
    1) #95-1: 第 1 代 spawn 仍 running、第 2 代 switch 已 succeeded 确认到 #2 -> 重开 init_db 后 active_task_id 保持第 2 代并退役第 1 代，#3 wake 正常入队且可 poll；
    2) #95-2: stop_worker 完成后 active_task_id 清空为 None，且迟到旧 stop 的 /progress(stopping) 被 409 TASK_SUPERSEDED 拦截；
    3) #95-3: 空板 1..80 楼各 140 汉字、奇数楼点名 audit、81 楼再点名 -> delta 合并索引保留 mentions=['audit'] 与被合并奇数点名楼层索引；
    4) #95-5: 旧 refresh_diff 记录发起代际，切换模型后旧 refresh_diff 推 /artifact 返回 409；已过期 1 秒的 active_task_id 在 poll 中绝不刷成员心跳或续租约；
    5) #95-6: 60x140 汉字点名下 /wait 完整响应严格 <= 24576 B，GET max_bytes=1024 完整响应严格 <= 1024 B。
    """
    import asyncio as _aio

    db_file = tmp_path / "v7_hub.db"
    cfg = make_test_settings(tmp_path)
    cfg.db_path = db_file

    # 阶段 A: 构造第 1 代 spawn 仍 running、第 2 代 switch 已 succeeded 确认到 #2
    app1 = create_app(cfg, enable_background_tasks=False)
    with TestClient(app1) as c1:
        j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        c1.post(
            "/ingest/v1/swarm/models",
            headers=j_hdr,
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
                        "provider": "claude",
                        "family": "claude",
                        "driver": "paseo",
                        "default_model": "claude-opus-5-6@max",
                        "models": ["claude-opus-5-6@max"],
                        "status": "available",
                    },
                ],
            },
        )
        sid = c1.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V7 Fence", "project": "matrix", "home_node": "dev-laptop"},
        ).json()["swarm"]["swarm_id"]
        c1.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "w1", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "Gen 1 brief"},
        )
        t_gen1 = c1.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]

        # 切换模型为第 2 代（此时第 1 代 t_gen1 仍在 running 未结单！）
        c1.patch(
            f"/ingest/v1/swarm/{sid}/members/w1",
            headers=j_hdr,
            json={"action": "model", "provider_model": "claude/claude-opus-5-6@max"},
        )
        t_gen2 = c1.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]
        assert c1.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_gen2}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "sess_gen2", "last_seen_seq": 2, "member_state": "waiting"},
        ).status_code == 200

    # 阶段 B (#95-1): 重开应用触发 init_db 在线迁移 -> active_task_id 绝不能回退指回第 1 代 t_gen1！
    app2 = create_app(cfg, enable_background_tasks=False)
    with TestClient(app2) as c2:
        j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        # 旧进度返回 409
        assert c2.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_gen1}/progress",
            headers=j_hdr,
            json={"state": "working"},
        ).status_code == 409
        # 第 3 帖 wake 必须成功派发新任务并可被 poll 认领！
        wake3 = c2.post(
            f"/ingest/v1/swarm/{sid}/members/w1/action",
            headers=j_hdr,
            json={"action": "wake", "prompt": "Check floor #3"},
        ).json()
        assert wake3["posted"] is True and wake3["queued_wake"] is True
        polled3 = c2.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
        assert len(polled3) == 1 and polled3[0]["action"] == "wake_worker"
        t_gen3 = polled3[0]["task_id"]
        assert c2.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_gen3}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "sess_gen2", "last_seen_seq": 3, "member_state": "waiting"},
        ).status_code == 200

        # #95-2: stop 完成后 active_task_id 必须清空；若旧 stop 先被领走、后有新 wake working，旧 stop 核验 /progress(stopping) 必须返回 409！
        c2.post(f"/ingest/v1/swarm/{sid}/members/w1/action", headers=j_hdr, json={"action": "stop"})
        t_stop_ok = c2.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]
        assert c2.post(f"/ingest/v1/swarm/daemon/tasks/{t_stop_ok}/progress", headers=j_hdr, json={"state": "stopping"}).status_code == 200
        assert c2.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_stop_ok}/result",
            headers=j_hdr,
            json={"status": "succeeded", "member_state": "stopped"},
        ).status_code == 200
        w1_stopped = c2.get(f"/ingest/v1/swarm/{sid}?member=w1", headers=j_hdr).json()["members"][0]
        assert w1_stopped["state"] == "stopped" and w1_stopped["active_task_id"] is None

        # 再模拟：先领旧 stop -> 新 wake 已进入 working -> 旧 stop 调 /progress(stopping) 必须 409 TASK_SUPERSEDED
        c2.post(f"/ingest/v1/swarm/{sid}/members/w1/action", headers=j_hdr, json={"action": "stop"})
        t_stale_stop = c2.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]
        c2.post(f"/ingest/v1/swarm/{sid}/members/w1/action", headers=j_hdr, json={"action": "wake", "prompt": "Resume warm session"})
        t_new_wake = c2.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]
        assert c2.post(f"/ingest/v1/swarm/daemon/tasks/{t_new_wake}/progress", headers=j_hdr, json={"state": "working"}).status_code == 200
        assert c2.post(f"/ingest/v1/swarm/daemon/tasks/{t_stale_stop}/progress", headers=j_hdr, json={"state": "stopping"}).status_code == 409
        assert c2.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_new_wake}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "sess_gen2", "last_seen_seq": 4, "member_state": "waiting"},
        ).status_code == 200

        # #95-5a: refresh_diff 记录发起代际，切换模型后旧 refresh_diff 推产物必须 409 TASK_SUPERSEDED
        c2.post(f"/ingest/v1/swarm/{sid}/members/w1/action", headers=j_hdr, json={"action": "refresh_diff"})
        t_old_rd = c2.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]
        c2.patch(
            f"/ingest/v1/swarm/{sid}/members/w1",
            headers=j_hdr,
            json={"action": "model", "provider_model": "codex/gpt-6.3-astra@max"},
        )
        t_sw_next = c2.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]
        assert c2.post(
            f"/ingest/v1/swarm/{sid}/members/w1/artifact",
            headers=j_hdr,
            json={"task_id": t_sw_next, "head_commit": "new_sha_ok", "log_tail": ["new log"]},
        ).status_code == 200
        assert c2.post(
            f"/ingest/v1/swarm/{sid}/members/w1/artifact",
            headers=j_hdr,
            json={"task_id": t_old_rd, "head_commit": "stale_rd_sha", "log_tail": ["stale rd log"]},
        ).status_code == 409
        w1_after_rd = c2.get(f"/ingest/v1/swarm/{sid}?compact=true&member=w1&verbose=true", headers=j_hdr).json()["members"][0]
        assert w1_after_rd["head_commit"] == "new_sha_ok" and w1_after_rd["log_tail"] == ["new log"]

        # #95-5b: 已过期 1 秒的匹配 task_id，poll 绝不能刷新 181s 前的成员心跳或把剩余 12s 租约续到 1800s
        now_now = int(time.time())
        assert c2.post(
            "/ingest/v1/leases/acquire",
            headers=j_hdr,
            json={
                "resource_key": "custom:dev-laptop:v7-slot",
                "holder": f"swarm:{sid}:w1",
                "node_id": "dev-laptop",
                "project": "matrix",
                "task": "v7 lease test",
                "ttl_sec": 1800,
            },
        ).status_code == 200

        async def _age_task_hb_and_lease() -> None:
            db = app2.state.db
            await db.execute("UPDATE swarm_tasks SET expires_at = ? WHERE task_id = ?", (now_now - 1, t_sw_next))
            await db.execute("UPDATE swarm_members SET heartbeat_at = ? WHERE swarm_id = ? AND name = 'w1'", (now_now - 181, sid))
            await db.execute(
                "UPDATE resource_leases SET expires_at = ? WHERE holder = ? AND status = 'active'",
                (now_now + 12, f"swarm:{sid}:w1"),
            )
            await db.commit()

        c2.portal.call(_age_task_hb_and_lease)
        c2.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=j_hdr,
            json={"timeout_sec": 0.01, "active_members": [{"swarm_id": sid, "member_name": "w1", "task_id": t_sw_next}]},
        )

        async def _read_hb_and_lease() -> tuple[int, int]:
            db = app2.state.db
            async with db.execute("SELECT heartbeat_at FROM swarm_members WHERE swarm_id = ? AND name = 'w1'", (sid,)) as cm:
                hb_v = int((await cm.fetchone())["heartbeat_at"])
            async with db.execute("SELECT expires_at FROM resource_leases WHERE holder = ? AND status = 'active'", (f"swarm:{sid}:w1",)) as cl:
                le_v = int((await cl.fetchone())["expires_at"])
            return hb_v, le_v

        hb_after, le_after = c2.portal.call(_read_hb_and_lease)
        assert hb_after == now_now - 181
        assert le_after == now_now + 12

        # #95-3 & #95-6: 空板无 brief，1..80 楼各 140 汉字，奇数楼末尾点名 audit，81 楼再点名 -> delta 合并不丢点名，/wait <= 24576 B，GET 1024 <= 1024 B
        sid_b = c2.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V7 Budget", "project": "matrix", "home_node": "dev-laptop"},
        ).json()["swarm"]["swarm_id"]
        c2.post(
            f"/ingest/v1/swarm/{sid_b}/members",
            headers=j_hdr,
            json={"name": "audit", "role": "verifier", "driver": "attach"},
        )
        for fl in range(1, 81):
            suffix = " @audit" if (fl % 2 == 1) else ""
            c2.post(
                f"/ingest/v1/swarm/{sid_b}/messages",
                headers=j_hdr,
                json={"author": "coordinator", "text": f"Floor {fl:02d} {'核' * 140}{suffix}"},
            )
        c2.post(
            f"/ingest/v1/swarm/{sid_b}/messages",
            headers=j_hdr,
            json={"author": "coordinator", "text": f"Floor 81 {'终' * 140} @audit"},
        )
        delta_resp = c2.get(
            f"/ingest/v1/swarm/{sid_b}/messages?since=0&member_name=audit&mode=delta&max_bytes=24576",
            headers=j_hdr,
        )
        assert delta_resp.status_code == 200 and len(delta_resp.content) <= 24576
        delta_msgs = delta_resp.json()["messages"]
        digests = [m for m in delta_msgs if m.get("kind") == "digest"]
        for dg in digests:
            c_seqs = dg.get("coalesced_seqs") or []
            if any(s % 2 == 1 for s in c_seqs):
                assert "audit" in (dg.get("mentions") or [])
        # 验证 #3 要么直接出现，要么在带 mentions=['audit'] 的 digest 中显式索引
        has_3_direct = any(int(m["seq"]) == 3 and m.get("kind") != "digest" for m in delta_msgs)
        has_3_indexed = any(
            m.get("kind") == "digest" and "audit" in (m.get("mentions") or []) and "#3" in str(m.get("body") or "")
            for m in delta_msgs
        )
        assert has_3_direct or has_3_indexed

        # GET max_bytes=1024 -> 实际 wire 响应必须 <= 1024 B
        tiny_resp = c2.get(
            f"/ingest/v1/swarm/{sid_b}/messages?since=0&member_name=audit&max_bytes=1024",
            headers=j_hdr,
        )
        assert tiny_resp.status_code == 200
        assert len(tiny_resp.content) <= 1024, f"Expected <= 1024 B, got {len(tiny_resp.content)} B"

        # /wait 60+ 条点名在 max_bytes=24576 下完整 HTTP 响应必须 <= 24576 B
        wait_resp = c2.post(
            f"/ingest/v1/swarm/{sid_b}/wait",
            headers=j_hdr,
            json={"member_name": "audit", "since": 0, "mentions_only": True, "timeout_sec": 0.05, "max_bytes": 24576},
        )
        assert wait_resp.status_code == 200 and wait_resp.json()["woke"] is True
        assert len(wait_resp.content) <= 24576, f"Expected /wait <= 24576 B, got {len(wait_resp.content)} B"


def test_review_v8_killed_immutability_null_active_lease_fence_refresh_progress_and_meta_wait_budgets(tmp_path: Path) -> None:
    """回归 #99 全部 Hub 阻断项与预算契约：
    1) #99-2: kill 入队后、poll 前调用 stop / model / clear_block / refresh_diff 均返回 409，席位保持 killed，poll 仍正常领到 kill_worker；
    2) #99-3a: 第 1 代仍 running、第 2 代 stop 已完成清空 active_task_id=None 后，上报第 1 代 ID 绝不能续任务 TTL、成员心跳或资源租约；
    3) #99-3b: 旧 refresh_diff ID 调用 /progress(working) 返回 409，绝不能覆盖新模型句柄与 head_commit；
    4) #99-6: 100 条短点名下 /wait max_bytes=1024 <= 1024 B；单条短帖附 900B meta 下 GET/wait max_bytes=1024 均 <= 1024 B；13500B meta 下默认 /wait <= 24576 B。
    """
    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)
    with TestClient(app) as client:
        j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        client.post(
            "/ingest/v1/swarm/models",
            headers=j_hdr,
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
                        "provider": "claude",
                        "family": "claude",
                        "driver": "paseo",
                        "default_model": "claude-opus-5-6@max",
                        "models": ["claude-opus-5-6@max"],
                        "status": "available",
                    },
                ],
            },
        )
        sid = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V8 Fence", "project": "matrix", "home_node": "dev-laptop"},
        ).json()["swarm"]["swarm_id"]

        # 1) #99-2: kill 入队后、poll 前再 stop / model / clear_block / refresh_diff 必须一律 409，kill_worker 绝不丢失
        client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "k1", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "Kill test"},
        )
        assert client.patch(f"/ingest/v1/swarm/{sid}/members/k1", headers=j_hdr, json={"action": "kill", "force": True}).status_code == 200
        assert client.post(f"/ingest/v1/swarm/{sid}/members/k1/action", headers=j_hdr, json={"action": "stop"}).status_code == 409
        assert client.patch(
            f"/ingest/v1/swarm/{sid}/members/k1",
            headers=j_hdr,
            json={"action": "model", "provider_model": "claude/claude-opus-5-6@max"},
        ).status_code == 409
        assert client.post(f"/ingest/v1/swarm/{sid}/members/k1/action", headers=j_hdr, json={"action": "clear_block"}).status_code == 409
        assert client.post(f"/ingest/v1/swarm/{sid}/members/k1/action", headers=j_hdr, json={"action": "refresh_diff"}).status_code == 409
        assert client.post(f"/ingest/v1/swarm/{sid}/members/k1/action", headers=j_hdr, json={"action": "wake", "prompt": "hi"}).status_code == 409

        polled_k = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
        assert len(polled_k) == 1 and polled_k[0]["action"] == "kill_worker"
        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{polled_k[0]['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "member_state": "killed"},
        ).status_code == 200

        # 2) #99-3a: 第 1 代仍 running，第 2 代 stop 已完成清空 active_task_id=None -> 上报第 1 代 ID 绝不能续任务/心跳/租约
        client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "s1", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "Stop lease fence"},
        )
        t_s1_gen1 = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]
        assert client.post(
            "/ingest/v1/leases/acquire",
            headers=j_hdr,
            json={
                "resource_key": "custom:dev-laptop:v8-stop-slot",
                "holder": f"swarm:{sid}:s1",
                "node_id": "dev-laptop",
                "project": "matrix",
                "task": "v8 stop lease test",
                "ttl_sec": 1800,
            },
        ).status_code == 200

        assert client.post(f"/ingest/v1/swarm/{sid}/members/s1/action", headers=j_hdr, json={"action": "stop"}).status_code == 200
        t_s1_stop = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]
        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_s1_stop}/result",
            headers=j_hdr,
            json={"status": "succeeded", "member_state": "stopped"},
        ).status_code == 200

        now_base = int(time.time())

        async def _age_gen1_after_stop() -> None:
            db = app.state.db
            await db.execute("UPDATE swarm_tasks SET expires_at = ? WHERE task_id = ?", (now_base + 15, t_s1_gen1))
            await db.execute("UPDATE swarm_members SET heartbeat_at = ? WHERE swarm_id = ? AND name = 's1'", (now_base - 181, sid))
            await db.execute(
                "UPDATE resource_leases SET expires_at = ? WHERE holder = ? AND status = 'active'",
                (now_base + 12, f"swarm:{sid}:s1"),
            )
            await db.commit()

        client.portal.call(_age_gen1_after_stop)
        client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=j_hdr,
            json={"timeout_sec": 0.01, "active_members": [{"swarm_id": sid, "member_name": "s1", "task_id": t_s1_gen1}]},
        )

        async def _check_gen1_not_renewed() -> tuple[int, int, int]:
            db = app.state.db
            async with db.execute("SELECT expires_at FROM swarm_tasks WHERE task_id = ?", (t_s1_gen1,)) as ct:
                t_exp = int((await ct.fetchone())["expires_at"])
            async with db.execute("SELECT heartbeat_at FROM swarm_members WHERE swarm_id = ? AND name = 's1'", (sid,)) as cm:
                m_hb = int((await cm.fetchone())["heartbeat_at"])
            async with db.execute("SELECT expires_at FROM resource_leases WHERE holder = ? AND status = 'active'", (f"swarm:{sid}:s1",)) as cl:
                l_exp = int((await cl.fetchone())["expires_at"])
            return t_exp, m_hb, l_exp

        t_exp_after, m_hb_after, l_exp_after = client.portal.call(_check_gen1_not_renewed)
        assert t_exp_after == now_base + 15
        assert m_hb_after == now_base - 181
        assert l_exp_after == now_base + 12

        # 3) #99-3b: 第 1 代 refresh_diff 在切模至第 2 代后，调用 /progress(working) 必须 409，绝不能覆盖新句柄和 head_commit
        assert client.post(f"/ingest/v1/swarm/{sid}/members/s1/action", headers=j_hdr, json={"action": "refresh_diff"}).status_code == 200
        t_rd_old = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]
        assert client.patch(
            f"/ingest/v1/swarm/{sid}/members/s1",
            headers=j_hdr,
            json={"action": "model", "provider_model": "claude/claude-opus-5-6@max"},
        ).status_code == 200
        t_sw2 = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]
        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_sw2}/progress",
            headers=j_hdr,
            json={"state": "working", "driver_session_id": "claude_new_sess", "head_commit": "new_head_sha"},
        ).status_code == 200
        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_rd_old}/progress",
            headers=j_hdr,
            json={"state": "working", "driver_session_id": "stale_rd_sess", "head_commit": "stale_rd_sha"},
        ).status_code == 409
        s1_chk = client.get(f"/ingest/v1/swarm/{sid}?member=s1", headers=j_hdr).json()["members"][0]
        assert s1_chk["driver_session_id"] == "claude_new_sess" and s1_chk["head_commit"] == "new_head_sha"

        # 4) #99-6: 100 条短点名 max_bytes=1024 /wait <= 1024 B；900B meta GET/wait <= 1024 B；13500B meta 默认 /wait <= 24576 B
        sid_100 = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V8 100 Short", "project": "matrix", "home_node": "dev-laptop"},
        ).json()["swarm"]["swarm_id"]
        client.post(f"/ingest/v1/swarm/{sid_100}/members", headers=j_hdr, json={"name": "audit", "role": "verifier", "driver": "attach"})
        for i in range(1, 101):
            client.post(f"/ingest/v1/swarm/{sid_100}/messages", headers=j_hdr, json={"author": "coordinator", "text": f"@audit ping {i}"})
        w100_res = client.post(
            f"/ingest/v1/swarm/{sid_100}/wait",
            headers=j_hdr,
            json={"member_name": "audit", "since": 0, "mentions_only": True, "timeout_sec": 0.05, "max_bytes": 1024},
        )
        assert w100_res.status_code == 200 and w100_res.json()["woke"] is True
        assert len(w100_res.content) <= 1024, f"100 short mentions /wait exceeded 1024 B: {len(w100_res.content)} B"

        sid_m900 = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V8 Meta 900", "project": "matrix", "home_node": "dev-laptop"},
        ).json()["swarm"]["swarm_id"]
        client.post(f"/ingest/v1/swarm/{sid_m900}/members", headers=j_hdr, json={"name": "audit", "role": "verifier", "driver": "attach"})
        client.post(
            f"/ingest/v1/swarm/{sid_m900}/messages",
            headers=j_hdr,
            json={"author": "coordinator", "text": "@audit short", "meta": {"description": "M" * 900}},
        )
        g900_res = client.get(f"/ingest/v1/swarm/{sid_m900}/messages?since=0&max_bytes=1024", headers=j_hdr)
        w900_res = client.post(
            f"/ingest/v1/swarm/{sid_m900}/wait",
            headers=j_hdr,
            json={"member_name": "audit", "since": 0, "mentions_only": True, "timeout_sec": 0.05, "max_bytes": 1024},
        )
        assert g900_res.status_code == 200 and len(g900_res.content) <= 1024, f"900B meta GET: {len(g900_res.content)} B"
        assert w900_res.status_code == 200 and len(w900_res.content) <= 1024, f"900B meta /wait: {len(w900_res.content)} B"

        sid_m13k = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V8 Meta 13500", "project": "matrix", "home_node": "dev-laptop"},
        ).json()["swarm"]["swarm_id"]
        client.post(f"/ingest/v1/swarm/{sid_m13k}/members", headers=j_hdr, json={"name": "audit", "role": "verifier", "driver": "attach"})
        client.post(
            f"/ingest/v1/swarm/{sid_m13k}/messages",
            headers=j_hdr,
            json={"author": "coordinator", "text": "@audit big meta", "meta": {"description": "D" * 13500}},
        )
        w13k_res = client.post(
            f"/ingest/v1/swarm/{sid_m13k}/wait",
            headers=j_hdr,
            json={"member_name": "audit", "since": 0, "mentions_only": True, "timeout_sec": 0.05, "max_bytes": 24576},
        )
        assert w13k_res.status_code == 200 and len(w13k_res.content) <= 24576, f"13500B meta /wait: {len(w13k_res.content)} B"


def test_review_v9_kill_cleanup_retry_task_id_required_heartbeat_and_32_long_mentions_budget(tmp_path: Path) -> None:
    """回归 #103 Hub 阻断项与预算项：
    1) #103-3: kill_worker 为 queued/succeeded 时重复 kill 幂等不重复入队；kill_worker 为 failed/expired 时重复 kill 重新入队可被 poll 领取；
    2) #103-5: 旧 spawn 与新 switch 同时 running 时，省略 task_id 的 active_members 心跳绝不能刷席位心跳或续资源租约；
    3) #103-6: 32 个 22 字符昵称 attach 成员单条 @all 点名，max_bytes=1024 下 GET 与 /wait 均严格 <= 1024 B。
    """
    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)
    with TestClient(app) as client:
        j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        client.post(
            "/ingest/v1/swarm/models",
            headers=j_hdr,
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
                        "provider": "claude",
                        "family": "claude",
                        "driver": "paseo",
                        "default_model": "claude-opus-5-6@max",
                        "models": ["claude-opus-5-6@max"],
                        "status": "available",
                    },
                ],
            },
        )
        sid = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V9 Hub", "project": "matrix", "home_node": "dev-laptop"},
        ).json()["swarm"]["swarm_id"]

        # 1) #103-3: kill_worker queued 幂等 -> failed 可重试 -> expired 可重试 -> succeeded 幂等
        client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "kr1", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "kill retry"},
        )
        assert client.patch(f"/ingest/v1/swarm/{sid}/members/kr1", headers=j_hdr, json={"action": "kill", "force": True}).status_code == 200
        # queued 期间重复 kill 仅保留 1 条
        assert client.patch(f"/ingest/v1/swarm/{sid}/members/kr1", headers=j_hdr, json={"action": "kill", "force": True}).status_code == 200
        p1 = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
        assert len(p1) == 1 and p1[0]["action"] == "kill_worker"
        # 报 failed 后重复 kill -> 必须重新入队 kill_worker！
        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{p1[0]['task_id']}/result",
            headers=j_hdr,
            json={"status": "failed", "message": "transient cleanup error"},
        ).status_code == 200
        assert client.patch(f"/ingest/v1/swarm/{sid}/members/kr1", headers=j_hdr, json={"action": "kill", "force": True}).status_code == 200
        p2 = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
        assert len(p2) == 1 and p2[0]["action"] == "kill_worker" and p2[0]["task_id"] != p1[0]["task_id"]

        # 将 p2 置为过期后重复 kill -> 同样重新入队 kill_worker！
        now_k = int(time.time())

        async def _expire_kill_task() -> None:
            await app.state.db.execute("UPDATE swarm_tasks SET expires_at = ? WHERE task_id = ?", (now_k - 5, p2[0]["task_id"]))
            await app.state.db.commit()

        client.portal.call(_expire_kill_task)
        assert client.patch(f"/ingest/v1/swarm/{sid}/members/kr1", headers=j_hdr, json={"action": "kill", "force": True}).status_code == 200
        p3 = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"]
        assert len(p3) == 1 and p3[0]["action"] == "kill_worker" and p3[0]["task_id"] != p2[0]["task_id"]

        # 报 succeeded 后再重复 kill -> 幂等不重复入队
        assert client.post(
            f"/ingest/v1/swarm/daemon/tasks/{p3[0]['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "member_state": "killed"},
        ).status_code == 200
        assert client.patch(f"/ingest/v1/swarm/{sid}/members/kr1", headers=j_hdr, json={"action": "kill", "force": True}).status_code == 200
        assert client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"] == []

        # 2) #103-5: 旧 spawn 与新 switch 同时 running，省略 task_id 的心跳绝不能刷新席位心跳或续资源租约
        client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "hb1", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "hb strict"},
        )
        _t_sp = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]
        client.patch(
            f"/ingest/v1/swarm/{sid}/members/hb1",
            headers=j_hdr,
            json={"action": "model", "provider_model": "claude/claude-opus-5-6@max"},
        )
        t_sw = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]["task_id"]
        assert client.post(
            "/ingest/v1/leases/acquire",
            headers=j_hdr,
            json={
                "resource_key": "custom:dev-laptop:v9-hb-slot",
                "holder": f"swarm:{sid}:hb1",
                "node_id": "dev-laptop",
                "project": "matrix",
                "task": "v9 hb test",
                "ttl_sec": 1800,
            },
        ).status_code == 200
        now_hb = int(time.time())

        async def _age_hb1() -> None:
            db = app.state.db
            await db.execute("UPDATE swarm_tasks SET expires_at = ? WHERE task_id = ?", (now_hb + 15, t_sw))
            await db.execute("UPDATE swarm_members SET heartbeat_at = ? WHERE swarm_id = ? AND name = 'hb1'", (now_hb - 181, sid))
            await db.execute("UPDATE resource_leases SET expires_at = ? WHERE holder = ? AND status = 'active'", (now_hb + 12, f"swarm:{sid}:hb1"))
            await db.commit()

        client.portal.call(_age_hb1)
        # 省略 task_id 上报 -> 任务 TTL、席位心跳、资源租约均不得续期！
        client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=j_hdr,
            json={"timeout_sec": 0.01, "active_members": [{"swarm_id": sid, "member_name": "hb1"}]},
        )

        async def _read_hb1() -> tuple[int, int, int]:
            db = app.state.db
            async with db.execute("SELECT expires_at FROM swarm_tasks WHERE task_id = ?", (t_sw,)) as ct:
                te = int((await ct.fetchone())["expires_at"])
            async with db.execute("SELECT heartbeat_at FROM swarm_members WHERE swarm_id = ? AND name = 'hb1'", (sid,)) as cm:
                mh = int((await cm.fetchone())["heartbeat_at"])
            async with db.execute("SELECT expires_at FROM resource_leases WHERE holder = ? AND status = 'active'", (f"swarm:{sid}:hb1",)) as cl:
                le = int((await cl.fetchone())["expires_at"])
            return te, mh, le

        assert client.portal.call(_read_hb1) == (now_hb + 15, now_hb - 181, now_hb + 12)

        # 3) #103-6: 32 个 22 字符昵称 attach 成员，单条 @all 全员点名，max_bytes=1024 时 GET 与 /wait 均 <= 1024 B
        sid_32 = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V9 32 Long Mentions", "project": "matrix", "home_node": "dev-laptop"},
        ).json()["swarm"]["swarm_id"]
        long_names = [f"peer_handle_long_n{i:04d}" for i in range(32)]  # 22 chars each
        for nm in long_names:
            assert len(nm) == 22
            assert client.post(
                f"/ingest/v1/swarm/{sid_32}/members",
                headers=j_hdr,
                json={"name": nm, "role": "verifier", "driver": "attach"},
            ).status_code == 200
        assert client.post(
            f"/ingest/v1/swarm/{sid_32}/messages",
            headers=j_hdr,
            json={"author": "coordinator", "text": "@all broadcast check"},
        ).status_code == 200
        g32 = client.get(f"/ingest/v1/swarm/{sid_32}/messages?since=0&max_bytes=1024", headers=j_hdr)
        w32 = client.post(
            f"/ingest/v1/swarm/{sid_32}/wait",
            headers=j_hdr,
            json={"member_name": long_names[0], "since": 0, "mentions_only": True, "timeout_sec": 0.05, "max_bytes": 1024},
        )
        assert g32.status_code == 200 and len(g32.content) <= 1024, f"32 mentions GET: {len(g32.content)} B"
        assert w32.status_code == 200 and len(w32.content) <= 1024, f"32 mentions /wait: {len(w32.content)} B"


def test_review_v10_relay_task_id_fence_33rd_prefix_mention_and_spawn_brief_seq(tmp_path: Path) -> None:
    """回归 #107 Hub 项：
    1) #107-1: POST /messages 携带已被 stop/切换取代的 task_id 时在写事务内返回 409 TASK_SUPERSEDED；
    2) #107-4: 32 个 attach + 1 个受管成员同前缀 (worker-1..33)，9700 汉字加末尾 @worker 前缀点名后再发 15 条普通帖 -> delta 保留 worker-33 命中且提示词包含该楼；
    3) #107-other: 29427B 长 brief 入队 spawn_worker 自动下发 brief_seq，配合真实 cold 折叠消息仍精准提示 read_board(seq=<N>, full=true)。
    """
    _, _msd = load_sdk_modules()

    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)
    with TestClient(app) as client:
        j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
        client.post(
            "/ingest/v1/swarm/models",
            headers=j_hdr,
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
                    }
                ],
            },
        )
        sid = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V10 Hub", "project": "matrix", "home_node": "dev-laptop"},
        ).json()["swarm"]["swarm_id"]

        # 1) #107-1 & #107-other: 29427 B 长 brief 派单自动附带 brief_seq，且 stop 后携带旧 task_id 代发帖返回 409
        long_brief_29k = "START_V10 " + ("令" * 9795) + " END_V10"
        assert len(long_brief_29k.encode("utf-8")) >= 29400
        client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=j_hdr,
            json={"name": "audit", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": long_brief_29k},
        )
        sp_task = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]
        assert sp_task["params"]["brief_seq"] == 1
        cold_res = client.get(
            f"/ingest/v1/swarm/{sid}/messages?since=0&limit=10&max_bytes=8192&member_name=audit&mode=cold",
            headers=j_hdr,
        ).json()
        assert cold_res["messages"][0]["truncated"] is True
        boot_txt = _msd.build_worker_bootstrap_prompt(
            sp_task["params"],
            sid,
            board_messages=cold_res["messages"],
            head_seq=cold_res["head"],
            compact_seq=cold_res["compact_seq"],
        )
        assert "read_board(seq=1, full=true)" in boot_txt
        assert "END_V10" in boot_txt and "post_message" in boot_txt

        # 有效 task_id 发帖 200；执行 stop 后再用旧 task_id 发帖 -> 409 TASK_SUPERSEDED！
        assert client.post(
            f"/ingest/v1/swarm/{sid}/messages",
            headers=j_hdr,
            json={"author": "audit", "text": "valid relay", "task_id": sp_task["task_id"]},
        ).status_code == 200
        client.post(f"/ingest/v1/swarm/{sid}/members/audit/action", headers=j_hdr, json={"action": "stop"})
        st_task = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{st_task['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "member_state": "stopped"},
        )
        stale_post = client.post(
            f"/ingest/v1/swarm/{sid}/messages",
            headers=j_hdr,
            json={"author": "audit", "text": "stale relay after stop", "task_id": sp_task["task_id"]},
        )
        assert stale_post.status_code == 409

        # 2) #107-4: 32 个 attach (worker-1..32) + 1 个受管 (worker-33)，第 2 帖 9700 汉字 + 末尾 @worker 前缀点名，再发 15 条普通帖
        sid_p = client.post(
            "/ingest/v1/swarm",
            headers=j_hdr,
            json={"title": "V10 Prefix 33", "project": "matrix", "home_node": "dev-laptop"},
        ).json()["swarm"]["swarm_id"]
        for i in range(1, 33):
            client.post(f"/ingest/v1/swarm/{sid_p}/members", headers=j_hdr, json={"name": f"worker-{i}", "role": "verifier", "driver": "attach"})
        client.post(
            f"/ingest/v1/swarm/{sid_p}/members",
            headers=j_hdr,
            json={"name": "worker-33", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "direct #1"},
        )
        t_w33 = client.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01}).json()["tasks"][0]
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{t_w33['task_id']}/result",
            headers=j_hdr,
            json={"status": "succeeded", "driver_session_id": "s_w33", "last_seen_seq": 1, "member_state": "waiting"},
        )
        # 第 2 帖：9700 汉字 + 末尾 @worker 前缀点名（展开后 worker-33 位于第 33 位），随后再发 15 条普通帖 #3..#17
        client.post(
            f"/ingest/v1/swarm/{sid_p}/messages",
            headers=j_hdr,
            json={"author": "coordinator", "text": ("审" * 9700) + " @worker"},
        )
        for k in range(15):
            client.post(f"/ingest/v1/swarm/{sid_p}/messages", headers=j_hdr, json={"author": "coordinator", "text": f"ordinary chat {k}"})

        delta_33 = client.get(
            f"/ingest/v1/swarm/{sid_p}/messages?since=1&member_name=worker-33&mode=delta",
            headers=j_hdr,
        ).json()
        m2 = next(m for m in delta_33["messages"] if int(m["seq"]) == 2)
        assert "worker-33" in m2["mentions"] and m2.get("targeted_viewer") is True
        wake_p_33 = _msd.build_worker_wakeup_prompt(
            sid_p,
            "worker-33",
            delta_33["messages"],
            since_seq=1,
            head_seq=delta_33["head"],
            trigger_seq=0,
        )
        assert "#2 [main] coordinator:" in wake_p_33


def test_review_v11_lock_resampled_relay_expiry_and_cross_daemon_kill_retry_persistence(tmp_path: Path) -> None:
    """回归 #111-3② 与 #111-4：
    1) #111-4: 持有写锁使带有效 task_id 的 POST /messages 在到期前排队、到期后释放写锁 -> 写事务内重读时间后返回 409，板头保持 1 不变；
    2) #111-3②: 首启交接后首次 kill delete 失败并持久化待清理句柄，更换新 daemon 实例重试 kill -> Hub 下发持久化句柄并完成 delete。
    """
    import asyncio as _aio
    from httpx import ASGITransport, AsyncClient

    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    async def _run_v11() -> None:
        async with app.router.lifespan_context(app):
            j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
                await ac.post(
                    "/ingest/v1/swarm/models",
                    headers=j_hdr,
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
                            }
                        ],
                    },
                )
                sid = (
                    await ac.post(
                        "/ingest/v1/swarm",
                        headers=j_hdr,
                        json={"title": "V11 Lock Expiry", "project": "matrix", "home_node": "dev-laptop"},
                    )
                ).json()["swarm"]["swarm_id"]
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "audit", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "go"},
                )
                sp_task = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                tid_sp = sp_task["task_id"]

                # 将任务到期设为当前整秒 + 1，持有写锁排队 POST /messages，跨过到期秒后释放写锁 -> 必须返回 409 且 head 仍为 1！
                now_s = int(time.time())
                await app.state.db.execute("UPDATE swarm_tasks SET expires_at = ? WHERE task_id = ?", (now_s + 1, tid_sp))
                await app.state.db.commit()

                bus = app.state.swarm_bus
                hold_entered = _aio.Event()
                release_lock = _aio.Event()

                async def _holder() -> None:
                    async with bus.write_lock:
                        hold_entered.set()
                        await release_lock.wait()

                holder_t = _aio.create_task(_holder())
                await hold_entered.wait()
                post_t = _aio.create_task(
                    ac.post(
                        f"/ingest/v1/swarm/{sid}/messages",
                        headers=j_hdr,
                        json={"author": "audit", "text": "queued before expiry", "task_id": tid_sp},
                    )
                )
                await _aio.sleep(0.05)
                while int(time.time()) < now_s + 1:
                    await _aio.sleep(0.05)
                release_lock.set()
                await holder_t
                post_res = await post_t
                assert post_res.status_code == 409
                board_chk = (await ac.get(f"/ingest/v1/swarm/{sid}/messages?since=0", headers=j_hdr)).json()
                assert board_chk["head"] == 1

                # #111-3②: 首启未上报 progress 时被 kill，首次 kill_worker 拿到交接句柄 new_sid_persist 但 delete 失败上报 pending_cleanup_targets；
                # 随后重复 kill 时，新入队的 kill_worker 参数必须自动携带 driver_session_id='new_sid_persist' 供新 daemon 实例完成清理！
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_persist", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "persist"},
                )
                _t_sp_p = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_persist", headers=j_hdr, json={"action": "kill", "force": True})
                k_task_1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert k_task_1["params"]["driver_session_id"] is None
                # Daemon 1 交接得到 new_sid_persist 但 delete 超时失败并上报待清理目标
                r_fail = await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{k_task_1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "message": "Task timed out (action=kill_worker)",
                        "driver_session_id": "new_sid_persist",
                        "data": {
                            "pending_cleanup_targets": [
                                {"driver": "paseo", "driver_session_id": "new_sid_persist", "repo_root": "/tmp/r"}
                            ]
                        },
                    },
                )
                assert r_fail.status_code == 200
                # 重复 kill -> 新 daemon 实例 poll 到的重试任务参数已持久化携带 new_sid_persist！
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_persist", headers=j_hdr, json={"action": "kill", "force": True})
                k_task_2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert k_task_2["params"]["driver_session_id"] == "new_sid_persist"
                assert k_task_2["params"]["pending_cleanup_targets"][0]["driver_session_id"] == "new_sid_persist"

    _aio.run(_run_v11())


def test_review_v12_late_uncleaned_retry_and_stop_then_kill_session_preservation(tmp_path: Path) -> None:
    """回归 #115-1..4 Hub 端闭环：
    1) #115-1: kill_worker 先报 succeeded（空删除列表），随后迟到 spawn_worker 自回收 delete 超时报 failed + pending_cleanup_targets -> 重复强制 kill 必须重新入队 kill_worker 并携带该句柄；真实删除上报 deleted_session_ids 后再次 kill 保持幂等 0 项；
    2) #115-3: 首启交接给 stop_worker 上报 stopped_session_ids + driver_session_id 后，成员 driver_session_id 已写入且后续 kill_worker 自动携带该句柄而非视为已清理；
    3) #115-2②: cwd_invalid=true 的失败回执回填 driver_session_id 时严禁把无效 worktree_path 写入成员表或重试参数。
    """
    import asyncio as _aio
    from httpx import ASGITransport, AsyncClient

    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    async def _run_v12() -> None:
        async with app.router.lifespan_context(app):
            j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
                await ac.post(
                    "/ingest/v1/swarm/models",
                    headers=j_hdr,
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
                            }
                        ],
                    },
                )
                sid = (
                    await ac.post(
                        "/ingest/v1/swarm",
                        headers=j_hdr,
                        json={"title": "V12 Session Ledger", "project": "matrix", "home_node": "dev-laptop"},
                    )
                ).json()["swarm"]["swarm_id"]

                # ---------- 1) #115-1: 晚于 kill succeeded 的未清目标必须支持强制 kill 重试 ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_late", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "go"},
                )
                t_sp_late = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_late", headers=j_hdr, json={"action": "kill", "force": True})
                t_k_early = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                # 首次 kill 先报 succeeded（此时尚未删到任何会话）
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_k_early['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "member_state": "killed", "data": {"deleted_session_ids": [], "cleaned_session_ids": []}},
                )
                # 随后首启自回收 delete 超时，上报句柄与 pending_cleanup_targets（且测试 #115-2② cwd_invalid 不回填非法路径）
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_sp_late['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver_session_id": "sid_after_kill_ok",
                        "worktree_path": "/bad/unmanaged/path",
                        "data": {
                            "cwd_invalid": True,
                            "pending_cleanup_targets": [
                                {
                                    "driver": "paseo",
                                    "driver_session_id": "sid_after_kill_ok",
                                    "worktree_path": "/bad/unmanaged/path",
                                    "cwd_invalid": True,
                                }
                            ],
                        },
                    },
                )
                # 重复强制 kill -> Hub 必须识别出晚于成功回执的未清句柄并重新入队 1 项（且绝不下发无效 worktree_path）！
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_late", headers=j_hdr, json={"action": "kill", "force": True})
                retry_tasks = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"]
                assert len(retry_tasks) == 1
                assert retry_tasks[0]["params"]["driver_session_id"] == "sid_after_kill_ok"
                assert retry_tasks[0]["params"]["worktree_path"] is None
                assert retry_tasks[0]["params"]["pending_cleanup_targets"][0]["worktree_path"] is None
                # 真实删除成功后再次 kill 保持幂等 0 项
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{retry_tasks[0]['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "member_state": "killed", "data": {"deleted_session_ids": ["sid_after_kill_ok"]}},
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_late", headers=j_hdr, json={"action": "kill", "force": True})
                assert (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"] == []

                # ---------- 2) #115-3: stop 交接句柄后成员表保留 driver_session_id，随后 kill 下发该句柄 ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_st_k", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "go"},
                )
                _t_sp_s = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(f"/ingest/v1/swarm/{sid}/members/m_st_k/action", headers=j_hdr, json={"action": "stop"})
                t_stop = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_stop['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "stopped",
                        "driver_session_id": "sid_stopped_keep",
                        "worktree_path": "/tmp/valid_wt",
                        "data": {
                            "stopped_session_ids": ["sid_stopped_keep"],
                            "pending_cleanup_targets": [
                                {"driver": "paseo", "driver_session_id": "sid_stopped_keep", "worktree_path": "/tmp/valid_wt", "stopped": True}
                            ],
                        },
                    },
                )
                sw_snap = (await ac.get(f"/ingest/v1/swarm/{sid}", headers=j_hdr)).json()
                m_st_row = next(m for m in sw_snap["members"] if m["name"] == "m_st_k")
                assert m_st_row["driver_session_id"] == "sid_stopped_keep"
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_st_k", headers=j_hdr, json={"action": "kill", "force": True})
                t_kill_after_stop = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert t_kill_after_stop["params"]["driver_session_id"] == "sid_stopped_keep"
                assert t_kill_after_stop["params"]["pending_cleanup_targets"][0]["driver_session_id"] == "sid_stopped_keep"

    _aio.run(_run_v12())


def test_review_v13_model_switch_stop_fencing_per_driver_cleanup_and_current_gen_bad_cwd(tmp_path: Path) -> None:
    """回归 #119-1..3 全链路闭环：
    1) #119-1: Codex A 完成后切 Claude B，B 在途时 stop -> stop 回执若误带旧代 A 被拦截、上报 B 则绑定 B，缺失时留空，后续 wake 绝不把 A 派给 Claude；
    2) #119-2: Paseo A -> CLI B、CLI A -> Paseo B、纯 CLI 带会话 ID 连续 3 次 kill、请求 Paseo 降级 CLI 后 2 次 kill -> 按实际驱动精确清理且已完成目标绝不重复入队；
    3) #119-3: 首启仍为当前代时上报 failed + cwd_invalid=true + 非空无效路径 -> 成员表与后续 kill 顶层/条目均过滤无效路径。
    """
    import asyncio as _aio
    from httpx import ASGITransport, AsyncClient

    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    async def _run_v13() -> None:
        async with app.router.lifespan_context(app):
            j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
                await ac.post(
                    "/ingest/v1/swarm/models",
                    headers=j_hdr,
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
                                "provider": "claude",
                                "family": "claude",
                                "driver": "paseo",
                                "default_model": "claude-opus-5-5@max",
                                "models": ["claude-opus-5-5@max"],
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
                sid = (
                    await ac.post(
                        "/ingest/v1/swarm",
                        headers=j_hdr,
                        json={"title": "V13 Multi-Driver & Switch", "project": "matrix", "home_node": "dev-laptop"},
                    )
                ).json()["swarm"]["swarm_id"]

                # ---------- 1) #119-1: Codex A -> switch Claude B -> stop: 旧代 A 绝不可重新绑定给 Claude ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_sw", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "a"},
                )
                t1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t1['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "paseo", "driver_session_id": "sid-codex-A", "member_state": "waiting"},
                )
                await ac.patch(
                    f"/ingest/v1/swarm/{sid}/members/m_sw",
                    headers=j_hdr,
                    json={"action": "model", "provider_model": "claude/claude-opus-5-5@max", "force": True},
                )
                _t2_sw = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(f"/ingest/v1/swarm/{sid}/members/m_sw/action", headers=j_hdr, json={"action": "stop"})
                t3_stop = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert t3_stop["params"]["driver_session_id"] is None
                assert t3_stop["params"]["min_resumable_seq"] == _t2_sw["task_seq"]
                # 即使旧客户端误在 stop 回执上报旧代 sid-codex-A (resumable_task_seq=1)，Hub 亦必须拒绝绑定！
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t3_stop['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "stopped",
                        "driver_session_id": "sid-codex-A",
                        "data": {
                            "stopped_session_ids": ["sid-codex-A"],
                            "resumable_task_seq": t1["task_seq"],
                            "resumable_provider_model": "codex/gpt-6.3-astra@max",
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/members/m_sw/action", headers=j_hdr, json={"action": "wake", "text": "go claude"})
                t4_wake = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert "claude" in t4_wake["params"]["provider_model"]
                assert t4_wake["params"]["driver_session_id"] is None

                # ---------- 2) #119-2a/b: Paseo A -> CLI B 跨驱动历史句柄保留各自真实 driver ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_p2c", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "p"},
                )
                tp1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tp1['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "paseo", "driver_session_id": "paseo-A", "member_state": "waiting"},
                )
                await ac.patch(
                    f"/ingest/v1/swarm/{sid}/members/m_p2c",
                    headers=j_hdr,
                    json={"action": "model", "provider_model": "antigravity/gemini-4-neon-xhigh", "force": True},
                )
                tp2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tp2['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "cli", "driver_session_id": "cli-B", "worktree_path": "/tmp/wt_p2c", "member_state": "waiting"},
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_p2c", headers=j_hdr, json={"action": "kill", "force": True})
                tk_p2c = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                by_sid = {pt["driver_session_id"]: pt["driver"] for pt in tk_p2c["params"]["pending_cleanup_targets"]}
                assert by_sid == {"paseo-A": "paseo", "cli-B": "cli"}
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tk_p2c['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "killed",
                        "data": {
                            "deleted_session_ids": ["paseo-A"],
                            "cleaned_cli_session_ids": ["cli-B"],
                            "cleaned_worktree_keys": ["/tmp/wt_p2c|"],
                        },
                    },
                )
                # 已完成的目标再次 kill 绝不再入队！
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_p2c", headers=j_hdr, json={"action": "kill", "force": True})
                assert (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"] == []

                # ---------- 3) #119-2c/d: 请求 Paseo 实际降级 CLI 带会话 ID，连续三次 kill 仅首轮入队 1 项 ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_fb_cli", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "fb"},
                )
                tfb1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tfb1['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "cli", "driver_session_id": "cli-fb-sid", "worktree_path": "/tmp/wt_fb", "member_state": "waiting"},
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_fb_cli", headers=j_hdr, json={"action": "kill", "force": True})
                tk_fb1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert tk_fb1["params"]["driver"] == "cli"
                assert tk_fb1["params"]["pending_cleanup_targets"][0]["driver"] == "cli"
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tk_fb1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "killed",
                        "data": {"deleted_session_ids": [], "cleaned_cli_session_ids": ["cli-fb-sid"], "cleaned_worktree_keys": ["/tmp/wt_fb|"]},
                    },
                )
                for _ in range(2):
                    await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_fb_cli", headers=j_hdr, json={"action": "kill", "force": True})
                    assert (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"] == []

                # ---------- 4) #119-3: 首启仍为当前代时上报 failed + cwd_invalid=true + 非空无效路径 -> 成员表与后续 kill 顶层参数均置空 ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_cur_bad", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "bad"},
                )
                t_cur_sp = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_cur_sp['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "paseo",
                        "driver_session_id": "sid_cur_bad",
                        "worktree_path": "/bad/current/gen/path",
                        "branch_name": "swarm/bad/br",
                        "data": {
                            "cwd_invalid": True,
                            "pending_cleanup_targets": [
                                {"driver": "paseo", "driver_session_id": "sid_cur_bad", "worktree_path": "/bad/current/gen/path", "cwd_invalid": True}
                            ],
                        },
                    },
                )
                snap_bad = (await ac.get(f"/ingest/v1/swarm/{sid}", headers=j_hdr)).json()
                m_bad_row = next(m for m in snap_bad["members"] if m["name"] == "m_cur_bad")
                assert m_bad_row["worktree_path"] is None
                assert m_bad_row["driver_session_id"] is None
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_cur_bad", headers=j_hdr, json={"action": "kill", "force": True})
                tk_bad = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert tk_bad["params"]["driver_session_id"] == "sid_cur_bad"
                assert tk_bad["params"]["worktree_path"] is None
                assert tk_bad["params"]["branch_name"] is None
                assert tk_bad["params"]["pending_cleanup_targets"][0]["worktree_path"] is None

    _aio.run(_run_v13())


def test_review_v14_repeated_stop_seq_preservation_and_driver_downgrade_handle_isolation(tmp_path: Path) -> None:
    """回归 #123-1..2 Hub 端闭环：
    1) #123-1: 第 1 代 Codex A 完成 -> 第 2 代 Claude B 完成 -> 第 3 代切回 Codex 尚未领任务即连续两次 stop -> A/B 原执行代际保持 1/2 不被抬高到 4，成员恢复句柄保持 None，后续 wake 下发 None；
    2) #123-2a: 已有 Paseo 句柄 old-codex，wake 降级到 CLI 且退出 1 无新 ID -> 成员表清空 old-codex，下一次 wake 为 cli + None，而后续 kill 待清列表仍保留 (paseo, old-codex)；
    3) #123-2b: Paseo A -> CLI B 后 kill，delete(A) 超时报 failed -> 重试清单绝不多出伪造的 (cli, A)。
    """
    import asyncio as _aio
    from httpx import ASGITransport, AsyncClient

    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    async def _run_v14() -> None:
        async with app.router.lifespan_context(app):
            j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
                await ac.post(
                    "/ingest/v1/swarm/models",
                    headers=j_hdr,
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
                                "provider": "claude",
                                "family": "claude",
                                "driver": "paseo",
                                "default_model": "claude-opus-5-5@max",
                                "models": ["claude-opus-5-5@max"],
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
                sid = (
                    await ac.post(
                        "/ingest/v1/swarm",
                        headers=j_hdr,
                        json={"title": "V14 Seq & Driver Isolation", "project": "matrix", "home_node": "dev-laptop"},
                    )
                ).json()["swarm"]["swarm_id"]

                # ---------- 1) #123-1: Codex A(1) -> Claude B(2) -> Codex(3 未领) -> stop #1(4) -> stop #2(5) -> wake ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_rep_stop", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "g1"},
                )
                tg1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tg1['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "paseo", "driver_session_id": "codex-A", "member_state": "waiting"},
                )
                await ac.patch(
                    f"/ingest/v1/swarm/{sid}/members/m_rep_stop",
                    headers=j_hdr,
                    json={"action": "model", "provider_model": "claude/claude-opus-5-5@max", "force": True},
                )
                tg2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tg2['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "paseo", "driver_session_id": "claude-B", "member_state": "waiting"},
                )
                # 切回 Codex 第 3 代尚未领任务即连续两次 stop
                await ac.patch(
                    f"/ingest/v1/swarm/{sid}/members/m_rep_stop",
                    headers=j_hdr,
                    json={"action": "model", "provider_model": "codex/gpt-6.3-astra@max", "force": True},
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/members/m_rep_stop/action", headers=j_hdr, json={"action": "stop"})
                tst1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert tst1["action"] == "stop_worker"
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tst1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "stopped",
                        "driver_session_id": None,
                        "data": {
                            "stopped_session_ids": ["codex-A", "claude-B"],
                            "pending_cleanup_targets": tst1["params"]["pending_cleanup_targets"],
                        },
                    },
                )
                # 第二次 stop -> A/B 的 task_seq 必须保持 1/2（绝不能变成 4）！
                await ac.post(f"/ingest/v1/swarm/{sid}/members/m_rep_stop/action", headers=j_hdr, json={"action": "stop"})
                tst2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                seqs_in_st2 = {pt["driver_session_id"]: pt["task_seq"] for pt in tst2["params"]["pending_cleanup_targets"]}
                assert seqs_in_st2 == {"codex-A": tg1["task_seq"], "claude-B": tg2["task_seq"]}
                assert tst2["params"]["min_resumable_seq"] > tg2["task_seq"]
                assert tst2["params"]["driver_session_id"] is None

                # ---------- 2) #123-2a: 已有 Paseo old-codex，wake 降级为 CLI 且失败无新 ID -> 清空成员恢复句柄但保留 Paseo 待清项 ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_dg", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "dg"},
                )
                tdg1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tdg1['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "paseo", "driver_session_id": "old-codex", "member_state": "waiting"},
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/members/m_dg/action", headers=j_hdr, json={"action": "wake", "text": "retry on cli"})
                tdg2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tdg2['task_id']}/progress",
                    headers=j_hdr,
                    json={"state": "working", "driver": "cli"},
                )
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tdg2['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "failed", "driver": "cli", "driver_session_id": None, "member_state": "blocked", "block_reason": "error"},
                )
                m_dg_snap = next(m for m in (await ac.get(f"/ingest/v1/swarm/{sid}", headers=j_hdr)).json()["members"] if m["name"] == "m_dg")
                assert m_dg_snap["driver"] == "cli"
                assert m_dg_snap["driver_session_id"] is None
                await ac.post(f"/ingest/v1/swarm/{sid}/members/m_dg/action", headers=j_hdr, json={"action": "wake", "text": "wake 2"})
                tdg3 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert tdg3["params"]["driver"] == "cli"
                assert tdg3["params"]["driver_session_id"] is None
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_dg", headers=j_hdr, json={"action": "kill", "force": True})
                tk_dg = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert [(pt["driver"], pt["driver_session_id"]) for pt in tk_dg["params"]["pending_cleanup_targets"]] == [("paseo", "old-codex")]

                # ---------- 3) #123-2b: Paseo A -> CLI B 后 kill，delete(A) 超时失败 -> 重试清单绝不多出 (cli, A) ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_kf", "role": "verifier", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "kf"},
                )
                tkf1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tkf1['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "paseo", "driver_session_id": "A", "member_state": "waiting"},
                )
                await ac.patch(
                    f"/ingest/v1/swarm/{sid}/members/m_kf",
                    headers=j_hdr,
                    json={"action": "model", "provider_model": "antigravity/gemini-4-neon-xhigh", "force": True},
                )
                tkf2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tkf2['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "cli", "driver_session_id": "B", "member_state": "waiting"},
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_kf", headers=j_hdr, json={"action": "kill", "force": True})
                tkf_kill1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tkf_kill1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "paseo",
                        "driver_session_id": "A",
                        "data": {
                            "primary_target_driver": "paseo",
                            "pending_cleanup_targets": [
                                {"driver": "paseo", "driver_session_id": "A"},
                                {"driver": "cli", "driver_session_id": "B"},
                            ],
                        },
                    },
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_kf", headers=j_hdr, json={"action": "kill", "force": True})
                tkf_kill2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                pairs_kf2 = [(pt["driver"], pt["driver_session_id"]) for pt in tkf_kill2["params"]["pending_cleanup_targets"]]
                assert pairs_kf2 == [("paseo", "A"), ("cli", "B")]

    _aio.run(_run_v14())


def test_review_v15_deleted_sessions_decoupled_from_multiple_failed_worktrees(tmp_path: Path) -> None:
    """回归 #127-2 Hub 端闭环：
    两轮 Paseo A、B 各有独立工作树 wt_A、wt_B；首次 kill 中两个 Paseo 会话 delete 均成功（上报 deleted_session_ids=['A','B']），
    但两处工作树清理均失败 -> 换无本地账本的新 daemon 重试 kill 时，Hub 必须独立保留 wt_A 与 wt_B 两个无会话 ID 工作树目标（且不再重发已删的 A/B 会话 ID）；
    若第二次仅清完 wt_A 仍失败，第三次仍派发 wt_B，全部完成后再次 kill 为 0 项。
    """
    import asyncio as _aio
    from httpx import ASGITransport, AsyncClient

    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    async def _run_v15() -> None:
        async with app.router.lifespan_context(app):
            j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
                await ac.post(
                    "/ingest/v1/swarm/models",
                    headers=j_hdr,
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
                                "provider": "claude",
                                "family": "claude",
                                "driver": "paseo",
                                "default_model": "claude-opus-5-5@max",
                                "models": ["claude-opus-5-5@max"],
                                "status": "available",
                            },
                        ],
                    },
                )
                sid = (
                    await ac.post(
                        "/ingest/v1/swarm",
                        headers=j_hdr,
                        json={"title": "V15 Decoupled Worktrees", "project": "matrix", "home_node": "dev-laptop"},
                    )
                ).json()["swarm"]["swarm_id"]
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_2wt", "role": "author", "workspace_mode": "worktree", "owned_paths": ["a.py"], "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "w1"},
                )
                t1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t1['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "paseo", "driver_session_id": "A", "worktree_path": "/repo/.swarm/wt_A", "branch_name": "swarm/s/wt_A", "member_state": "waiting"},
                )
                await ac.patch(
                    f"/ingest/v1/swarm/{sid}/members/m_2wt",
                    headers=j_hdr,
                    json={"action": "model", "provider_model": "claude/claude-opus-5-5@max", "force": True},
                )
                t2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t2['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "paseo", "driver_session_id": "B", "worktree_path": "/repo/.swarm/wt_B", "branch_name": "swarm/s/wt_B", "member_state": "waiting"},
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_2wt", headers=j_hdr, json={"action": "kill", "force": True})
                tk1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                # 两个 Paseo delete 均成功，但两处工作树清理均失败
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tk1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "cli",
                        "driver_session_id": None,
                        "worktree_path": "/repo/.swarm/wt_B",
                        "branch_name": "swarm/s/wt_B",
                        "data": {
                            "deleted_session_ids": ["A", "B"],
                            "cleaned_worktree_keys": [],
                            "pending_cleanup_targets": [
                                {"driver": "cli", "driver_session_id": "", "worktree_path": "/repo/.swarm/wt_A", "branch_name": "swarm/s/wt_A"},
                                {"driver": "cli", "driver_session_id": "", "worktree_path": "/repo/.swarm/wt_B", "branch_name": "swarm/s/wt_B"},
                            ],
                        },
                    },
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_2wt", headers=j_hdr, json={"action": "kill", "force": True})
                tk2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert tk2["params"]["driver_session_id"] is None
                assert tk2["params"]["driver"] == "cli"
                wt_set = {pt["worktree_path"] for pt in tk2["params"]["pending_cleanup_targets"]}
                assert wt_set == {"/repo/.swarm/wt_A", "/repo/.swarm/wt_B"}
                assert all(not pt["driver_session_id"] for pt in tk2["params"]["pending_cleanup_targets"])

                # 模拟第二次仅清完 wt_A，wt_B 仍失败 -> 第三次仍保留 wt_B！
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tk2['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "cli",
                        "data": {
                            "cleaned_worktree_keys": ["/repo/.swarm/wt_A|swarm/s/wt_A"],
                            "pending_cleanup_targets": [
                                {"driver": "cli", "driver_session_id": "", "worktree_path": "/repo/.swarm/wt_B", "branch_name": "swarm/s/wt_B"}
                            ],
                        },
                    },
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_2wt", headers=j_hdr, json={"action": "kill", "force": True})
                tk3 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert [pt["worktree_path"] for pt in tk3["params"]["pending_cleanup_targets"]] == ["/repo/.swarm/wt_B"]

                # wt_B 最终清理成功后再次 kill 为 0 项
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tk3['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "member_state": "killed", "data": {"cleaned_worktree_keys": ["/repo/.swarm/wt_A|swarm/s/wt_A", "/repo/.swarm/wt_B|swarm/s/wt_B"]}},
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_2wt", headers=j_hdr, json={"action": "kill", "force": True})
                assert (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"] == []

                # #131 边界 ②: 同一路径先后对应两个不同分支 br_A 与 br_B，仅确认清理 br_B 时 Hub 重试必须继续保留 br_A！
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_same_wt_2br", "role": "author", "workspace_mode": "worktree", "owned_paths": ["b.py"], "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "b1"},
                )
                tb1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tb1['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "paseo", "driver_session_id": "s_br1", "worktree_path": "/repo/.swarm/shared_wt", "branch_name": "swarm/s/br_A", "member_state": "waiting"},
                )
                await ac.patch(
                    f"/ingest/v1/swarm/{sid}/members/m_same_wt_2br",
                    headers=j_hdr,
                    json={"action": "model", "provider_model": "claude/claude-opus-5-5@max", "force": True},
                )
                tb2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tb2['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "driver": "paseo", "driver_session_id": "s_br2", "worktree_path": "/repo/.swarm/shared_wt", "branch_name": "swarm/s/br_B", "member_state": "waiting"},
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_same_wt_2br", headers=j_hdr, json={"action": "kill", "force": True})
                tk_br1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tk_br1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "killed",
                        "data": {
                            "deleted_session_ids": ["s_br1", "s_br2"],
                            "cleaned_worktree_keys": ["/repo/.swarm/shared_wt|swarm/s/br_B"],
                        },
                    },
                )
                # 仅清理了 br_B 时，重复 kill 必须继续派发未清理的 br_A！
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_same_wt_2br", headers=j_hdr, json={"action": "kill", "force": True})
                tk_br2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"]
                assert len(tk_br2) == 1
                assert any(pt["branch_name"] == "swarm/s/br_A" for pt in tk_br2[0]["params"]["pending_cleanup_targets"])

    _aio.run(_run_v15())


def test_review_v17_cross_repo_same_branch_and_partial_locked_dir_retry(tmp_path: Path) -> None:
    """回归 #135-1..2 Hub 端闭环：
    1) #135-2: 两个不同仓库 R1、R2 有同名待清分支 swarm/x/same，R1 成功、R2 失败 -> Hub 重试必须下发 cleaned_repo_branches=['/r1|swarm/x/same']，
       且保留 R2 的原始 repo_root='/r2'（绝不把 R2 的分支拼到群默认仓 '/r1' 顶层参数）；
    2) #135-1: 同路径分支 A 成功（仅记录在 cleaned_repo_branches）、目录因 128 locked 未进 cleaned_worktree_keys -> Hub 重试仍保留待清路径供删除目录。
    """
    import asyncio as _aio
    from httpx import ASGITransport, AsyncClient

    cfg = make_test_settings(tmp_path)
    app = create_app(cfg, enable_background_tasks=False)

    async def _run_v17() -> None:
        async with app.router.lifespan_context(app):
            j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
                await ac.post(
                    "/ingest/v1/swarm/models",
                    headers=j_hdr,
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
                            }
                        ],
                    },
                )
                sid = (
                    await ac.post(
                        "/ingest/v1/swarm",
                        headers=j_hdr,
                        json={"title": "V17 Cross-Repo & Partial Dir", "project": "matrix", "home_node": "dev-laptop", "repo_root": "/repo_r1"},
                    )
                ).json()["swarm"]["swarm_id"]

                # ---------- 1) #135-2: 跨仓同名分支 R1 成功、R2 失败 ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_xrepo", "role": "author", "workspace_mode": "worktree", "owned_paths": ["x.py"], "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "xr"},
                )
                _t_sp = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_xrepo", headers=j_hdr, json={"action": "kill", "force": True})
                tk1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                # 首次 kill 也必须包含 cleaned_repo_branches 字段（空列表）
                assert tk1["params"]["cleaned_repo_branches"] == []
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tk1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "cli",
                        "data": {
                            "cleaned_worktree_keys": [f"/tmp/fake_wt_{sid}"],
                            "cleaned_repo_branches": [f"/repo_r1|swarm/{sid}/m_xrepo", "/repo_r1|swarm/x/same"],
                            "pending_cleanup_targets": [
                                {"driver": "cli", "driver_session_id": "", "worktree_path": None, "branch_name": "swarm/x/same", "repo_root": "/repo_r1"},
                                {"driver": "cli", "driver_session_id": "", "worktree_path": None, "branch_name": "swarm/x/same", "repo_root": "/repo_r2"},
                            ],
                        },
                    },
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_xrepo", headers=j_hdr, json={"action": "kill", "force": True})
                tk2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert tk2["params"]["cleaned_repo_branches"] == sorted([f"/repo_r1|swarm/{sid}/m_xrepo", "/repo_r1|swarm/x/same"])
                # 顶层绝不能把异仓 R2 的分支拼到群默认仓 /repo_r1！
                assert tk2["params"]["branch_name"] is None
                assert tk2["params"]["pending_cleanup_targets"] == [
                    {
                        "driver": "cli",
                        "driver_session_id": "",
                        "worktree_path": None,
                        "branch_name": "swarm/x/same",
                        "repo_root": "/repo_r2",
                        "cwd_invalid": False,
                        "task_seq": 0,
                        "provider_model": "",
                        "model_family": "",
                    }
                ]

                # ---------- 2) #135-1: 分支 A 已清但锁定目录未清 -> 重试仍完整保留 worktree_path ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_lockdir", "role": "author", "workspace_mode": "worktree", "owned_paths": ["y.py"], "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "ld"},
                )
                _t_sp2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_lockdir", headers=j_hdr, json={"action": "kill", "force": True})
                tk_ld1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tk_ld1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "cli",
                        "data": {
                            "cleaned_worktree_keys": [],
                            "cleaned_repo_branches": ["/repo_r1|swarm/ld/A"],
                            "pending_cleanup_targets": [
                                {"driver": "cli", "driver_session_id": "", "worktree_path": "/repo_r1/.swarm/wt_ld", "branch_name": "swarm/ld/A", "repo_root": "/repo_r1"},
                                {"driver": "cli", "driver_session_id": "", "worktree_path": "/repo_r1/.swarm/wt_ld", "branch_name": "swarm/ld/B", "repo_root": "/repo_r1"},
                            ],
                        },
                    },
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_lockdir", headers=j_hdr, json={"action": "kill", "force": True})
                tk_ld2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                pts_ld2 = tk_ld2["params"]["pending_cleanup_targets"]
                assert any(pt["worktree_path"] == "/repo_r1/.swarm/wt_ld" for pt in pts_ld2)
                assert any(pt["branch_name"] == "swarm/ld/B" for pt in pts_ld2)
                assert not any(pt["branch_name"] == "swarm/ld/A" for pt in pts_ld2)

    _aio.run(_run_v17())


def test_review_v18_real_sdk_cross_repo_failure_receipt_to_hub_and_new_instance_retry(tmp_path):
    """回归 #139-1 真实 SDK 失败回执接 Hub 后换新实例验证：
    1) R1/swarm/<sid>/audit 成功，R2/swarm/<sid>/audit-old 失败 -> 真实 SDK 回执（含顶层字段）提交 Hub 后，
       成员表 branch_name 绝不被改写为 audit-old；换新 SDK 实例重试仅向 R2 执行 branch -D audit-old（R1 0 次）！
    2) R2 工作树 locked -> 真实 SDK 回执提交 Hub 后重试绝不把该路径交给 R1，新 SDK 实例仅向 R2 执行 worktree remove 且 rmtree 0 次！
    """
    import asyncio as _aio
    import subprocess as _sp
    import threading as _th
    from unittest import mock as _mock
    import httpx
    _, matrix_swarmd = load_sdk_modules()

    repo_r1 = tmp_path / "repo_r1"
    repo_r2 = tmp_path / "repo_r2"
    repo_r1.mkdir()
    repo_r2.mkdir()
    wt_r1 = tmp_path / ".swarm" / "wt_r1_audit"
    wt_r2_locked = tmp_path / ".swarm" / "wt_r2_locked"
    wt_r1.mkdir(parents=True)
    wt_r2_locked.mkdir(parents=True)

    async def _run_v18():
        cfg = make_test_settings(tmp_path)
        app = create_app(cfg, enable_background_tasks=False)
        async with app.router.lifespan_context(app):
            j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                await ac.post(
                    "/ingest/v1/swarm/models",
                    headers=j_hdr,
                    json={
                        "replace_all": True,
                        "repos": {"matrix": str(repo_r1)},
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
                sid = (
                    await ac.post(
                        "/ingest/v1/swarm",
                        headers=j_hdr,
                        json={"title": "V18 E2E SDK-Hub", "project": "matrix", "home_node": "dev-laptop", "repo_root": str(repo_r1)},
                    )
                ).json()["swarm"]["swarm_id"]

                # ---------- 场景 A: R1/audit 成功 + R2/audit-old 失败（真实 SDK 回执含顶层字段 -> Hub -> 新 SDK 实例） ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "audit", "role": "author", "workspace_mode": "worktree", "owned_paths": ["a.py"], "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "a"},
                )
                t_sp_a = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                r1_br = f"swarm/{sid}/audit"
                r2_old_br = f"swarm/{sid}/audit-old"
                # 模拟成员在 R1 有当前分支，且历史账本存在一条 R2/audit-old 待清分支
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_sp_a['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "driver": "cli",
                        "worktree_path": str(wt_r1),
                        "branch_name": r1_br,
                        "data": {
                            "pending_cleanup_targets": [
                                {"driver": "cli", "driver_session_id": "", "worktree_path": None, "branch_name": r2_old_br, "repo_root": str(repo_r2)}
                            ]
                        },
                    },
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/audit", headers=j_hdr, json={"action": "kill", "force": True})
                tk_a1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]

                r2_fail_flag = {"fail": True}
                br_calls_a: list[tuple[str, str]] = []

                def _git_a(r_path, *g_args, **_kw):
                    if g_args[:2] == ("worktree", "remove"):
                        import shutil as _sh
                        _sh.rmtree(g_args[-1], ignore_errors=True)
                        return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")
                    if g_args[:2] == ("branch", "-D"):
                        br_calls_a.append((str(r_path), g_args[2]))
                        if str(r_path) == str(repo_r2) and r2_fail_flag["fail"]:
                            return _sp.CompletedProcess(["git", *g_args], 1, stdout="", stderr="error: lock")
                        return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")
                    return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

                def _make_daemon(ledger_name: str, active_tid: str, mem_nm: str):
                    d = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
                    d.client = _mock.MagicMock()
                    d.client.node_id = "dev-laptop"
                    d.client.report_task_progress.return_value = {"ok": True}
                    d.client.get_swarm.return_value = {"members": [{"name": mem_nm, "state": "killed", "active_task_id": active_tid}]}
                    d._cleanup_state_path = tmp_path / ledger_name
                    d._lock = _th.Lock()
                    d._active_workers = {}
                    d._active_tasks_by_id = {}
                    d._report_result = _mock.MagicMock()
                    d.paseo_driver = None
                    return d

                d_a1 = _make_daemon("ledger-a1.json", tk_a1["task_id"], "audit")
                with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_a):
                    d_a1.execute_task(tk_a1)
                rep_a1 = d_a1._report_result.call_args.kwargs
                assert rep_a1["status"] == "failed"
                # 将真实 SDK 失败回执（完整包含顶层 worktree_path / branch_name / driver / driver_session_id / data）原样提交 Hub！
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tk_a1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": rep_a1["status"],
                        "message": str(rep_a1.get("message") or ""),
                        "driver": rep_a1.get("driver"),
                        "driver_session_id": rep_a1.get("driver_session_id"),
                        "worktree_path": rep_a1.get("worktree_path"),
                        "branch_name": rep_a1.get("branch_name"),
                        "data": rep_a1.get("data") or {},
                    },
                )
                # 校验即使老版本 SDK 在失败回执顶层意外带入异仓 branch_name，Hub 也绝不改写成员表 branch_name！
                sw_after_a1 = (await ac.get(f"/ingest/v1/swarm/{sid}", headers=j_hdr)).json()
                mem_audit = [m for m in sw_after_a1["members"] if m["name"] == "audit"][0]
                assert mem_audit["branch_name"] == r1_br

                # 换全新 SDK 实例（全新空本地账本）重试 kill：只允许向 R2 执行 branch -D audit-old！
                br_calls_a.clear()
                r2_fail_flag["fail"] = False
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/audit", headers=j_hdr, json={"action": "kill", "force": True})
                tk_a2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                d_a2 = _make_daemon("ledger-a2-fresh.json", tk_a2["task_id"], "audit")
                with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_a):
                    d_a2.execute_task(tk_a2)
                rep_a2 = d_a2._report_result.call_args.kwargs
                assert rep_a2["status"] == "succeeded"
                assert br_calls_a == [(str(repo_r2), r2_old_br)]

                # ---------- 场景 B: R2 工作树 locked -> 真实 SDK 回执接 Hub 后换新实例重试，0 次 rmtree 且绝不交给 R1 ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "mlock2", "role": "verifier", "workspace_mode": "inherit", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "b"},
                )
                t_sp_b = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_sp_b['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "driver": "cli",
                        "data": {
                            "pending_cleanup_targets": [
                                {"driver": "cli", "driver_session_id": "", "worktree_path": str(wt_r2_locked), "branch_name": None, "repo_root": str(repo_r2)}
                            ]
                        },
                    },
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/mlock2", headers=j_hdr, json={"action": "kill", "force": True})
                tk_b1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]

                wt_rm_repos_b: list[str] = []

                def _git_b(r_path, *g_args, **_kw):
                    if g_args[:2] == ("worktree", "remove"):
                        wt_rm_repos_b.append(str(r_path))
                        if str(r_path) == str(repo_r1):
                            return _sp.CompletedProcess(["git", *g_args], 128, stdout="", stderr="fatal: not a working tree")
                        return _sp.CompletedProcess(["git", *g_args], 128, stdout="", stderr="fatal: cannot remove a locked working tree")
                    if g_args[:3] == ("worktree", "list", "--porcelain"):
                        if str(r_path) == str(repo_r1):
                            return _sp.CompletedProcess(["git", *g_args], 0, stdout=f"worktree {repo_r1}\n", stderr="")
                        return _sp.CompletedProcess(["git", *g_args], 0, stdout=f"worktree {repo_r2}\n\nworktree {wt_r2_locked}\nlocked\n", stderr="")
                    return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

                d_b1 = _make_daemon("ledger-b1.json", tk_b1["task_id"], "mlock2")
                with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_b), \
                     _mock.patch.object(matrix_swarmd.shutil, "rmtree") as mock_rmtree_b:
                    d_b1.execute_task(tk_b1)
                    rep_b1 = d_b1._report_result.call_args.kwargs
                    assert rep_b1["status"] == "failed"
                    mock_rmtree_b.assert_not_called()
                    # 甚至模拟旧版 SDK 在顶层误传了异仓 worktree_path，验证 Hub 依然拒绝污染成员表 worktree_path！
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{tk_b1['task_id']}/result",
                        headers=j_hdr,
                        json={
                            "status": "failed",
                            "driver": rep_b1.get("driver"),
                            "worktree_path": str(wt_r2_locked),
                            "data": rep_b1.get("data") or {},
                        },
                    )
                    wt_rm_repos_b.clear()
                    await ac.patch(f"/ingest/v1/swarm/{sid}/members/mlock2", headers=j_hdr, json={"action": "kill", "force": True})
                    tk_b2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    assert tk_b2["params"]["worktree_path"] != str(wt_r2_locked)
                    d_b2 = _make_daemon("ledger-b2-fresh.json", tk_b2["task_id"], "mlock2")
                    d_b2.execute_task(tk_b2)
                    mock_rmtree_b.assert_not_called()
                    assert wt_rm_repos_b == [str(repo_r2)]

    _aio.run(_run_v18())


def test_review_v19_cross_repo_stop_backfill_guard_and_mixed_version_branch_evidence(tmp_path):
    """回归 #145-2 & #145-3：
    1) #145-2: R1 当前无句柄，待清列表有同驱动同模型代际有效的 R2 旧句柄 -> 无论真实 SDK stop 回执还是旧版未带 resumable_repo_root 的模拟 stop 回执，
       Hub 均绝不把异仓句柄/路径/分支回填到成员表；author 后续 wake 仍用 R1 根与无异仓旧 ID，无分支 researcher 后续 kill 仅向 R2 删一次分支（R1 0 次）！
    2) #145-3: 混合版本重试：第 1 次旧回执仅用 cleaned_worktree_keys=['路径A|分支A'] 确认 A 已清、B 失败；
       第 2 次新回执出现 cleaned_repo_branches 但 B 仍失败（或仅上报 B） -> 第 3 次 kill 绝不重新派发 branch -D A！
    """
    import asyncio as _aio
    import subprocess as _sp
    import threading as _th
    from unittest import mock as _mock
    import httpx
    _, matrix_swarmd = load_sdk_modules()

    repo_r1 = tmp_path / "repo_r1"
    repo_r2 = tmp_path / "repo_r2"
    repo_r1.mkdir()
    repo_r2.mkdir()

    async def _run_v19():
        cfg = make_test_settings(tmp_path)
        app = create_app(cfg, enable_background_tasks=False)
        async with app.router.lifespan_context(app):
            j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                await ac.post(
                    "/ingest/v1/swarm/models",
                    headers=j_hdr,
                    json={
                        "replace_all": True,
                        "repos": {"matrix": str(repo_r1)},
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
                sid = (
                    await ac.post(
                        "/ingest/v1/swarm",
                        headers=j_hdr,
                        json={"title": "V19 Stop & Mixed Version", "project": "matrix", "home_node": "dev-laptop", "repo_root": str(repo_r1)},
                    )
                ).json()["swarm"]["swarm_id"]

                # ---------- 1a) #145-2: author 在 R1 当前无句柄，待清有 R2 旧句柄，甚至模拟旧版 SDK stop 成功回执上报了该异仓 ID/路径 -> Hub 拦截回填！ ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "auth_xr", "role": "author", "workspace_mode": "worktree", "owned_paths": ["f.py"], "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "go"},
                )
                t_sp1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                # 首启尚未在 R1 建出句柄即失败，但带有一条 R2 历史有效代际句柄
                r2_wt_path = str(repo_r2 / ".swarm" / "wt_r2_auth")
                r2_br_name = f"swarm/{sid}/r2_old_br"
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_sp1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "message": "transient",
                        "driver": "paseo",
                        "data": {
                            "pending_cleanup_targets": [
                                {
                                    "driver": "paseo",
                                    "driver_session_id": "sid_r2_auth",
                                    "worktree_path": r2_wt_path,
                                    "branch_name": r2_br_name,
                                    "repo_root": str(repo_r2),
                                    "task_seq": t_sp1["task_seq"],
                                    "provider_model": "codex/gpt-6.3-astra@max",
                                    "model_family": "codex",
                                }
                            ]
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/members/auth_xr/action", headers=j_hdr, json={"action": "stop"})
                t_stop1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                # 故意用旧版 SDK 格式（无 resumable_repo_root，且顶层误报 sid_r2_auth 与 r2_wt_path）提交 stop succeeded，检验 Hub 对照待清条目拦截异仓回填！
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_stop1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "stopped",
                        "driver": "paseo",
                        "driver_session_id": "sid_r2_auth",
                        "worktree_path": r2_wt_path,
                        "branch_name": r2_br_name,
                        "data": {
                            "stopped_session_ids": ["sid_r2_auth"],
                            "resumable_driver": "paseo",
                            "resumable_task_seq": t_sp1["task_seq"],
                            "resumable_provider_model": "codex/gpt-6.3-astra@max",
                            "pending_cleanup_targets": t_stop1["params"]["pending_cleanup_targets"],
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/messages", headers=j_hdr, json={"author": "coordinator", "text": "@auth_xr wake up"})
                t_wake1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert t_wake1["params"]["repo_root"] == str(repo_r1)
                assert t_wake1["params"]["driver_session_id"] is None
                assert t_wake1["params"]["worktree_path"] is None
                assert t_wake1["params"]["branch_name"] == f"swarm/{sid}/auth_xr"

                # ---------- 1b) #145-2: 原先无分支的 researcher 经历真实 SDK stop 后再 kill -> 仅向 R2 删 1 次 R2 旧分支（R1 0 次）！ ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "res_xr", "role": "researcher", "workspace_mode": "inherit", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "r"},
                )
                t_sp_r = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_sp_r['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "message": "transient",
                        "driver": "paseo",
                        "data": {
                            "pending_cleanup_targets": [
                                {
                                    "driver": "paseo",
                                    "driver_session_id": "sid_r2_res",
                                    "worktree_path": None,
                                    "branch_name": "swarm/res/r2_br",
                                    "repo_root": str(repo_r2),
                                    "task_seq": t_sp_r["task_seq"],
                                    "provider_model": "codex/gpt-6.3-astra@max",
                                    "model_family": "codex",
                                }
                            ]
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/members/res_xr/action", headers=j_hdr, json={"action": "stop"})
                t_stop_r = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                # 即使旧版 stop 回执顶层误带了 R2 分支名，再 kill 时也只能向 R2 删 1 次！
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_stop_r['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "stopped",
                        "driver": "paseo",
                        "driver_session_id": "sid_r2_res",
                        "branch_name": "swarm/res/r2_br",
                        "data": {
                            "stopped_session_ids": ["sid_r2_res"],
                            "resumable_driver": "paseo",
                            "resumable_task_seq": t_sp_r["task_seq"],
                            "resumable_provider_model": "codex/gpt-6.3-astra@max",
                            "pending_cleanup_targets": t_stop_r["params"]["pending_cleanup_targets"],
                        },
                    },
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/res_xr", headers=j_hdr, json={"action": "kill", "force": True})
                t_kill_r = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                res_br_calls: list[tuple[str, str]] = []

                def _git_res(r_path, *g_args, **_kw):
                    if g_args[:2] == ("branch", "-D"):
                        res_br_calls.append((str(r_path), g_args[2]))
                    return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

                d_res = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
                d_res.client = _mock.MagicMock()
                d_res.client.node_id = "dev-laptop"
                d_res.client.report_task_progress.return_value = {"ok": True}
                d_res.client.get_swarm.return_value = {"members": [{"name": "res_xr", "state": "killed", "active_task_id": t_kill_r["task_id"]}]}
                d_res._cleanup_state_path = tmp_path / "v19-res.json"
                d_res._lock = _th.Lock()
                d_res._active_workers = {}
                d_res._active_tasks_by_id = {}
                d_res._report_result = _mock.MagicMock()
                d_res.paseo_driver = _mock.MagicMock()
                with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_res):
                    d_res.execute_task(t_kill_r)
                assert res_br_calls == [(str(repo_r2), "swarm/res/r2_br")]

                # ---------- 2) #145-3: 混合版本重试（旧回执仅用 路径A|分支A，新回执出现 cleaned_repo_branches） ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_mix", "role": "verifier", "workspace_mode": "inherit", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "m"},
                )
                t_sp_m = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                wt_a = str(repo_r1 / ".swarm" / "wt_mix_A")
                wt_b = str(repo_r1 / ".swarm" / "wt_mix_B")
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_sp_m['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "driver": "cli",
                        "data": {
                            "pending_cleanup_targets": [
                                {"driver": "cli", "driver_session_id": "", "worktree_path": wt_a, "branch_name": "swarm/mix/A"},
                                {"driver": "cli", "driver_session_id": "", "worktree_path": wt_b, "branch_name": "swarm/mix/B"},
                            ]
                        },
                    },
                )
                # 第 1 次 kill：旧版回执（无 cleaned_repo_branches），用 路径A|分支A 确认 A 已清，B 失败
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_mix", headers=j_hdr, json={"action": "kill", "force": True})
                tk_m1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tk_m1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "cli",
                        "data": {
                            "cleaned_worktree_keys": [f"{wt_a}|swarm/mix/A"],
                            "pending_cleanup_targets": [
                                {"driver": "cli", "driver_session_id": "", "worktree_path": wt_b, "branch_name": "swarm/mix/B"}
                            ],
                        },
                    },
                )
                # 第 2 次 kill（首次重试）：应只清 B；假设新版回执上报了 cleaned_repo_branches=[] 且 B 仍失败（或第 2 次仅上报 B 已清）
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_mix", headers=j_hdr, json={"action": "kill", "force": True})
                tk_m2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert [pt["branch_name"] for pt in tk_m2["params"]["pending_cleanup_targets"]] == ["swarm/mix/B"]
                assert f"{repo_r1}|swarm/mix/A" in tk_m2["params"]["cleaned_repo_branches"]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{tk_m2['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "cli",
                        "data": {
                            "cleaned_worktree_keys": [wt_b],
                            "cleaned_repo_branches": [],
                            "pending_cleanup_targets": [
                                {"driver": "cli", "driver_session_id": "", "worktree_path": None, "branch_name": "swarm/mix/B", "repo_root": str(repo_r1)}
                            ],
                        },
                    },
                )
                # 第 3 次 kill：出现过新版 cleaned_repo_branches 后，历史 A 的分支证据仍有效，绝不重新派发 branch -D A！
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_mix", headers=j_hdr, json={"action": "kill", "force": True})
                tk_m3 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert [pt["branch_name"] for pt in tk_m3["params"]["pending_cleanup_targets"]] == ["swarm/mix/B"]
                assert not any(pt["branch_name"] == "swarm/mix/A" for pt in tk_m3["params"]["pending_cleanup_targets"])

    _aio.run(_run_v19())


def test_review_v20_same_sid_different_drivers_and_explicit_empty_root_three_directions(tmp_path):
    """回归 #150-1 & #150-2：
    1) #150-1: R2 历史 Paseo 与 R1 当前 CLI 恰好返回相同 session_id ('dup-sid-77')，分支分别为 swarm/s/old 与 swarm/s/audit；
       CLI 正常上报 progress(working) 与 succeeded 后，kill 时两个候选必须严格保持各自驱动与仓库 (paseo->R2/old, cli->R1/audit)，
       绝不向 R2 发起 branch -D swarm/s/audit！
    2) #150-2: 显式空串 repo_root="" 与字段缺失严格区分，覆盖三个方向：
       - R1 <- 空根 ("") + scratch 路径：stop 下发保持 repo_root=""，SDK 与 Hub 均拒绝恢复旧 scratch ID，随后 wake 不绑定旧 scratch，正常启动新驱动！
       - 空根 ("") <- R1：无仓群收到带 R1 的旧句柄，stop 拒绝恢复，随后 wake 保持无旧 ID！
       - 同根恢复（R1 <- R1 与 空根 "" <- 空根 ""）：stop 正常保留并回填同根会话供 wake 恢复！
    """
    import asyncio as _aio
    import subprocess as _sp
    import threading as _th
    from unittest import mock as _mock
    import httpx
    _, matrix_swarmd = load_sdk_modules()

    repo_r1 = tmp_path / "repo_r1"
    repo_r2 = tmp_path / "repo_r2"
    repo_r1.mkdir()
    repo_r2.mkdir()
    wt_r1_cli = repo_r1 / ".swarm" / "wt_r1_cli_dup"
    wt_r1_cli.mkdir(parents=True)

    async def _run_v20():
        cfg = make_test_settings(tmp_path)
        app = create_app(cfg, enable_background_tasks=False)
        async with app.router.lifespan_context(app):
            j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                await ac.post(
                    "/ingest/v1/swarm/models",
                    headers=j_hdr,
                    json={
                        "replace_all": True,
                        "repos": {"matrix": str(repo_r1)},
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
                                "provider": "codex",
                                "family": "codex",
                                "driver": "cli",
                                "default_model": "gpt-6.3-astra@max",
                                "models": ["gpt-6.3-astra@max"],
                                "status": "available",
                            },
                        ],
                    },
                )
                sid = (
                    await ac.post(
                        "/ingest/v1/swarm",
                        headers=j_hdr,
                        json={"title": "V20 Tuple & Empty Root", "project": "matrix", "home_node": "dev-laptop", "repo_root": str(repo_r1)},
                    )
                ).json()["swarm"]["swarm_id"]

                # ---------- 1) #150-1: R2 历史 Paseo('dup-sid-77', old) + R1 当前 CLI('dup-sid-77', audit) ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_dup", "role": "author", "workspace_mode": "worktree", "owned_paths": ["d.py"], "driver": "cli", "provider_model": "codex/gpt-6.3-astra@max", "brief": "dup"},
                )
                t_dup_sp = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_dup_sp['task_id']}/progress",
                    headers=j_hdr,
                    json={"state": "working", "driver": "cli", "driver_session_id": "dup-sid-77", "worktree_path": str(wt_r1_cli), "branch_name": "swarm/v20/audit"},
                )
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_dup_sp['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "driver": "cli",
                        "driver_session_id": "dup-sid-77",
                        "worktree_path": str(wt_r1_cli),
                        "branch_name": "swarm/v20/audit",
                        "member_state": "waiting",
                        "data": {
                            "pending_cleanup_targets": [
                                {
                                    "driver": "paseo",
                                    "driver_session_id": "dup-sid-77",
                                    "worktree_path": None,
                                    "branch_name": "swarm/v20/old",
                                    "repo_root": str(repo_r2),
                                    "task_seq": 1,
                                }
                            ]
                        },
                    },
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_dup", headers=j_hdr, json={"action": "kill", "force": True})
                tk_dup = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                by_drv_dup = {pt["driver"]: pt for pt in tk_dup["params"]["pending_cleanup_targets"]}
                assert by_drv_dup["paseo"]["repo_root"] == str(repo_r2)
                assert by_drv_dup["paseo"]["branch_name"] == "swarm/v20/old"
                assert by_drv_dup["cli"]["repo_root"] == str(repo_r1)
                assert by_drv_dup["cli"]["branch_name"] == "swarm/v20/audit"

                dup_br_calls: list[tuple[str, str]] = []

                def _git_dup(r_path, *g_args, **_kw):
                    if g_args[:2] == ("worktree", "remove"):
                        import shutil as _sh
                        _sh.rmtree(g_args[-1], ignore_errors=True)
                        return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")
                    if g_args[:2] == ("worktree", "list", "--porcelain"):
                        if str(r_path) == str(repo_r1):
                            return _sp.CompletedProcess(["git", *g_args], 0, stdout=f"worktree {repo_r1}\n\nworktree {wt_r1_cli}\n", stderr="")
                        return _sp.CompletedProcess(["git", *g_args], 0, stdout=f"worktree {repo_r2}\n", stderr="")
                    if g_args[:2] == ("branch", "-D"):
                        dup_br_calls.append((str(r_path), g_args[2]))
                    return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

                d_dup = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
                d_dup.client = _mock.MagicMock()
                d_dup.client.node_id = "dev-laptop"
                d_dup.client.report_task_progress.return_value = {"ok": True}
                d_dup.client.get_swarm.return_value = {"members": [{"name": "m_dup", "state": "killed", "active_task_id": tk_dup["task_id"]}]}
                d_dup._cleanup_state_path = tmp_path / "v20-dup.json"
                d_dup._lock = _th.Lock()
                d_dup._active_workers = {}
                d_dup._active_tasks_by_id = {}
                d_dup._report_result = _mock.MagicMock()
                d_dup.paseo_driver = _mock.MagicMock()
                with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_dup):
                    d_dup.execute_task(tk_dup)
                assert d_dup._report_result.call_args.kwargs["status"] == "succeeded"
                d_dup.paseo_driver.delete.assert_called_once_with("dup-sid-77")
                assert set(dup_br_calls) == {(str(repo_r1), "swarm/v20/audit"), (str(repo_r2), "swarm/v20/old")}
                assert len(dup_br_calls) == 2

                # ---------- 2a) #150-2 方向一 (R1 <- 显式空根 "" scratch): stop 下发保持 ""，SDK+Hub 均拒恢复，wake 正常启动新 CLI 驱动 ----------
                sc_root = tmp_path / "v20-sc-root"
                with _mock.patch("matrix_swarmd.get_scratch_root", return_value=sc_root):
                    old_sc_dir = matrix_swarmd.resolve_worker_cwd(
                        "",
                        role="researcher",
                        driver="cli",
                        provider_model="codex/gpt-6.3-astra@max",
                        swarm_id=sid,
                        member_name="res_r1_from_empty",
                    )[0]
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "res_r1_from_empty", "role": "researcher", "workspace_mode": "inherit", "driver": "cli", "provider_model": "codex/gpt-6.3-astra@max", "brief": "re1"},
                )
                t_re1_sp = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_re1_sp['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "cli",
                        "data": {
                            "pending_cleanup_targets": [
                                {
                                    "driver": "cli",
                                    "driver_session_id": "cli-empty-sc-1",
                                    "worktree_path": old_sc_dir,
                                    "branch_name": None,
                                    "repo_root": "",
                                    "task_seq": t_re1_sp["task_seq"],
                                    "provider_model": "codex/gpt-6.3-astra@max",
                                    "model_family": "codex",
                                }
                            ]
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/members/res_r1_from_empty/action", headers=j_hdr, json={"action": "stop"})
                t_re1_stop = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                # stop 下发时显式空串 repo_root="" 必须原样保留，绝不能被替换成 R1！
                assert t_re1_stop["params"]["pending_cleanup_targets"][0]["repo_root"] == ""

                d_re1 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
                d_re1.client = _mock.MagicMock()
                d_re1.client.node_id = "dev-laptop"
                d_re1.client.read_board.return_value = {"head": 2, "messages": [{"seq": 2, "author": "coordinator", "mentions": ["res_r1_from_empty"], "body": "@res_r1_from_empty go"}]}
                d_re1.client.report_task_progress.return_value = {"ok": True}
                d_re1.client.get_swarm.return_value = {"members": [{"name": "res_r1_from_empty", "state": "stopped", "active_task_id": t_re1_stop["task_id"]}]}
                d_re1._cleanup_state_path = tmp_path / "v20-re1.json"
                d_re1._lock = _th.Lock()
                d_re1._active_workers = {}
                d_re1._active_tasks_by_id = {}
                d_re1._report_result = _mock.MagicMock()
                d_re1.paseo_driver = None
                d_re1.execute_task(t_re1_stop)
                rep_re1_st = d_re1._report_result.call_args.kwargs
                assert rep_re1_st["status"] == "succeeded"
                assert rep_re1_st["driver_session_id"] is None
                # 同时验证即使旧版回执误带了 cli-empty-sc-1 与 old_sc_dir，Hub 对照 repo_root="" != R1 也会拦截！
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_re1_stop['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "stopped",
                        "driver": "cli",
                        "driver_session_id": "cli-empty-sc-1",
                        "worktree_path": old_sc_dir,
                        "data": {
                            "resumable_driver": "cli",
                            "resumable_task_seq": t_re1_sp["task_seq"],
                            "resumable_provider_model": "codex/gpt-6.3-astra@max",
                            "pending_cleanup_targets": t_re1_stop["params"]["pending_cleanup_targets"],
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/messages", headers=j_hdr, json={"author": "coordinator", "text": "@res_r1_from_empty run on R1"})
                t_re1_wake = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert t_re1_wake["params"]["repo_root"] == str(repo_r1)
                assert t_re1_wake["params"]["driver_session_id"] is None
                assert t_re1_wake["params"]["worktree_path"] != old_sc_dir
                trig_seq = int(t_re1_wake["params"]["trigger_seq"])
                d_re1.client.read_board.return_value = {
                    "head": trig_seq,
                    "messages": [{"seq": trig_seq, "author": "coordinator", "mentions": ["res_r1_from_empty"], "body": "@res_r1_from_empty run on R1"}],
                }
                # 真实进 SDK 执行 wake（让 repo_r1 为合法 git 仓库），验证驱动确实被正常调用 1 次（绝不报 CROSS_NODE_REPO_NOT_FOUND）！
                _sp.run(["git", "init", str(repo_r1)], check=True, capture_output=True)
                d_re1._report_result.reset_mock()
                d_re1.client.get_swarm.return_value = {"members": [{"name": "res_r1_from_empty", "state": "working", "active_task_id": t_re1_wake["task_id"]}]}
                with _mock.patch("matrix_swarmd.get_scratch_root", return_value=sc_root), \
                     _mock.patch.object(
                         matrix_swarmd.DirectCliWorkerDriver,
                         "run_turn",
                         return_value={"returncode": 0, "driver_session_id": "cli-r1-fresh", "last_message": "ok", "quota_exhausted": False, "log_tail": ["ok"], "stdout": "ok", "stderr": ""},
                     ) as mock_cli_run:
                    d_re1.execute_task(t_re1_wake)
                mock_cli_run.assert_called_once()
                assert d_re1._report_result.call_args.kwargs["status"] == "succeeded"

                # 同根 R1 <- R1 恢复：刚刚在 R1 成功创建了 cli-r1-fresh，此时 stop 再 wake 必须正常恢复 cli-r1-fresh！
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_re1_wake['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "driver": "cli",
                        "driver_session_id": "cli-r1-fresh",
                        "worktree_path": str(repo_r1),
                        "member_state": "waiting",
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/members/res_r1_from_empty/action", headers=j_hdr, json={"action": "stop"})
                t_re1_stop2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                d_re1._report_result.reset_mock()
                d_re1.client.get_swarm.return_value = {"members": [{"name": "res_r1_from_empty", "state": "stopped", "active_task_id": t_re1_stop2["task_id"]}]}
                d_re1.execute_task(t_re1_stop2)
                rep_re1_st2 = d_re1._report_result.call_args.kwargs
                assert rep_re1_st2["driver_session_id"] == "cli-r1-fresh"
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_re1_stop2['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "stopped",
                        "driver": "cli",
                        "driver_session_id": rep_re1_st2["driver_session_id"],
                        "worktree_path": rep_re1_st2["worktree_path"],
                        "data": rep_re1_st2["data"],
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/messages", headers=j_hdr, json={"author": "coordinator", "text": "@res_r1_from_empty resume R1"})
                t_re1_wake2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert t_re1_wake2["params"]["driver_session_id"] == "cli-r1-fresh"
                assert t_re1_wake2["params"]["repo_root"] == str(repo_r1)

                # ---------- 2b & 2c) #150-2 方向二 (空根 "" <- R1 拒绝恢复) & 方向三 (同根 空根 "" <- 空根 "" 正常恢复) ----------
                sid_empty = (
                    await ac.post(
                        "/ingest/v1/swarm",
                        headers=j_hdr,
                        json={"title": "V20 Empty Root Swarm", "project": "emptyproj", "home_node": "dev-laptop", "repo_root": ""},
                    )
                ).json()["swarm"]["swarm_id"]

                # 方向二：空根群收到带 R1 的旧句柄 -> stop 拒绝恢复
                await ac.post(
                    f"/ingest/v1/swarm/{sid_empty}/members",
                    headers=j_hdr,
                    json={"name": "res_empty_from_r1", "role": "researcher", "workspace_mode": "inherit", "driver": "cli", "provider_model": "codex/gpt-6.3-astra@max", "brief": "e1"},
                )
                t_e1_sp = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_e1_sp['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "cli",
                        "data": {
                            "pending_cleanup_targets": [
                                {
                                    "driver": "cli",
                                    "driver_session_id": "cli-r1-old",
                                    "worktree_path": str(repo_r1),
                                    "branch_name": None,
                                    "repo_root": str(repo_r1),
                                    "task_seq": t_e1_sp["task_seq"],
                                    "provider_model": "codex/gpt-6.3-astra@max",
                                    "model_family": "codex",
                                }
                            ]
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid_empty}/members/res_empty_from_r1/action", headers=j_hdr, json={"action": "stop"})
                t_e1_stop = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                d_e1 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
                d_e1.client = _mock.MagicMock()
                d_e1.client.node_id = "dev-laptop"
                d_e1.client.report_task_progress.return_value = {"ok": True}
                d_e1.client.get_swarm.return_value = {"members": [{"name": "res_empty_from_r1", "state": "stopped", "active_task_id": t_e1_stop["task_id"]}]}
                d_e1._cleanup_state_path = tmp_path / "v20-e1.json"
                d_e1._lock = _th.Lock()
                d_e1._active_workers = {}
                d_e1._active_tasks_by_id = {}
                d_e1._report_result = _mock.MagicMock()
                d_e1.paseo_driver = None
                d_e1.execute_task(t_e1_stop)
                assert d_e1._report_result.call_args.kwargs["driver_session_id"] is None

                # 方向三：同根（空根 "" <- 空根 "" 及 R1 <- R1）正常保留并回填同根会话供 wake 恢复
                with _mock.patch("matrix_swarmd.get_scratch_root", return_value=sc_root):
                    same_empty_sc = matrix_swarmd.resolve_worker_cwd(
                        "",
                        role="researcher",
                        driver="cli",
                        provider_model="codex/gpt-6.3-astra@max",
                        swarm_id=sid_empty,
                        member_name="res_same_empty",
                    )[0]
                await ac.post(
                    f"/ingest/v1/swarm/{sid_empty}/members",
                    headers=j_hdr,
                    json={"name": "res_same_empty", "role": "researcher", "workspace_mode": "inherit", "driver": "cli", "provider_model": "codex/gpt-6.3-astra@max", "brief": "e2"},
                )
                t_e2_sp = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_e2_sp['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "cli",
                        "data": {
                            "pending_cleanup_targets": [
                                {
                                    "driver": "cli",
                                    "driver_session_id": "cli-empty-valid",
                                    "worktree_path": same_empty_sc,
                                    "branch_name": None,
                                    "repo_root": "",
                                    "task_seq": t_e2_sp["task_seq"],
                                    "provider_model": "codex/gpt-6.3-astra@max",
                                    "model_family": "codex",
                                }
                            ]
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid_empty}/members/res_same_empty/action", headers=j_hdr, json={"action": "stop"})
                t_e2_stop = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                d_e2 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
                d_e2.client = _mock.MagicMock()
                d_e2.client.node_id = "dev-laptop"
                d_e2.client.report_task_progress.return_value = {"ok": True}
                d_e2.client.get_swarm.return_value = {"members": [{"name": "res_same_empty", "state": "stopped", "active_task_id": t_e2_stop["task_id"]}]}
                d_e2._cleanup_state_path = tmp_path / "v20-e2.json"
                d_e2._lock = _th.Lock()
                d_e2._active_workers = {}
                d_e2._active_tasks_by_id = {}
                d_e2._report_result = _mock.MagicMock()
                d_e2.paseo_driver = None
                d_e2.execute_task(t_e2_stop)
                rep_e2_st = d_e2._report_result.call_args.kwargs
                assert rep_e2_st["driver_session_id"] == "cli-empty-valid"
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_e2_stop['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "stopped",
                        "driver": "cli",
                        "driver_session_id": rep_e2_st["driver_session_id"],
                        "worktree_path": rep_e2_st["worktree_path"],
                        "data": rep_e2_st["data"],
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid_empty}/messages", headers=j_hdr, json={"author": "coordinator", "text": "@res_same_empty resume"})
                t_e2_wake = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert t_e2_wake["params"]["repo_root"] == ""
                assert t_e2_wake["params"]["driver_session_id"] == "cli-empty-valid"
                assert t_e2_wake["params"]["worktree_path"] == same_empty_sc

    _aio.run(_run_v20())


def test_review_v21_stop_then_kill_repeat_and_same_tuple_repo_conflict_no_splicing(tmp_path):
    """回归 #154-1 & #154-2：
    1) #154-1: R2 的 Paseo('dup-sid-77', old) + R1 的 CLI('dup-sid-77', audit) -> 真实 SDK stop -> 第一次 kill 清理成功 ->
       换新实例再次强制 kill 必须为 0 项（绝不把 CLI 的 audit 分支拼给已删 Paseo 的 R2 仓）！
    2) #154-2: 同一 (driver, sid) 多条显式仓记录冲突时保留各仓完整原始记录，禁止跨记录拼接或恢复：
       - 先 R2/old、后 R1 无分支（及反向：先 R1 无分支、后 R2/old）-> kill 均仅向 R2 删 old（R1 0 次）！
       - CLI 先显式空根 "" 带 scratch、后 R1 无路径 -> stop 禁止恢复冲突会话（绝不把旧 scratch 回填给 R1），wake 正常在 R1 启动驱动 1 次！
    """
    import asyncio as _aio
    import subprocess as _sp
    import threading as _th
    from unittest import mock as _mock
    import httpx
    _, matrix_swarmd = load_sdk_modules()

    repo_r1 = tmp_path / "repo_r1"
    repo_r2 = tmp_path / "repo_r2"
    repo_r1.mkdir()
    repo_r2.mkdir()
    _sp.run(["git", "init", str(repo_r1)], check=True, capture_output=True)
    wt_r1_cli = repo_r1 / ".swarm" / "wt_v21_cli"
    wt_r1_cli.mkdir(parents=True)

    async def _run_v21():
        cfg = make_test_settings(tmp_path)
        app = create_app(cfg, enable_background_tasks=False)
        async with app.router.lifespan_context(app):
            j_hdr = _node_bearer(cfg.bootstrap_tokens_path, "dev-laptop")
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                await ac.post(
                    "/ingest/v1/swarm/models",
                    headers=j_hdr,
                    json={
                        "replace_all": True,
                        "repos": {"matrix": str(repo_r1)},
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
                                "provider": "codex",
                                "family": "codex",
                                "driver": "cli",
                                "default_model": "gpt-6.3-astra@max",
                                "models": ["gpt-6.3-astra@max"],
                                "status": "available",
                            },
                        ],
                    },
                )
                sid = (
                    await ac.post(
                        "/ingest/v1/swarm",
                        headers=j_hdr,
                        json={"title": "V21 Stop-Kill & Conflict", "project": "matrix", "home_node": "dev-laptop", "repo_root": str(repo_r1)},
                    )
                ).json()["swarm"]["swarm_id"]

                def _make_d(ledger_nm: str, st_val: str, act_tid: str, m_nm: str, with_paseo: bool = True):
                    d = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
                    d.client = _mock.MagicMock()
                    d.client.node_id = "dev-laptop"
                    d.client.report_task_progress.return_value = {"ok": True}
                    d.client.get_swarm.return_value = {"members": [{"name": m_nm, "state": st_val, "active_task_id": act_tid}]}
                    d._cleanup_state_path = tmp_path / ledger_nm
                    d._lock = _th.Lock()
                    d._active_workers = {}
                    d._active_tasks_by_id = {}
                    d._report_result = _mock.MagicMock()
                    d.paseo_driver = _mock.MagicMock() if with_paseo else None
                    return d

                # ---------- 1) #154-1: stop -> kill -> 换新实例重复 kill 必须为 0 项 ----------
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "m_stk", "role": "author", "workspace_mode": "worktree", "owned_paths": ["s.py"], "driver": "cli", "provider_model": "codex/gpt-6.3-astra@max", "brief": "stk"},
                )
                t_stk_sp = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                r1_audit_br = f"swarm/{sid}/m_stk"
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_stk_sp['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "driver": "cli",
                        "driver_session_id": "dup-sid-77",
                        "worktree_path": str(wt_r1_cli),
                        "branch_name": r1_audit_br,
                        "member_state": "waiting",
                        "data": {
                            "pending_cleanup_targets": [
                                {
                                    "driver": "paseo",
                                    "driver_session_id": "dup-sid-77",
                                    "worktree_path": None,
                                    "branch_name": "swarm/v21/old",
                                    "repo_root": str(repo_r2),
                                    "task_seq": 1,
                                }
                            ]
                        },
                    },
                )
                # 先执行真实 SDK stop
                await ac.post(f"/ingest/v1/swarm/{sid}/members/m_stk/action", headers=j_hdr, json={"action": "stop"})
                t_stk_stop = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                d_stk1 = _make_d("v21-stk1.json", "stopped", t_stk_stop["task_id"], "m_stk")
                d_stk1.execute_task(t_stk_stop)
                rep_stk_stop = d_stk1._report_result.call_args.kwargs
                assert rep_stk_stop["status"] == "succeeded"
                assert rep_stk_stop["data"]["stopped_session_ids"] == ["dup-sid-77"]
                assert rep_stk_stop["data"]["resumable_driver"] == "cli"
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_stk_stop['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "stopped",
                        "driver": rep_stk_stop.get("driver"),
                        "driver_session_id": rep_stk_stop.get("driver_session_id"),
                        "worktree_path": rep_stk_stop.get("worktree_path"),
                        "branch_name": rep_stk_stop.get("branch_name"),
                        "data": rep_stk_stop["data"],
                    },
                )
                # 第一次 kill 清理成功
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_stk", headers=j_hdr, json={"action": "kill", "force": True})
                t_stk_k1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                stk_br_calls: list[tuple[str, str]] = []

                def _git_stk(r_path, *g_args, **_kw):
                    if g_args[:2] == ("worktree", "remove"):
                        import shutil as _sh
                        _sh.rmtree(g_args[-1], ignore_errors=True)
                        return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")
                    if g_args[:2] == ("branch", "-D"):
                        stk_br_calls.append((str(r_path), g_args[2]))
                    return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

                d_stk1.client.get_swarm.return_value = {"members": [{"name": "m_stk", "state": "killed", "active_task_id": t_stk_k1["task_id"]}]}
                d_stk1._report_result.reset_mock()
                with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_stk):
                    d_stk1.execute_task(t_stk_k1)
                rep_stk_k1 = d_stk1._report_result.call_args.kwargs
                assert rep_stk_k1["status"] == "succeeded"
                assert set(stk_br_calls) == {(str(repo_r1), r1_audit_br), (str(repo_r2), "swarm/v21/old")}
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_stk_k1['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "member_state": "killed", "data": rep_stk_k1["data"]},
                )
                # 换实例再次强制 kill：必须 0 项入队（绝不多派无 ID R2/audit 目标）！
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/m_stk", headers=j_hdr, json={"action": "kill", "force": True})
                assert (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"] == []

                # ---------- 2a) #154-2 正反双向：同一 (driver, sid) 先 R2/old 后 R1 无分支，及先 R1 无分支后 R2/old -> kill 均只向 R2 删 old ----------
                for order_tag, first_rec, second_rec in (
                    (
                        "r2_then_r1",
                        {"driver": "paseo", "driver_session_id": "conf-sid-1", "worktree_path": None, "branch_name": "swarm/conf/old", "repo_root": str(repo_r2)},
                        {"driver": "paseo", "driver_session_id": "conf-sid-1", "worktree_path": None, "branch_name": None, "repo_root": str(repo_r1)},
                    ),
                    (
                        "r1_then_r2",
                        {"driver": "paseo", "driver_session_id": "conf-sid-2", "worktree_path": None, "branch_name": None, "repo_root": str(repo_r1)},
                        {"driver": "paseo", "driver_session_id": "conf-sid-2", "worktree_path": None, "branch_name": "swarm/conf/old", "repo_root": str(repo_r2)},
                    ),
                ):
                    m_cf_nm = f"m_{order_tag}"
                    await ac.post(
                        f"/ingest/v1/swarm/{sid}/members",
                        headers=j_hdr,
                        json={"name": m_cf_nm, "role": "verifier", "workspace_mode": "inherit", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "cf"},
                    )
                    t_cf1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_cf1['task_id']}/result",
                        headers=j_hdr,
                        json={"status": "failed", "driver": "paseo", "data": {"pending_cleanup_targets": [first_rec]}},
                    )
                    await ac.post(f"/ingest/v1/swarm/{sid}/members/{m_cf_nm}/action", headers=j_hdr, json={"action": "wake", "prompt": "retry"})
                    t_cf2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_cf2['task_id']}/result",
                        headers=j_hdr,
                        json={"status": "failed", "driver": "paseo", "data": {"pending_cleanup_targets": [second_rec]}},
                    )
                    await ac.patch(f"/ingest/v1/swarm/{sid}/members/{m_cf_nm}", headers=j_hdr, json={"action": "kill", "force": True})
                    t_cf_k = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    cf_br_calls: list[tuple[str, str]] = []

                    def _git_cf(r_path, *g_args, **_kw):
                        if g_args[:2] == ("branch", "-D"):
                            cf_br_calls.append((str(r_path), g_args[2]))
                        return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

                    d_cf = _make_d(f"v21-{order_tag}.json", "killed", t_cf_k["task_id"], m_cf_nm)
                    with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_cf):
                        d_cf.execute_task(t_cf_k)
                    assert d_cf._report_result.call_args.kwargs["status"] == "succeeded"
                    assert cf_br_calls == [(str(repo_r2), "swarm/conf/old")]

                # ---------- 2b) #154-2 CLI 同一 (driver, sid) 先显式空根 "" 带 scratch、后 R1 无路径 -> stop 禁恢复，wake 正常在 R1 启动驱动 ----------
                sc_root_21 = tmp_path / "v21-sc-root"
                with _mock.patch("matrix_swarmd.get_scratch_root", return_value=sc_root_21):
                    sc_dir_21 = matrix_swarmd.resolve_worker_cwd(
                        "",
                        role="researcher",
                        driver="cli",
                        provider_model="codex/gpt-6.3-astra@max",
                        swarm_id=sid,
                        member_name="res_cf_sc",
                    )[0]
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "res_cf_sc", "role": "researcher", "workspace_mode": "inherit", "driver": "cli", "provider_model": "codex/gpt-6.3-astra@max", "brief": "sc1"},
                )
                t_sc1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_sc1['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "cli",
                        "data": {
                            "pending_cleanup_targets": [
                                {
                                    "driver": "cli",
                                    "driver_session_id": "cli-conf-sc",
                                    "worktree_path": sc_dir_21,
                                    "branch_name": None,
                                    "repo_root": "",
                                    "task_seq": t_sc1["task_seq"],
                                    "provider_model": "codex/gpt-6.3-astra@max",
                                    "model_family": "codex",
                                }
                            ]
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/members/res_cf_sc/action", headers=j_hdr, json={"action": "wake", "prompt": "try r1"})
                t_sc2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_sc2['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "cli",
                        "data": {
                            "pending_cleanup_targets": [
                                {
                                    "driver": "cli",
                                    "driver_session_id": "cli-conf-sc",
                                    "worktree_path": None,
                                    "branch_name": None,
                                    "repo_root": str(repo_r1),
                                    "task_seq": t_sc2["task_seq"],
                                    "provider_model": "codex/gpt-6.3-astra@max",
                                    "model_family": "codex",
                                }
                            ]
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/members/res_cf_sc/action", headers=j_hdr, json={"action": "stop"})
                t_sc_stop = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                d_sc = _make_d("v21-sc.json", "stopped", t_sc_stop["task_id"], "res_cf_sc", with_paseo=False)
                d_sc.execute_task(t_sc_stop)
                rep_sc_stop = d_sc._report_result.call_args.kwargs
                assert rep_sc_stop["driver_session_id"] is None
                assert rep_sc_stop["worktree_path"] is None
                # 即使旧版 SDK 强制上报了 resumable_repo_root=R1 + cli-conf-sc + sc_dir_21，Hub 仍走冲突校验拦截回填！
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_sc_stop['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "stopped",
                        "driver": "cli",
                        "driver_session_id": "cli-conf-sc",
                        "worktree_path": sc_dir_21,
                        "data": {
                            "resumable_driver": "cli",
                            "resumable_repo_root": str(repo_r1),
                            "resumable_task_seq": t_sc2["task_seq"],
                            "resumable_provider_model": "codex/gpt-6.3-astra@max",
                            "pending_cleanup_targets": t_sc_stop["params"]["pending_cleanup_targets"],
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/messages", headers=j_hdr, json={"author": "coordinator", "text": "@res_cf_sc wake R1"})
                t_sc_wake = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert t_sc_wake["params"]["driver_session_id"] is None
                assert t_sc_wake["params"]["worktree_path"] != sc_dir_21
                trig_sc = int(t_sc_wake["params"]["trigger_seq"])
                d_sc.client.read_board.return_value = {
                    "head": trig_sc,
                    "messages": [{"seq": trig_sc, "author": "coordinator", "mentions": ["res_cf_sc"], "body": "@res_cf_sc wake R1"}],
                }
                d_sc.client.get_swarm.return_value = {"members": [{"name": "res_cf_sc", "state": "working", "active_task_id": t_sc_wake["task_id"]}]}
                d_sc._report_result.reset_mock()
                with _mock.patch("matrix_swarmd.get_scratch_root", return_value=sc_root_21), \
                     _mock.patch.object(
                         matrix_swarmd.DirectCliWorkerDriver,
                         "run_turn",
                         return_value={"returncode": 0, "driver_session_id": "cli-r1-clean", "last_message": "ok", "quota_exhausted": False, "log_tail": ["ok"], "stdout": "ok", "stderr": ""},
                     ) as mock_sc_cli:
                    d_sc.execute_task(t_sc_wake)
                mock_sc_cli.assert_called_once()
                assert d_sc._report_result.call_args.kwargs["status"] == "succeeded"

                # ---------- 3) #158-3 升级兼容：历史旧版 stop 已将旧 scratch 或异仓 R2/old 错填进 swarm_members 表 ----------
                # 3a) 存量成员表已被旧 stop 错填了冲突 ID + 旧 scratch：升级后先 stop 再 wake（模拟 4bb21ba -> V22 升级重放）及直接 wake，均自动隔离清除旧 scratch，驱动在 R1 启动 1 次！
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_sc_wake['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "failed", "driver": "cli"},
                )
                await app.state.db.execute(
                    "UPDATE swarm_members SET state = 'stopped', active_task_id = NULL, driver_session_id = ?, worktree_path = ? WHERE swarm_id = ? AND name = ?",
                    ("cli-conf-sc", sc_dir_21, sid, "res_cf_sc"),
                )
                await app.state.db.commit()
                # 模拟 4bb21ba 错填后升级到 V22 执行 stop 回执，再 wake
                await ac.post(f"/ingest/v1/swarm/{sid}/members/res_cf_sc/action", headers=j_hdr, json={"action": "stop"})
                t_upg_st = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_upg_st['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "member_state": "stopped", "driver": "cli", "data": {"pending_cleanup_targets": t_upg_st["params"]["pending_cleanup_targets"]}},
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/messages", headers=j_hdr, json={"author": "coordinator", "text": "@res_cf_sc upgrade wake"})
                t_upg_wake = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert t_upg_wake["params"]["driver_session_id"] is None
                assert t_upg_wake["params"]["worktree_path"] is None
                trig_upg = int(t_upg_wake["params"]["trigger_seq"])
                d_sc.client.read_board.return_value = {
                    "head": trig_upg,
                    "messages": [{"seq": trig_upg, "author": "coordinator", "mentions": ["res_cf_sc"], "body": "@res_cf_sc upgrade wake"}],
                }
                d_sc.client.get_swarm.return_value = {"members": [{"name": "res_cf_sc", "state": "working", "active_task_id": t_upg_wake["task_id"]}]}
                d_sc._report_result.reset_mock()
                with _mock.patch("matrix_swarmd.get_scratch_root", return_value=sc_root_21), \
                     _mock.patch.object(
                         matrix_swarmd.DirectCliWorkerDriver,
                         "run_turn",
                         return_value={"returncode": 0, "driver_session_id": "cli-r1-upg", "last_message": "ok", "quota_exhausted": False, "log_tail": ["ok"], "stdout": "ok", "stderr": ""},
                     ) as mock_upg_cli:
                    d_sc.execute_task(t_upg_wake)
                mock_upg_cli.assert_called_once()
                assert d_sc._report_result.call_args.kwargs["status"] == "succeeded"

                # 3b) 存量成员表 + 旧版 4bb21ba stop 回执均已将 R1/old 拼接写入（同一 Paseo ID 先 R2/old、后 R1 无分支，旧 stop 回执同时在成员表与 result.pending_cleanup_targets 写入 R1/old，且本地旧账本亦有该拼接项）：
                # 升级后无论空本地账本新 daemon 还是残留旧账本 daemon 执行 kill，均仅向 R2 发起 1 次 branch -D old（R1 为 0 次）！
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "res_legacy_polluted", "role": "researcher", "workspace_mode": "inherit", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "lp"},
                )
                t_lp_sp = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_lp_sp['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "paseo",
                        "data": {
                            "pending_cleanup_targets": [
                                {"driver": "paseo", "driver_session_id": "sid_lp_r2", "worktree_path": None, "branch_name": "swarm/legacy/r2_old", "repo_root": str(repo_r2)}
                            ]
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/members/res_legacy_polluted/action", headers=j_hdr, json={"action": "wake", "prompt": "r1 wake"})
                t_lp_w2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_lp_w2['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "paseo",
                        "data": {
                            "pending_cleanup_targets": [
                                {"driver": "paseo", "driver_session_id": "sid_lp_r2", "worktree_path": None, "branch_name": None, "repo_root": str(repo_r1)}
                            ]
                        },
                    },
                )
                # 模拟旧版 4bb21ba stop 任务：在 result.pending_cleanup_targets 和 swarm_members 表同时写入拼接出的 R1 + swarm/legacy/r2_old！
                await ac.post(f"/ingest/v1/swarm/{sid}/members/res_legacy_polluted/action", headers=j_hdr, json={"action": "stop"})
                t_lp_old_stop = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                legacy_spliced_pt = {
                    "driver": "paseo",
                    "driver_session_id": "sid_lp_r2",
                    "worktree_path": None,
                    "branch_name": "swarm/legacy/r2_old",
                    "repo_root": str(repo_r1),
                    "stopped": True,
                }
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_lp_old_stop['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "stopped",
                        "driver": "paseo",
                        "driver_session_id": "sid_lp_r2",
                        "branch_name": "swarm/legacy/r2_old",
                        "data": {
                            "stopped_session_ids": ["sid_lp_r2"],
                            "resumable_driver": "paseo",
                            "resumable_repo_root": str(repo_r1),
                            "resumable_task_seq": t_lp_w2["task_seq"],
                            "pending_cleanup_targets": [legacy_spliced_pt],
                        },
                    },
                )
                await app.state.db.execute(
                    "UPDATE swarm_members SET state = 'stopped', active_task_id = NULL, driver_session_id = ?, branch_name = ? WHERE swarm_id = ? AND name = ?",
                    ("sid_lp_r2", "swarm/legacy/r2_old", sid, "res_legacy_polluted"),
                )
                await app.state.db.commit()

                await ac.patch(f"/ingest/v1/swarm/{sid}/members/res_legacy_polluted", headers=j_hdr, json={"action": "kill", "force": True})
                t_lp_k = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert not any(
                    pt.get("repo_root") == str(repo_r1) and pt.get("branch_name") == "swarm/legacy/r2_old"
                    for pt in t_lp_k["params"]["pending_cleanup_targets"]
                )
                lp_br_calls: list[tuple[str, str]] = []

                def _git_lp(r_path, *g_args, **_kw):
                    if g_args[:2] == ("branch", "-D"):
                        lp_br_calls.append((str(r_path), g_args[2]))
                    return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

                # 同时模拟本地旧账本也残留了 legacy_spliced_pt，验证本地旧账本与空本地账本均只向 R2 删 1 次 old！
                d_lp = _make_d("v23-lp.json", "killed", t_lp_k["task_id"], "res_legacy_polluted")
                d_lp._add_persisted_pending_target(sid, "res_legacy_polluted", legacy_spliced_pt)
                with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_lp):
                    d_lp.execute_task(t_lp_k)
                assert d_lp._report_result.call_args.kwargs["status"] == "succeeded"
                assert lp_br_calls == [(str(repo_r2), "swarm/legacy/r2_old")]

                # 3c) #166-1 旧 stop -> V24 wake 失败（保留旧本地账本、Paseo 不可用且 CLI 执行失败重报整份旧账本）-> 空账本新 daemon 执行最终 kill：
                # 严禁将 wake 失败转抄的旧账本 stopped 拼接项当作 R1 新执行佐证，branch -D 仅向 R2 执行 1 次（R1 为 0），重复 kill 为 0！
                await ac.post(
                    f"/ingest/v1/swarm/{sid}/members",
                    headers=j_hdr,
                    json={"name": "res_lp_wake_fail", "role": "researcher", "workspace_mode": "inherit", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "lpwf"},
                )
                t_wf_sp = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_wf_sp['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "paseo",
                        "data": {
                            "pending_cleanup_targets": [
                                {"driver": "paseo", "driver_session_id": "sid_wf_r2", "worktree_path": None, "branch_name": "swarm/legacy/wf_old", "repo_root": str(repo_r2)}
                            ]
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/members/res_lp_wake_fail/action", headers=j_hdr, json={"action": "wake", "prompt": "r1 wake"})
                t_wf_w2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_wf_w2['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": "paseo",
                        "data": {
                            "pending_cleanup_targets": [
                                {"driver": "paseo", "driver_session_id": "sid_wf_r2", "worktree_path": None, "branch_name": None, "repo_root": str(repo_r1)}
                            ]
                        },
                    },
                )
                await ac.post(f"/ingest/v1/swarm/{sid}/members/res_lp_wake_fail/action", headers=j_hdr, json={"action": "stop"})
                t_wf_old_stop = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                wf_spliced_pt = {
                    "driver": "paseo",
                    "driver_session_id": "sid_wf_r2",
                    "worktree_path": None,
                    "branch_name": "swarm/legacy/wf_old",
                    "repo_root": str(repo_r1),
                    "stopped": True,
                }
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_wf_old_stop['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "succeeded",
                        "member_state": "stopped",
                        "driver": "paseo",
                        "driver_session_id": "sid_wf_r2",
                        "branch_name": "swarm/legacy/wf_old",
                        "data": {
                            "stopped_session_ids": ["sid_wf_r2"],
                            "resumable_driver": "paseo",
                            "resumable_repo_root": str(repo_r1),
                            "resumable_task_seq": t_wf_w2["task_seq"],
                            "pending_cleanup_targets": [wf_spliced_pt],
                        },
                    },
                )
                await app.state.db.execute(
                    "UPDATE swarm_members SET state = 'stopped', active_task_id = NULL, driver_session_id = ?, branch_name = ? WHERE swarm_id = ? AND name = ?",
                    ("sid_wf_r2", "swarm/legacy/wf_old", sid, "res_lp_wake_fail"),
                )
                await app.state.db.commit()

                # 在 kill 前用保留旧账本的真实 SDK daemon 执行 wake（模拟 Paseo 不可用降级 CLI 且 CLI 失败重报整份旧账本）
                await ac.post(f"/ingest/v1/swarm/{sid}/messages", headers=j_hdr, json={"author": "coordinator", "text": "@res_lp_wake_fail wake before kill"})
                t_wf_w3 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                assert t_wf_w3["params"]["driver_session_id"] is None
                assert t_wf_w3["params"]["branch_name"] is None
                d_wf_old = _make_d("v24-wf-old.json", "working", t_wf_w3["task_id"], "res_lp_wake_fail", with_paseo=False)
                d_wf_old._add_persisted_pending_target(sid, "res_lp_wake_fail", wf_spliced_pt)
                trig_wf3 = int(t_wf_w3["params"]["trigger_seq"])
                d_wf_old.client.read_board.return_value = {
                    "head": trig_wf3,
                    "messages": [{"seq": trig_wf3, "author": "coordinator", "mentions": ["res_lp_wake_fail"], "body": "@res_lp_wake_fail wake before kill"}],
                }
                d_wf_old.client.get_swarm.return_value = {
                    "swarm": {"repo_root": str(repo_r1)},
                    "members": [
                        {
                            "name": "res_lp_wake_fail",
                            "role": "researcher",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "state": "working",
                            "active_task_id": t_wf_w3["task_id"],
                            "driver_session_id": None,
                            "worktree_path": None,
                            "branch_name": None,
                        }
                    ],
                }
                with _mock.patch.object(
                    matrix_swarmd.DirectCliWorkerDriver,
                    "run_turn",
                    return_value={"returncode": 1, "driver_session_id": None, "raw_output": "cli fail", "quota_exhausted": False, "log_tail": ["fail"]},
                ):
                    d_wf_old.execute_task(t_wf_w3)
                rep_wf_w3 = d_wf_old._report_result.call_args.kwargs
                assert rep_wf_w3["status"] == "failed"
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_wf_w3['task_id']}/result",
                    headers=j_hdr,
                    json={
                        "status": "failed",
                        "driver": rep_wf_w3.get("driver"),
                        "driver_session_id": rep_wf_w3.get("driver_session_id"),
                        "worktree_path": rep_wf_w3.get("worktree_path"),
                        "branch_name": rep_wf_w3.get("branch_name"),
                        "member_state": "blocked",
                        "block_reason": "error",
                        "data": rep_wf_w3.get("data") or {},
                    },
                )
                # 空本地账本新 daemon 执行最终 kill：仅向 R2 删 1 次 wf_old（R1 为 0），重复 kill 为 0！
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/res_lp_wake_fail", headers=j_hdr, json={"action": "kill", "force": True})
                t_wf_k = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                wf_br_calls: list[tuple[str, str]] = []

                def _git_wf(r_path, *g_args, **_kw):
                    if g_args[:2] == ("branch", "-D"):
                        wf_br_calls.append((str(r_path), g_args[2]))
                    return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

                d_wf_clean = _make_d("v24-wf-clean.json", "killed", t_wf_k["task_id"], "res_lp_wake_fail")
                with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_wf):
                    d_wf_clean.execute_task(t_wf_k)
                rep_wf_k = d_wf_clean._report_result.call_args.kwargs
                assert rep_wf_k["status"] == "succeeded"
                assert wf_br_calls == [(str(repo_r2), "swarm/legacy/wf_old")]
                await ac.post(
                    f"/ingest/v1/swarm/daemon/tasks/{t_wf_k['task_id']}/result",
                    headers=j_hdr,
                    json={"status": "succeeded", "member_state": "killed", "data": rep_wf_k["data"]},
                )
                await ac.patch(f"/ingest/v1/swarm/{sid}/members/res_lp_wake_fail", headers=j_hdr, json={"action": "kill", "force": True})
                assert (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"] == []

                # 4) #166-2 R2/old 与缺根（含缺字段与 repo_root=None）audit 经真实 SDK spawn + wake 分两次独立失败回执上报（正反序）：
                # 首次 kill 必须同时清 R1/audit 与 R2/old 各 1 次，重复 kill 为 0！
                for ord_idx, (ord_label, ledger_first, ledger_second) in enumerate(
                    (
                        (
                            "fwd_missing",
                            {"driver": "paseo", "driver_session_id": "sid_split_1", "branch_name": "swarm/split/old_1", "repo_root": str(repo_r2)},
                            {"driver": "paseo", "driver_session_id": "sid_split_1", "branch_name": "swarm/split/audit_1"},
                        ),
                        (
                            "rev_missing",
                            {"driver": "paseo", "driver_session_id": "sid_split_2", "branch_name": "swarm/split/audit_2"},
                            {"driver": "paseo", "driver_session_id": "sid_split_2", "branch_name": "swarm/split/old_2", "repo_root": str(repo_r2)},
                        ),
                        (
                            "fwd_none",
                            {"driver": "paseo", "driver_session_id": "sid_split_3", "branch_name": "swarm/split/old_3", "repo_root": str(repo_r2)},
                            {"driver": "paseo", "driver_session_id": "sid_split_3", "branch_name": "swarm/split/audit_3", "repo_root": None},
                        ),
                        (
                            "rev_none",
                            {"driver": "paseo", "driver_session_id": "sid_split_4", "branch_name": "swarm/split/audit_4", "repo_root": None},
                            {"driver": "paseo", "driver_session_id": "sid_split_4", "branch_name": "swarm/split/old_4", "repo_root": str(repo_r2)},
                        ),
                    ),
                    start=1,
                ):
                    m_sp_nm = f"m_split_{ord_label}"
                    await ac.post(
                        f"/ingest/v1/swarm/{sid}/members",
                        headers=j_hdr,
                        json={"name": m_sp_nm, "role": "verifier", "workspace_mode": "inherit", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "sp"},
                    )
                    t_s1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    d_s1 = _make_d(f"v24-s1-{ord_label}.json", "working", t_s1["task_id"], m_sp_nm, with_paseo=False)
                    d_s1._save_persisted_pending_list(sid, m_sp_nm, [ledger_first])
                    d_s1.client.read_board.return_value = {"head": 1, "messages": []}
                    with _mock.patch.object(
                        matrix_swarmd.DirectCliWorkerDriver,
                        "run_turn",
                        return_value={"returncode": 1, "driver_session_id": None, "raw_output": "fail1", "quota_exhausted": False, "log_tail": ["f1"]},
                    ):
                        d_s1.execute_task(t_s1)
                    rep_s1 = d_s1._report_result.call_args.kwargs
                    assert rep_s1["status"] == "failed"
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_s1['task_id']}/result",
                        headers=j_hdr,
                        json={
                            "status": "failed",
                            "driver": rep_s1.get("driver"),
                            "member_state": "blocked",
                            "block_reason": "error",
                            "data": rep_s1.get("data") or {},
                        },
                    )

                    await ac.post(f"/ingest/v1/swarm/{sid}/members/{m_sp_nm}/action", headers=j_hdr, json={"action": "wake", "prompt": "w2"})
                    t_s2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    d_s2 = _make_d(f"v24-s2-{ord_label}.json", "working", t_s2["task_id"], m_sp_nm, with_paseo=False)
                    d_s2._save_persisted_pending_list(sid, m_sp_nm, [ledger_second])
                    trig_s2 = int(t_s2["params"].get("trigger_seq") or 2)
                    d_s2.client.read_board.return_value = {
                        "head": trig_s2,
                        "messages": [{"seq": trig_s2, "author": "coordinator", "mentions": [m_sp_nm], "body": f"@{m_sp_nm} w2"}],
                    }
                    d_s2.client.get_swarm.return_value = {
                        "swarm": {"repo_root": str(repo_r1)},
                        "members": [
                            {
                                "name": m_sp_nm,
                                "role": "verifier",
                                "workspace_mode": "inherit",
                                "owned_paths": [],
                                "state": "working",
                                "active_task_id": t_s2["task_id"],
                                "driver_session_id": None,
                                "worktree_path": None,
                                "branch_name": None,
                            }
                        ],
                    }
                    with _mock.patch.object(
                        matrix_swarmd.DirectCliWorkerDriver,
                        "run_turn",
                        return_value={"returncode": 1, "driver_session_id": None, "raw_output": "fail2", "quota_exhausted": False, "log_tail": ["f2"]},
                    ):
                        d_s2.execute_task(t_s2)
                    rep_s2 = d_s2._report_result.call_args.kwargs
                    assert rep_s2["status"] == "failed"
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_s2['task_id']}/result",
                        headers=j_hdr,
                        json={
                            "status": "failed",
                            "driver": rep_s2.get("driver"),
                            "member_state": "blocked",
                            "block_reason": "error",
                            "data": rep_s2.get("data") or {},
                        },
                    )

                    await ac.patch(f"/ingest/v1/swarm/{sid}/members/{m_sp_nm}", headers=j_hdr, json={"action": "kill", "force": True})
                    t_sk = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    sp_br_calls: list[tuple[str, str]] = []

                    def _git_sp(r_path, *g_args, **_kw):
                        if g_args[:2] == ("branch", "-D"):
                            sp_br_calls.append((str(r_path), g_args[2]))
                        return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

                    d_sk = _make_d(f"v24-sk-{ord_label}.json", "killed", t_sk["task_id"], m_sp_nm)
                    with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_sp):
                        d_sk.execute_task(t_sk)
                    rep_sk = d_sk._report_result.call_args.kwargs
                    assert rep_sk["status"] == "succeeded"
                    assert len(sp_br_calls) == 2
                    assert set(sp_br_calls) == {
                        (str(repo_r1), f"swarm/split/audit_{ord_idx}"),
                        (str(repo_r2), f"swarm/split/old_{ord_idx}"),
                    }
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_sk['task_id']}/result",
                        headers=j_hdr,
                        json={"status": "succeeded", "member_state": "killed", "data": rep_sk["data"]},
                    )
                    await ac.patch(f"/ingest/v1/swarm/{sid}/members/{m_sp_nm}", headers=j_hdr, json={"action": "kill", "force": True})
                    assert (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"] == []

                # 5) #173-1 R1 CLI 执行回执产出 audit -> 旧 stop 误带 R2 另一 Paseo ID + stopped=true + 同名 audit -> R1 CLI wake 失败（顶层 branch_name=audit）：
                # 无论该次失败回执是否转抄旧 R2 stopped 项，空账本新 daemon 执行 kill 均只能向 R1 发起 1 次 branch -D audit（R2 严格为 0）！
                for echo_flag in (False, True):
                    m_e_nm = f"m_echo_{int(echo_flag)}"
                    await ac.post(
                        f"/ingest/v1/swarm/{sid}/members",
                        headers=j_hdr,
                        json={"name": m_e_nm, "role": "author", "workspace_mode": "worktree", "driver": "cli", "provider_model": "codex/gpt-6.3-astra@max", "owned_paths": [f"echo_{int(echo_flag)}/"], "brief": "e"},
                    )
                    t_e1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    e_audit_br = f"swarm/v25/audit_{int(echo_flag)}"
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_e1['task_id']}/result",
                        headers=j_hdr,
                        json={
                            "status": "succeeded",
                            "driver": "cli",
                            "driver_session_id": f"cli-e1-{int(echo_flag)}",
                            "branch_name": e_audit_br,
                            "member_state": "waiting",
                        },
                    )
                    await ac.post(f"/ingest/v1/swarm/{sid}/members/{m_e_nm}/action", headers=j_hdr, json={"action": "stop"})
                    t_e_st = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    bogus_r2_paseo_pt = {
                        "driver": "paseo",
                        "driver_session_id": f"paseo-r2-other-{int(echo_flag)}",
                        "branch_name": e_audit_br,
                        "repo_root": str(repo_r2),
                        "stopped": True,
                    }
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_e_st['task_id']}/result",
                        headers=j_hdr,
                        json={
                            "status": "succeeded",
                            "member_state": "stopped",
                            "driver": "cli",
                            "driver_session_id": f"cli-e1-{int(echo_flag)}",
                            "branch_name": e_audit_br,
                            "data": {
                                "resumable_driver": "cli",
                                "resumable_repo_root": str(repo_r1),
                                "resumable_task_seq": t_e1["task_seq"],
                                "pending_cleanup_targets": [
                                    {"driver": "cli", "driver_session_id": f"cli-e1-{int(echo_flag)}", "branch_name": e_audit_br, "repo_root": str(repo_r1)},
                                    bogus_r2_paseo_pt,
                                ],
                            },
                        },
                    )
                    await ac.post(f"/ingest/v1/swarm/{sid}/members/{m_e_nm}/action", headers=j_hdr, json={"action": "wake", "prompt": "w_echo"})
                    t_e_w = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    wake_pts = (
                        [
                            {"driver": "cli", "driver_session_id": f"cli-e1-{int(echo_flag)}", "branch_name": e_audit_br, "repo_root": str(repo_r1)},
                            bogus_r2_paseo_pt,
                        ]
                        if echo_flag
                        else [{"driver": "cli", "driver_session_id": f"cli-e1-{int(echo_flag)}", "branch_name": e_audit_br, "repo_root": str(repo_r1)}]
                    )
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_e_w['task_id']}/result",
                        headers=j_hdr,
                        json={
                            "status": "failed",
                            "driver": "cli",
                            "branch_name": e_audit_br,
                            "member_state": "blocked",
                            "block_reason": "error",
                            "data": {"executed_driver": "cli", "pending_cleanup_targets": wake_pts},
                        },
                    )
                    await ac.patch(f"/ingest/v1/swarm/{sid}/members/{m_e_nm}", headers=j_hdr, json={"action": "kill", "force": True})
                    t_e_k = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    e_br_calls: list[tuple[str, str]] = []

                    def _git_e(r_path, *g_args, **_kw):
                        if g_args[:2] == ("branch", "-D"):
                            e_br_calls.append((str(r_path), g_args[2]))
                        return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

                    d_ek = _make_d(f"v25-ek-{int(echo_flag)}.json", "killed", t_e_k["task_id"], m_e_nm)
                    with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_e):
                        d_ek.execute_task(t_e_k)
                    assert d_ek._report_result.call_args.kwargs["status"] == "succeeded"
                    assert e_br_calls == [(str(repo_r1), e_audit_br)]

                # 6) #173-2 无 origin_task_id 的两份未核实旧账本经真实 SDK spawn + wake 失败分别转报（正反序）：
                # 6a) 两仓同一路径且登记查询均超时 -> 先查两仓、worktree remove 为 0、失败回执完整保留双仓！
                # 6b) 两仓不同会话同名分支 -> 首次 kill 同时清 R1 与 R2 同名分支各 1 次并报 succeeded，重复 kill 为 0！
                shared_ambig_wt = tmp_path / "shared_worktrees" / "wt_v25_ambig_same"
                shared_ambig_wt.mkdir(parents=True, exist_ok=True)
                for ord_tag_p, rp_a, rp_b in (("r1_r2", str(repo_r1), str(repo_r2)), ("r2_r1", str(repo_r2), str(repo_r1))):
                    m_ap = f"m_ambig_path_{ord_tag_p}"
                    await ac.post(
                        f"/ingest/v1/swarm/{sid}/members",
                        headers=j_hdr,
                        json={"name": m_ap, "role": "verifier", "workspace_mode": "inherit", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "ap"},
                    )
                    t_ap1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    d_ap1 = _make_d(f"v25-ap1-{ord_tag_p}.json", "working", t_ap1["task_id"], m_ap, with_paseo=False)
                    d_ap1._save_persisted_pending_list(
                        sid, m_ap, [{"driver": "paseo", "driver_session_id": f"sid_ap_a_{ord_tag_p}", "worktree_path": str(shared_ambig_wt), "repo_root": rp_a}]
                    )
                    d_ap1.client.read_board.return_value = {"head": 1, "messages": []}
                    with _mock.patch.object(
                        matrix_swarmd.DirectCliWorkerDriver,
                        "run_turn",
                        return_value={"returncode": 1, "driver_session_id": None, "raw_output": "f1", "quota_exhausted": False, "log_tail": ["f1"]},
                    ):
                        d_ap1.execute_task(t_ap1)
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_ap1['task_id']}/result",
                        headers=j_hdr,
                        json={"status": "failed", "driver": "cli", "member_state": "blocked", "block_reason": "error", "data": d_ap1._report_result.call_args.kwargs.get("data") or {}},
                    )

                    await ac.post(f"/ingest/v1/swarm/{sid}/members/{m_ap}/action", headers=j_hdr, json={"action": "wake", "prompt": "ap2"})
                    t_ap2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    d_ap2 = _make_d(f"v25-ap2-{ord_tag_p}.json", "working", t_ap2["task_id"], m_ap, with_paseo=False)
                    d_ap2._save_persisted_pending_list(
                        sid, m_ap, [{"driver": "paseo", "driver_session_id": f"sid_ap_b_{ord_tag_p}", "worktree_path": str(shared_ambig_wt), "repo_root": rp_b}]
                    )
                    trig_ap2 = int(t_ap2["params"].get("trigger_seq") or 2)
                    d_ap2.client.read_board.return_value = {
                        "head": trig_ap2,
                        "messages": [{"seq": trig_ap2, "author": "coordinator", "mentions": [m_ap], "body": f"@{m_ap} ap2"}],
                    }
                    d_ap2.client.get_swarm.return_value = {
                        "swarm": {"repo_root": str(repo_r1)},
                        "members": [{"name": m_ap, "role": "verifier", "workspace_mode": "inherit", "owned_paths": [], "state": "working", "active_task_id": t_ap2["task_id"]}],
                    }
                    with _mock.patch.object(
                        matrix_swarmd.DirectCliWorkerDriver,
                        "run_turn",
                        return_value={"returncode": 1, "driver_session_id": None, "raw_output": "f2", "quota_exhausted": False, "log_tail": ["f2"]},
                    ):
                        d_ap2.execute_task(t_ap2)
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_ap2['task_id']}/result",
                        headers=j_hdr,
                        json={"status": "failed", "driver": "cli", "member_state": "blocked", "block_reason": "error", "data": d_ap2._report_result.call_args.kwargs.get("data") or {}},
                    )

                    await ac.patch(f"/ingest/v1/swarm/{sid}/members/{m_ap}", headers=j_hdr, json={"action": "kill", "force": True})
                    t_apk = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    ap_list_repos: list[str] = []
                    ap_remove_calls: list[tuple[str, str]] = []

                    def _git_ap_timeout(r_path, *g_args, **_kw):
                        if g_args[:2] == ("worktree", "list"):
                            ap_list_repos.append(str(r_path))
                            raise _sp.TimeoutExpired(["git", *g_args], 10.0)
                        if g_args[:2] == ("worktree", "remove"):
                            ap_remove_calls.append((str(r_path), g_args[-1]))
                        return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

                    d_apk = _make_d(f"v25-apk-{ord_tag_p}.json", "killed", t_apk["task_id"], m_ap)
                    with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_ap_timeout):
                        d_apk.execute_task(t_apk)
                    rep_apk = d_apk._report_result.call_args.kwargs
                    assert rep_apk["status"] == "failed"
                    assert ap_remove_calls == []
                    assert set(ap_list_repos) == {str(repo_r1), str(repo_r2)}
                    ret_repos = {
                        str(pt.get("repo_root") or "")
                        for pt in (rep_apk.get("data", {}).get("pending_cleanup_targets") or [])
                        if pt.get("worktree_path") == str(shared_ambig_wt)
                    }
                    assert ret_repos == {str(repo_r1), str(repo_r2)}

                for ord_tag_b, rp_a, rp_b in (("r1_r2", str(repo_r1), str(repo_r2)), ("r2_r1", str(repo_r2), str(repo_r1))):
                    m_ab = f"m_ambig_br_{ord_tag_b}"
                    same_br_nm = f"swarm/v25/same_br_{ord_tag_b}"
                    await ac.post(
                        f"/ingest/v1/swarm/{sid}/members",
                        headers=j_hdr,
                        json={"name": m_ab, "role": "verifier", "workspace_mode": "inherit", "driver": "paseo", "provider_model": "codex/gpt-6.3-astra@max", "brief": "ab"},
                    )
                    t_ab1 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    d_ab1 = _make_d(f"v25-ab1-{ord_tag_b}.json", "working", t_ab1["task_id"], m_ab, with_paseo=False)
                    d_ab1._save_persisted_pending_list(
                        sid, m_ab, [{"driver": "paseo", "driver_session_id": f"sid_ab_a_{ord_tag_b}", "branch_name": same_br_nm, "repo_root": rp_a}]
                    )
                    d_ab1.client.read_board.return_value = {"head": 1, "messages": []}
                    with _mock.patch.object(
                        matrix_swarmd.DirectCliWorkerDriver,
                        "run_turn",
                        return_value={"returncode": 1, "driver_session_id": None, "raw_output": "f1", "quota_exhausted": False, "log_tail": ["f1"]},
                    ):
                        d_ab1.execute_task(t_ab1)
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_ab1['task_id']}/result",
                        headers=j_hdr,
                        json={"status": "failed", "driver": "cli", "member_state": "blocked", "block_reason": "error", "data": d_ab1._report_result.call_args.kwargs.get("data") or {}},
                    )

                    await ac.post(f"/ingest/v1/swarm/{sid}/members/{m_ab}/action", headers=j_hdr, json={"action": "wake", "prompt": "ab2"})
                    t_ab2 = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    d_ab2 = _make_d(f"v25-ab2-{ord_tag_b}.json", "working", t_ab2["task_id"], m_ab, with_paseo=False)
                    d_ab2._save_persisted_pending_list(
                        sid, m_ab, [{"driver": "paseo", "driver_session_id": f"sid_ab_b_{ord_tag_b}", "branch_name": same_br_nm, "repo_root": rp_b}]
                    )
                    trig_ab2 = int(t_ab2["params"].get("trigger_seq") or 2)
                    d_ab2.client.read_board.return_value = {
                        "head": trig_ab2,
                        "messages": [{"seq": trig_ab2, "author": "coordinator", "mentions": [m_ab], "body": f"@{m_ab} ab2"}],
                    }
                    d_ab2.client.get_swarm.return_value = {
                        "swarm": {"repo_root": str(repo_r1)},
                        "members": [{"name": m_ab, "role": "verifier", "workspace_mode": "inherit", "owned_paths": [], "state": "working", "active_task_id": t_ab2["task_id"]}],
                    }
                    with _mock.patch.object(
                        matrix_swarmd.DirectCliWorkerDriver,
                        "run_turn",
                        return_value={"returncode": 1, "driver_session_id": None, "raw_output": "f2", "quota_exhausted": False, "log_tail": ["f2"]},
                    ):
                        d_ab2.execute_task(t_ab2)
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_ab2['task_id']}/result",
                        headers=j_hdr,
                        json={"status": "failed", "driver": "cli", "member_state": "blocked", "block_reason": "error", "data": d_ab2._report_result.call_args.kwargs.get("data") or {}},
                    )

                    await ac.patch(f"/ingest/v1/swarm/{sid}/members/{m_ab}", headers=j_hdr, json={"action": "kill", "force": True})
                    t_abk = (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"][0]
                    ab_br_calls: list[tuple[str, str]] = []

                    def _git_ab(r_path, *g_args, **_kw):
                        if g_args[:2] == ("branch", "-D"):
                            ab_br_calls.append((str(r_path), g_args[2]))
                        return _sp.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

                    d_abk = _make_d(f"v25-abk-{ord_tag_b}.json", "killed", t_abk["task_id"], m_ab)
                    with _mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_ab):
                        d_abk.execute_task(t_abk)
                    rep_abk = d_abk._report_result.call_args.kwargs
                    assert rep_abk["status"] == "succeeded"
                    assert len(ab_br_calls) == 2
                    assert set(ab_br_calls) == {(str(repo_r1), same_br_nm), (str(repo_r2), same_br_nm)}
                    await ac.post(
                        f"/ingest/v1/swarm/daemon/tasks/{t_abk['task_id']}/result",
                        headers=j_hdr,
                        json={"status": "succeeded", "member_state": "killed", "data": rep_abk["data"]},
                    )
                    await ac.patch(f"/ingest/v1/swarm/{sid}/members/{m_ab}", headers=j_hdr, json={"action": "kill", "force": True})
                    assert (await ac.post("/ingest/v1/swarm/daemon/poll", headers=j_hdr, json={"timeout_sec": 0.01})).json()["tasks"] == []

    _aio.run(_run_v21())
