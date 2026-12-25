"""Swarm [done] 结项自动销毁后台托管会话、保护未合入工作树与不误杀交互会话专项测试。"""

from __future__ import annotations

import json
from pathlib import Path

from starlette.testclient import TestClient

from conftest import auth_headers, create_seeded_test_app as create_app, make_test_settings


def _node_bearer(tokens_file: Path, node_id: str = "dev-laptop") -> dict[str, str]:
    tokens = json.loads(tokens_file.read_text(encoding="utf-8"))
    return {"Authorization": f"Bearer {tokens[node_id]}"}


def test_closeout_done_auto_tears_down_managed_workers_and_preserves_unmerged_worktrees(tmp_path: Path) -> None:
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
                        "models": ["claude-opus-5-6@max"],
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
            json={"title": "Closeout Teardown Test", "project": "matrix-monitor", "repo_root": "/tmp/repo"},
        ).json()
        sid = created["swarm"]["swarm_id"]

        # 添加 3 个后台托管 Worker（1 个只读 verifier、1 个已合入 author、1 个未合入 author）+ 1 个外部交互 attach 成员
        add_res = client.post(
            f"/ingest/v1/swarm/{sid}/members",
            headers=node_hdr,
            json={
                "members": [
                    {
                        "name": "verifier",
                        "role": "verifier",
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Audit slice.",
                    },
                    {
                        "name": "merged-author",
                        "role": "author",
                        "driver": "paseo",
                        "owned_paths": ["hub/"],
                        "brief": "Implement hub slice.",
                    },
                    {
                        "name": "unmerged-author",
                        "role": "author",
                        "driver": "cli",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "owned_paths": ["sdk/"],
                        "brief": "Implement sdk slice.",
                    },
                ],
            },
        )
        assert add_res.status_code == 200, add_res.text

        join_res = client.post(
            "/ingest/v1/swarm/join",
            headers=node_hdr,
            json={
                "swarm_id": sid,
                "name": "human-peer",
                "role": "verifier",
                "agent_kind": "codex",
            },
        )
        assert join_res.status_code == 200, join_res.text

        # 消费首启 spawn_worker 并写入各自会话句柄与工作树状态
        polled = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.02, "max_tasks": 10},
        ).json()
        spawn_tasks = {t["member_name"]: t["task_id"] for t in polled["tasks"] if t["action"] == "spawn_worker"}
        assert set(spawn_tasks.keys()) == {"verifier", "merged-author", "unmerged-author"}

        # 1) verifier: waiting + paseo session p_ver_1
        r1 = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{spawn_tasks['verifier']}/result",
            headers=node_hdr,
            json={
                "status": "succeeded",
                "driver": "paseo",
                "driver_session_id": "p_ver_1",
                "worktree_path": "/tmp/repo",
                "member_state": "waiting",
            },
        )
        assert r1.status_code == 200

        # 2) merged-author: 已产出分支并已记录 merged_commit
        client.post(
            f"/ingest/v1/swarm/{sid}/members/merged-author/artifact",
            headers=node_hdr,
            json={
                "task_id": spawn_tasks["merged-author"],
                "head_commit": "aaa1111",
                "branch_name": f"swarm/{sid}/merged-author",
                "worktree_path": f"/tmp/repo/.swarm/worktrees/{sid}/merged-author",
                "changed_files": ["hub/a.py"],
                "diff_stat": {"files": 1},
                "diff_patch": "+ok\n",
                "log_tail": ["done"],
            },
        )
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{spawn_tasks['merged-author']}/result",
            headers=node_hdr,
            json={
                "status": "succeeded",
                "driver": "paseo",
                "driver_session_id": "p_merged_2",
                "worktree_path": f"/tmp/repo/.swarm/worktrees/{sid}/merged-author",
                "branch_name": f"swarm/{sid}/merged-author",
                "head_commit": "aaa1111",
                "merged_commit": "bbb2222",
                "member_state": "waiting",
            },
        )

        # 3) unmerged-author: 尚有未合入提交 head_commit/diff_patch 且 merged_commit 为空
        client.post(
            f"/ingest/v1/swarm/{sid}/members/unmerged-author/artifact",
            headers=node_hdr,
            json={
                "task_id": spawn_tasks["unmerged-author"],
                "head_commit": "ccc3333",
                "branch_name": f"swarm/{sid}/unmerged-author",
                "worktree_path": f"/tmp/repo/.swarm/worktrees/{sid}/unmerged-author",
                "changed_files": ["sdk/b.py"],
                "diff_stat": {"files": 1},
                "diff_patch": "+wip\n",
                "log_tail": ["wip"],
            },
        )
        client.post(
            f"/ingest/v1/swarm/daemon/tasks/{spawn_tasks['unmerged-author']}/result",
            headers=node_hdr,
            json={
                "status": "succeeded",
                "driver": "cli",
                "driver_session_id": "cli_unmerged_3",
                "worktree_path": f"/tmp/repo/.swarm/worktrees/{sid}/unmerged-author",
                "branch_name": f"swarm/{sid}/unmerged-author",
                "head_commit": "ccc3333",
                "member_state": "waiting",
            },
        )

        # Coordinator 发布无 @ 的 [done] 总结帖结项
        done_res = client.post(
            f"/ingest/v1/swarm/{sid}/messages",
            headers=node_hdr,
            json={
                "author": "coordinator",
                "channel": "main",
                "text": "[done] All verified slices shipped cleanly.",
            },
        )
        assert done_res.status_code == 200, done_res.text
        assert done_res.json()["ok"] is True

        # 拉取结项自动派发的 kill_worker 任务
        kill_poll = client.post(
            "/ingest/v1/swarm/daemon/poll",
            headers=node_hdr,
            json={"timeout_sec": 0.02, "max_tasks": 10},
        ).json()
        kill_by_member = {t["member_name"]: t for t in kill_poll["tasks"] if t["action"] == "kill_worker"}
        assert set(kill_by_member.keys()) == {"verifier", "merged-author", "unmerged-author"}

        # verifier 与 merged-author 应执行完整会话 + 工作树清理 (preserve_worktree=False)
        assert kill_by_member["verifier"]["params"]["driver_session_id"] == "p_ver_1"
        assert kill_by_member["verifier"]["params"]["preserve_worktree"] is False

        assert kill_by_member["merged-author"]["params"]["driver_session_id"] == "p_merged_2"
        assert kill_by_member["merged-author"]["params"]["preserve_worktree"] is False
        assert kill_by_member["merged-author"]["params"]["branch_name"] == f"swarm/{sid}/merged-author"

        # unmerged-author 必须以 preserve_worktree=True 仅销毁会话，不传顶层 worktree_path/branch_name 误删未合入分支
        assert kill_by_member["unmerged-author"]["params"]["driver_session_id"] == "cli_unmerged_3"
        assert kill_by_member["unmerged-author"]["params"]["preserve_worktree"] is True
        assert kill_by_member["unmerged-author"]["params"]["worktree_path"] is None
        assert kill_by_member["unmerged-author"]["params"]["branch_name"] is None

        # 上报 unmerged-author 的仅销会话回执后，若无 force=true 再次调 kill 仍须触发 409 UNMERGED_WORKTREE 保护
        uk_tid = kill_by_member["unmerged-author"]["task_id"]
        uk_rep = client.post(
            f"/ingest/v1/swarm/daemon/tasks/{uk_tid}/result",
            headers=node_hdr,
            json={
                "status": "succeeded",
                "member_state": "killed",
                "data": {
                    "cleaned_cli_session_ids": ["cli_unmerged_3"],
                    "cleaned_worktree_keys": [],
                    "cleaned_repo_branches": [],
                    "pending_cleanup_targets": [],
                },
            },
        )
        assert uk_rep.status_code == 200

        accidental_kill = client.patch(
            f"/ingest/v1/swarm/{sid}/members/unmerged-author",
            headers=node_hdr,
            json={"action": "kill", "force": False},
        )
        assert accidental_kill.status_code == 409
        assert accidental_kill.json()["detail"]["code"] == "UNMERGED_WORKTREE"

        forced_kill = client.patch(
            f"/ingest/v1/swarm/{sid}/members/unmerged-author",
            headers=node_hdr,
            json={"action": "kill", "force": True},
        )
        assert forced_kill.status_code == 200

        # 核验 Swarm 已标记 completed，且外部交互 attach 会话 human-peer 与 coordinator 未被误标为 killed
        detail = client.get(f"/api/v1/swarm/{sid}", headers=web_hdr).json()
        assert detail["swarm"]["status"] == "completed"
        states = {m["name"]: m["state"] for m in detail["members"]}
        assert states["coordinator"] != "killed"
        assert states["human-peer"] != "killed"
        assert states["verifier"] == "killed"
        assert states["merged-author"] == "killed"
        assert states["unmerged-author"] == "killed"
