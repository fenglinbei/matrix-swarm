"""matrix_swarmd Git Worktree 隔离、脱敏 Diff 采集、一键合入与 Paseo/CLI 驱动测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SDK_DIR = Path(__file__).resolve().parent.parent.parent / "matrix_swarm" / "sdk"

from matrix_swarm.sdk import matrix_swarm, matrix_swarmd  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


class TestMatrixSwarmdWorktreeAndDrivers(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "demo-repo"
        self.repo.mkdir(parents=True)
        _git(self.repo, "init")
        _git(self.repo, "config", "user.email", "swarm-test@example.com")
        _git(self.repo, "config", "user.name", "Matrix Swarm Test")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.repo / ".worktreeinclude").write_text("local.cfg\n.env\n", encoding="utf-8")
        (self.repo / "local.cfg").write_text("DEV_PORT=18770\n", encoding="utf-8")
        (self.repo / ".env").write_text("SECRET_TOKEN=never_copy\n", encoding="utf-8")
        _git(self.repo, "add", "src/app.py", ".worktreeinclude")
        _git(self.repo, "commit", "-m", "initial commit")
        self.base_sha = _git(self.repo, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_worktree_lifecycle_diff_redaction_and_merge_slice(self) -> None:
        wt_path_str, branch, base = matrix_swarmd.GitWorktreeManager.ensure_worktree(
            str(self.repo),
            swarm_id="swm_t01",
            member_name="api",
            base_ref=self.base_sha,
        )
        wt = Path(wt_path_str)
        self.assertTrue(wt.is_dir())
        self.assertEqual(branch, "swarm/swm_t01/api")
        self.assertEqual(base, self.base_sha)

        # .worktreeinclude 应自动复制安全的 local.cfg，但跳过敏感的 .env
        self.assertTrue((wt / "local.cfg").is_file())
        self.assertFalse((wt / ".env").exists())
        # 删除 local.cfg 以测试干净切片合入
        (wt / "local.cfg").unlink()

        # 修改代码并新增测试文件，同时故意放一个敏感文件验证采集脱敏与提交拦截
        (wt / "src" / "app.py").write_text(
            "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
            encoding="utf-8",
        )
        (wt / "src" / "test_app.py").write_text("from app import mul\nassert mul(2, 3) == 6\n", encoding="utf-8")
        (wt / ".env.local").write_text("PRIVATE_KEY=top-secret\n", encoding="utf-8")

        art = matrix_swarmd.GitWorktreeManager.collect_artifact(str(wt), base_commit=self.base_sha)
        self.assertIn("src/app.py", art["changed_files"])
        self.assertIn("src/test_app.py", art["changed_files"])
        self.assertNotIn("top-secret", art["diff_patch"])
        self.assertIn("REDACTED SENSITIVE NEW FILE", art["diff_patch"])

        # 含敏感文件时自动提交必须报错拒绝
        with self.assertRaises(RuntimeError):
            matrix_swarmd.GitWorktreeManager.commit_clean_worktree_changes(
                str(wt), swarm_id="swm_t01", member_name="api"
            )

        # 移除敏感临时文件后，执行 merge_slice 合入主工作区并自动回收 Worktree
        (wt / ".env.local").unlink()
        # 清理主工作区未入库测试夹具文件使主树保持干净再合入
        (self.repo / "local.cfg").unlink()
        (self.repo / ".env").unlink()

        merged_sha, msg = matrix_swarmd.GitWorktreeManager.merge_slice(
            "swm_t01",
            {
                "member_name": "api",
                "source_node": "dev-laptop",
                "home_node": "dev-laptop",
                "repo_root": str(self.repo),
                "branch_name": branch,
                "worktree_path": str(wt),
                "cleanup_worktree": True,
            },
        )
        self.assertTrue(merged_sha)
        self.assertNotEqual(merged_sha, self.base_sha)
        self.assertIn("Merged", msg)
        self.assertTrue((self.repo / "src" / "test_app.py").is_file())
        self.assertIn("def mul", (self.repo / "src" / "app.py").read_text(encoding="utf-8"))
        self.assertFalse(wt.exists())

    def test_paseo_and_cli_driver_commands_and_quota_detection(self) -> None:
        self.assertTrue(matrix_swarmd.detect_quota_exhaustion("Error: 429 Too Many Requests - usage limit"))
        self.assertTrue(matrix_swarmd.detect_quota_exhaustion("Anthropic rate_limit_error"))
        self.assertFalse(matrix_swarmd.detect_quota_exhaustion("AssertionError: expected 200 got 404"))

        paseo = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", dict(os.environ))
        cmd = paseo.build_spawn_cmd(
            "swm_abc",
            {
                "member_name": "impl",
                "role": "author",
                "provider_model": "claude/claude-opus-5-5@max",
                "repo_root": str(self.repo),
                "workspace_mode": "worktree",
                "branch_name": "swarm/swm_abc/impl",
                "base_branch": "main",
            },
            "Implement feature X",
        )
        self.assertIn("--new-workspace", cmd)
        self.assertIn("worktree", cmd)
        self.assertIn("claude/claude-opus-5-5", cmd)
        self.assertNotIn("claude/claude-opus-5-5@max", cmd)
        self.assertIn("--thinking", cmd)
        self.assertIn("max", cmd)
        self.assertIn("refs/heads/main", cmd)

        with mock.patch("matrix_swarmd.find_cli_binary", side_effect=lambda name: f"/bin/{name}"):
            g_cmd, g_fam = matrix_swarmd.DirectCliWorkerDriver.build_cli_command(
                "antigravity/gemini-4-neon-xhigh",
                "Implement slice",
                session_id="conv_neon_1",
            )
            self.assertEqual(g_fam, "gemini")
            self.assertIn("gemini-4-neon-xhigh", g_cmd)
            self.assertIn("--resume", g_cmd)
            self.assertIn("conv_neon_1", g_cmd)

            c_cmd, c_fam = matrix_swarmd.DirectCliWorkerDriver.build_cli_command(
                "claude/claude-opus-5-5@xhigh",
                "Visual review #3",
                session_id="sess_99",
            )
            self.assertEqual(c_fam, "claude")
            self.assertIn("claude-opus-5-5", c_cmd)
            self.assertIn("--effort", c_cmd)
            self.assertIn("xhigh", c_cmd)
            self.assertIn("--resume", c_cmd)
            self.assertIn("sess_99", c_cmd)

            x_cmd, x_fam = matrix_swarmd.DirectCliWorkerDriver.build_cli_command(
                "codex/gpt-6.3-astra@max",
                "Code review #3",
                session_id="thd_42",
            )
            self.assertEqual(x_fam, "codex")
            self.assertEqual(x_cmd[:4], ["/bin/codex", "exec", "resume", "--json"])
            self.assertIn('model_reasoning_effort="max"', x_cmd)


    def test_discover_agy_cli_env_isolated_and_respects_override(self) -> None:
        base = {"PATH": "/usr/bin", "HOME": "/tmp/u", "HTTPS_PROXY": "http://127.0.0.1:24421"}
        generic = matrix_swarm.discover_local_proxy_env(base)
        self.assertNotIn("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", generic)

        explicit_zero = matrix_swarm.discover_agy_cli_env(
            {**base, "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "0"},
            force_file_storage=True,
        )
        self.assertEqual(explicit_zero["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"], "0")

        forced = matrix_swarm.discover_agy_cli_env(base, force_file_storage=True)
        self.assertEqual(forced["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"], "1")
        self.assertEqual(forced["HTTPS_PROXY"], "http://127.0.0.1:24421")

        default_env = matrix_swarm.discover_agy_cli_env(base)
        self.assertNotIn("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", default_env)

    def test_cli_error_classification_redaction_and_late_quota(self) -> None:
        oauth_raw = (
            '{"status":"ERROR","error":"authentication failed or timed out"}\n'
            "Authentication required. Visit https://accounts.google.com/o/oauth2/auth"
            "?client_id=abc&code_challenge=SECRET_CHALLENGE&state=S123"
        )
        kind, msg = matrix_swarmd.classify_safe_worker_error(
            driver="CLI", family="gemini", returncode=1, raw_text=oauth_raw
        )
        self.assertEqual(kind, "error")
        self.assertIn("authentication required", msg)
        self.assertNotIn("SECRET_CHALLENGE", msg)
        self.assertNotIn("accounts.google.com", msg)

        late_quota = ("x" * 750) + " Error: 429 Too Many Requests - quota_exceeded"
        kind_q, msg_q = matrix_swarmd.classify_safe_worker_error(
            driver="CLI", family="gemini", returncode=1, raw_text=late_quota
        )
        self.assertEqual(kind_q, "quota")
        self.assertIn("quota exhausted", msg_q)

        red = matrix_swarmd.redact_sensitive_text(
            "Authorization: Bearer abc.def.ghi access_token=tok123 "
            "https://accounts.google.com/o/oauth2/auth?code_challenge=zzz"
        )
        self.assertNotIn("abc.def.ghi", red)
        self.assertNotIn("tok123", red)
        self.assertNotIn("code_challenge=zzz", red)

    def test_cli_run_turn_uses_agy_env_and_sanitizes_timeout(self) -> None:
        captured: dict = {}

        def _fake_run(cmd, cwd, env, capture_output, text, timeout):
            captured["env"] = dict(env)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        with mock.patch("matrix_swarmd.find_cli_binary", return_value="/bin/agy"), \
             mock.patch.dict(os.environ, {"AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1"}, clear=False), \
             mock.patch("matrix_swarmd.subprocess.run", side_effect=_fake_run):
            with self.assertRaises(matrix_swarmd.SafeWorkerError) as ctx:
                matrix_swarmd.DirectCliWorkerDriver.run_turn(
                    swarm_id="swm_t",
                    member_name="m1",
                    provider_model="antigravity/gemini-4-neon-xhigh",
                    cwd="/tmp",
                    prompt="TOP_SECRET_PROMPT_BODY",
                    timeout_sec=5.0,
                )
        self.assertEqual(captured["env"].get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"), "1")
        self.assertNotIn("TOP_SECRET_PROMPT_BODY", str(ctx.exception))
        self.assertNotIn("/bin/agy", str(ctx.exception))
        self.assertIn("timed out", str(ctx.exception))

    def test_cli_failure_does_not_push_artifact_and_preserves_safe_error(self) -> None:
        daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        daemon.client = mock.MagicMock()
        daemon.client.node_id = "gpu-box-01"
        daemon.client.read_board.return_value = {"head": 1}
        daemon.client.get_swarm.return_value = {"members": [{"name": "g1", "state": "working", "active_task_id": "t_1"}]}
        daemon.paseo_driver = None
        daemon._lock = mock.MagicMock()
        daemon._active_workers = {}
        daemon._report_result = mock.MagicMock()
        fake_res = {
            "returncode": 1,
            "family": "gemini",
            "driver_session_id": None,
            "summary": "",
            "raw_output": "x" * 700 + " authentication failed or timed out https://accounts.google.com/o/oauth2/auth?state=leak",
            "quota_exhausted": False,
            "log_tail": ["err"],
        }
        with mock.patch("matrix_swarmd.DirectCliWorkerDriver.run_turn", return_value=fake_res):
            daemon.execute_task({
                "task_id": "t_1",
                "action": "spawn_worker",
                "swarm_id": "swm_t",
                "member_name": "g1",
                "params": {
                    "driver": "cli",
                    "repo_root": self.tmp.name,
                    "role": "researcher",
                    "workspace_mode": "inherit",
                    "owned_paths": [],
                    "provider_model": "antigravity/gemini-4-neon-xhigh",
                },
            })
        daemon.client.push_artifact.assert_not_called()
        daemon._report_result.assert_called_once()
        kw = daemon._report_result.call_args.kwargs
        self.assertEqual(kw["status"], "failed")
        self.assertEqual(kw["block_reason"], "error")
        self.assertNotIn("state=leak", kw["message"])

    def test_paseo_failed_terminal_status_reports_error_not_success(self) -> None:
        daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        daemon.client = mock.MagicMock()
        daemon.client.node_id = "gpu-box-01"
        daemon.client.read_board.return_value = {"head": 1}
        daemon.client.get_swarm.return_value = {"members": [{"name": "p1", "state": "working", "active_task_id": "t_2"}]}
        daemon.paseo_driver = mock.MagicMock()
        daemon.paseo_driver.spawn.return_value = {"driver_session_id": "sess_1", "worktree_path": self.tmp.name}
        daemon.paseo_driver.wait_until_idle.return_value = "failed"
        daemon.paseo_driver.fetch_log_tail.return_value = ["Error: Authentication required | code=-32000"]
        daemon._lock = mock.MagicMock()
        daemon._active_workers = {}
        daemon._report_result = mock.MagicMock()
        daemon.execute_task({
            "task_id": "t_2",
            "action": "spawn_worker",
            "swarm_id": "swm_t",
            "member_name": "p1",
            "params": {
                "driver": "paseo",
                "repo_root": self.tmp.name,
                "role": "researcher",
                "workspace_mode": "inherit",
                "owned_paths": [],
                "model_family": "gemini",
                "provider_model": "antigravity/gemini-4-neon-xhigh",
            },
        })
        daemon.client.push_artifact.assert_not_called()
        kw = daemon._report_result.call_args.kwargs
        self.assertEqual(kw["status"], "failed")
        self.assertIn("authentication required", kw["message"])

    def test_cross_os_resolve_worker_cwd_and_scratch_isolation(self) -> None:
        # 彻底隔离测试 scratch 根，绝不触碰全局 /tmp/matrix-swarm-scratch
        isolated_scratch_root = Path(self.tmp.name) / "isolated-scratch"
        with mock.patch("matrix_swarmd.get_scratch_root", return_value=isolated_scratch_root):
            # 1. 缺 role 阻断，禁默认 author
            with self.assertRaises(matrix_swarmd.SafeWorkerError) as ctx:
                matrix_swarmd.resolve_worker_cwd("", role="", swarm_id="swm_c1", member_name="m1")
            self.assertIn("CROSS_NODE_REPO_NOT_FOUND", ctx.exception.safe_message)

            # 2. 显式非空缺失或异机路径均拒绝降级且不回传原路径
            secret_win_path = r"C:\Users\Alice\secret-ide"
            with self.assertRaises(matrix_swarmd.SafeWorkerError) as ctx2:
                matrix_swarmd.resolve_worker_cwd(secret_win_path, role="researcher", swarm_id="swm_c1", member_name="m1")
            self.assertIn("CROSS_NODE_REPO_NOT_FOUND", ctx2.exception.safe_message)
            self.assertNotIn("Alice", ctx2.exception.safe_message)

            # 3. 空根 write/verifier 一律拒绝进 scratch
            with self.assertRaises(matrix_swarmd.SafeWorkerError):
                matrix_swarmd.resolve_worker_cwd("", role="author", swarm_id="swm_c1", member_name="m1")
            with self.assertRaises(matrix_swarmd.SafeWorkerError):
                matrix_swarmd.resolve_worker_cwd("", role="verifier", swarm_id="swm_c1", member_name="m1")
            with self.assertRaises(matrix_swarmd.SafeWorkerError):
                matrix_swarmd.resolve_worker_cwd("", role="researcher", owned_paths=["a.py"], swarm_id="swm_c1", member_name="m1")

            # 4. agy CLI 与无 CLI 级工具白名单的 paseo 均禁进 scratch
            with self.assertRaises(matrix_swarmd.SafeWorkerError):
                matrix_swarmd.resolve_worker_cwd(
                    "",
                    role="researcher",
                    driver="cli",
                    provider_model="antigravity/gemini-4-neon-xhigh",
                    swarm_id="swm_c1",
                    member_name="g1",
                )
            with self.assertRaises(matrix_swarmd.SafeWorkerError):
                matrix_swarmd.resolve_worker_cwd(
                    "",
                    role="researcher",
                    driver="paseo",
                    provider_model="codex/gpt-6.3-astra@max",
                    swarm_id="swm_c1",
                    member_name="p_deny",
                )

            # 4c. 异机根 + 本机另一 Git 仓作 worktree_path 必须拒绝；verifier 指向非 Git 目录必须拒绝
            with self.assertRaises(matrix_swarmd.SafeWorkerError):
                matrix_swarmd.resolve_worker_cwd(
                    r"C:\Users\Alice\other",
                    worktree_path=str(self.repo),
                    role="author",
                    workspace_mode="worktree",
                    swarm_id="swm_c1",
                    member_name="a1",
                )
            with self.assertRaises(matrix_swarmd.SafeWorkerError):
                matrix_swarmd.resolve_worker_cwd(
                    self.tmp.name,
                    role="verifier",
                    workspace_mode="inherit",
                    swarm_id="swm_c1",
                    member_name="v0",
                )

            # 5. 空根 researcher + cli(codex/claude) 进私有 0o700 scratch；拒显式 scratch 作 repo_root、前缀碰撞与跨群 kill
            sc, is_sc, note = matrix_swarmd.resolve_worker_cwd(
                "",
                role="researcher",
                driver="cli",
                provider_model="codex/gpt-6.3-astra@max",
                swarm_id="swm_c1",
                member_name="r-2",
            )
            try:
                self.assertTrue(is_sc)
                self.assertEqual(note, "scratch_readonly")
                self.assertTrue(matrix_swarmd.is_scratch_path(sc))
                self.assertTrue(Path(sc).is_dir())
                # 显式 scratch 作为 repo_root 一律拒绝（防止 AGY CLI 跳权限放行）
                with self.assertRaises(matrix_swarmd.SafeWorkerError):
                    matrix_swarmd.resolve_worker_cwd(
                        sc,
                        role="researcher",
                        driver="cli",
                        provider_model="antigravity/gemini-4-neon-xhigh",
                        swarm_id="swm_c1",
                        member_name="g_esc",
                    )
                # 不可复用为可写任务，且成员 r 绝不能借前缀碰撞复用 r-2 的目录
                with self.assertRaises(matrix_swarmd.SafeWorkerError):
                    matrix_swarmd.resolve_worker_cwd("", worktree_path=sc, role="author", swarm_id="swm_c1", member_name="r-2")
                with self.assertRaises(matrix_swarmd.SafeWorkerError):
                    matrix_swarmd.resolve_worker_cwd("", worktree_path=sc, role="researcher", driver="cli", provider_model="codex/gpt-6.3-astra@max", swarm_id="swm_c1", member_name="r")
                # 拒绝跨群/跨成员 cleanup_worktree 及删群目录本身
                matrix_swarmd.GitWorktreeManager.cleanup_worktree("", worktree_path=sc, branch_name=None, swarm_id="swm_other", member_name="r-2")
                self.assertTrue(Path(sc).exists())
                matrix_swarmd.GitWorktreeManager.cleanup_worktree("", worktree_path=sc, branch_name=None, swarm_id="swm_c1", member_name="r")
                self.assertTrue(Path(sc).exists())
                matrix_swarmd.cleanup_scratch_dir(str(Path(sc).parent))
                self.assertTrue(Path(sc).exists())
                # 隔离根内：活跃 scratch 不被 TTL 误清
                self.assertEqual(matrix_swarmd.cleanup_expired_scratch(max_age_sec=0, active_paths=[sc]), 0)
                self.assertTrue(Path(sc).exists())
                # collect_artifact 与 merge_slice 均短路拒绝
                self.assertEqual(matrix_swarmd.GitWorktreeManager.collect_artifact(sc)["changed_files"], [])
                with self.assertRaises(matrix_swarmd.SafeWorkerError):
                    matrix_swarmd.GitWorktreeManager.merge_slice("swm_c1", {"repo_root": str(self.repo), "worktree_path": sc})
            finally:
                matrix_swarmd.cleanup_scratch_dir(sc, expected_swarm_id="swm_c1", expected_member="r-2")
            self.assertFalse(Path(sc).exists())

            # 空根两类 verifier 一律阻断
            with self.assertRaises(matrix_swarmd.SafeWorkerError):
                matrix_swarmd.resolve_worker_cwd(
                    "",
                    role="visual-verifier",
                    driver="cli",
                    provider_model="claude/claude-opus-5-5@max",
                    swarm_id="swm_c1",
                    member_name="vv1",
                )

    def test_collect_artifact_guards_empty_and_non_git_and_scratch_permissions(self) -> None:
        with mock.patch("matrix_swarmd.GitWorktreeManager._run_git") as mock_git:
            self.assertEqual(matrix_swarmd.GitWorktreeManager.collect_artifact("")["changed_files"], [])
            self.assertEqual(matrix_swarmd.GitWorktreeManager.collect_artifact(self.tmp.name)["changed_files"], [])
            # 空串绝不调用 git
            self.assertTrue(all(call.args[0] != "" for call in mock_git.call_args_list))

        with mock.patch("matrix_swarmd.find_cli_binary", return_value="/bin/claude"):
            cmd, fam = matrix_swarmd.DirectCliWorkerDriver.build_cli_command(
                "claude/claude-opus-5-5@max", "hi", role="researcher", scratch_readonly=True
            )
            self.assertEqual(fam, "claude")
            allowed = cmd[cmd.index("--allowedTools") + 1]
            self.assertNotIn("mcp__matrix-swarm__*", allowed)
            self.assertNotIn("Bash", allowed)
            self.assertNotIn("mcp__matrix-swarm__swarm", allowed.split(","))
            self.assertIn("mcp__matrix-swarm__read_board", allowed)
            self.assertIn("mcp__matrix-swarm__post_message", allowed)

        with mock.patch("matrix_swarmd.find_cli_binary", return_value="/bin/codex"):
            cmd_new, fam = matrix_swarmd.DirectCliWorkerDriver.build_cli_command(
                "codex/gpt-6.3-astra@max", "hi", role="researcher", scratch_readonly=True
            )
            self.assertEqual(fam, "codex")
            self.assertIn("--skip-git-repo-check", cmd_new)
            self.assertIn("read-only", cmd_new)
            self.assertNotIn("--approve-for-me", cmd_new)
            cmd, _fam = matrix_swarmd.DirectCliWorkerDriver.build_cli_command(
                "codex/gpt-6.3-astra@max", "hi", session_id="s1", role="researcher", scratch_readonly=True
            )
            self.assertIn("--skip-git-repo-check", cmd)
            self.assertIn('sandbox_mode="read-only"', cmd)

        with self.assertRaises(matrix_swarmd.SafeWorkerError):
            matrix_swarmd.DirectCliWorkerDriver.build_cli_command(
                "antigravity/gemini-4-neon-xhigh", "hi", role="researcher", scratch_readonly=True
            )

        drv = matrix_swarmd.PaseoWorkerDriver("/bin/paseo", {})
        with mock.patch("matrix_swarmd.subprocess.run") as mock_run:
            drv.allow_pending_permissions(
                "sess_1",
                perms=[
                    {"id": "p1", "tool": "mcp__matrix-swarm__post_message"},
                    {"id": "p2", "tool": "Shell"},
                    {"id": "p3", "tool": "mcp__matrix-swarm__swarm"},
                    {"tool": "mcp__matrix-swarm__read_board"},
                ],
                scratch_readonly=True,
            )
            cmds = [c.args[0] for c in mock_run.call_args_list]
            self.assertIn(["/bin/paseo", "permit", "allow", "sess_1", "p1"], cmds)
            self.assertIn(["/bin/paseo", "permit", "deny", "sess_1", "p2"], cmds)
            self.assertIn(["/bin/paseo", "permit", "deny", "sess_1", "p3"], cmds)
            # 缺 req_id 绝不生成无 ID allow
            self.assertNotIn(["/bin/paseo", "permit", "allow", "sess_1"], cmds)

    def test_wake_hydrates_missing_metadata_and_checks_old_session_cwd(self) -> None:
        daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        daemon.client = mock.MagicMock()
        daemon.client.node_id = "dev-laptop"
        daemon.client.read_board.return_value = {"head": 2, "messages": [{"seq": 2, "author": "c", "body": "ping"}]}
        daemon.client.get_swarm.return_value = {
            "swarm": {"swarm_id": "swm_w", "repo_root": str(self.repo), "home_node": "dev-laptop"},
            "members": [
                {
                    "name": "r1",
                    "role": "researcher",
                    "workspace_mode": "inherit",
                    "owned_paths": [],
                    "driver": "paseo",
                    "provider_model": "codex/gpt-6.3-astra@max",
                    "driver_session_id": "sess_old",
                }
            ],
        }
        daemon.paseo_driver = mock.MagicMock()
        daemon.paseo_driver.inspect.return_value = {"cwd": "/some/other/dir"}
        daemon._lock = mock.MagicMock()
        daemon._active_workers = {}
        daemon._report_result = mock.MagicMock()
        daemon.execute_task({
            "task_id": "t_w1",
            "action": "wake_worker",
            "swarm_id": "swm_w",
            "member_name": "r1",
            "params": {"since_seq": 1},
        })
        daemon.paseo_driver.wake.assert_not_called()
        kw = daemon._report_result.call_args.kwargs
        self.assertEqual(kw["status"], "failed")
        self.assertIn("CROSS_NODE_REPO_NOT_FOUND", kw["message"])

        # get_swarm 失败时阻断，禁默认 author
        daemon.client.get_swarm.side_effect = RuntimeError("hub down")
        daemon.execute_task({
            "task_id": "t_w2",
            "action": "wake_worker",
            "swarm_id": "swm_w",
            "member_name": "r1",
            "params": {"since_seq": 1},
        })
        kw2 = daemon._report_result.call_args.kwargs
        self.assertEqual(kw2["status"], "failed")
        self.assertIn("CROSS_NODE_REPO_NOT_FOUND", kw2["message"])

        # inspect={} 空对象也必须阻断 wake
        daemon.client.get_swarm.side_effect = None
        daemon.paseo_driver.inspect.return_value = {}
        daemon.execute_task({
            "task_id": "t_w3",
            "action": "wake_worker",
            "swarm_id": "swm_w",
            "member_name": "r1",
            "params": {"since_seq": 1},
        })
        kw3 = daemon._report_result.call_args.kwargs
        self.assertEqual(kw3["status"], "failed")
        self.assertIn("CROSS_NODE_REPO_NOT_FOUND", kw3["message"])

        # 仅取到 researcher 但缺 workspace_mode/owned_paths/repo_root 时必须阻断
        daemon.client.get_swarm.return_value = {
            "swarm": {"swarm_id": "swm_w"},
            "members": [{"name": "r1", "role": "researcher"}],
        }
        daemon.execute_task({
            "task_id": "t_w4",
            "action": "wake_worker",
            "swarm_id": "swm_w",
            "member_name": "r1",
            "params": {"since_seq": 1},
        })
        kw4 = daemon._report_result.call_args.kwargs
        self.assertEqual(kw4["status"], "failed")
        self.assertIn("CROSS_NODE_REPO_NOT_FOUND", kw4["message"])

        # 首次 read_board 抛错时仍须清理 active 与新建未建会话 scratch（隔离测试根）
        isolated_scratch_root = Path(self.tmp.name) / "wake-scratch"
        with mock.patch("matrix_swarmd.get_scratch_root", return_value=isolated_scratch_root):
            daemon.client.read_board.side_effect = RuntimeError("board down")
            daemon._active_workers = {}
            daemon._lock = __import__("threading").Lock()
            daemon.paseo_driver = None
            daemon.execute_task({
                "task_id": "t_w5",
                "action": "spawn_worker",
                "swarm_id": "swm_leak",
                "member_name": "r_leak",
                "params": {
                    "role": "researcher",
                    "workspace_mode": "inherit",
                    "owned_paths": [],
                    "repo_root": "",
                    "driver": "cli",
                    "provider_model": "codex/gpt-6.3-astra@max",
                },
            })
            self.assertEqual(daemon._active_workers, {})
            self.assertFalse((isolated_scratch_root / "swm_leak").exists())
            daemon.client.read_board.side_effect = None

        # Paseo 首启缺 session_id 或返回错分支主仓均须阻断并清理错误会话
        daemon.paseo_driver = mock.MagicMock()
        daemon.client.read_board.return_value = {"head": 2, "messages": []}
        daemon.paseo_driver.spawn.return_value = {"driver_session_id": "", "worktree_path": str(self.repo)}
        daemon.execute_task({
            "task_id": "t_w6",
            "action": "spawn_worker",
            "swarm_id": "swm_w",
            "member_name": "a_noid",
            "params": {
                "role": "author",
                "workspace_mode": "worktree",
                "owned_paths": ["src/app.py"],
                "repo_root": str(self.repo),
                "branch_name": "swarm/swm_w/a_noid",
                "driver": "paseo",
                "provider_model": "codex/gpt-6.3-astra@max",
            },
        })
        kw6 = daemon._report_result.call_args.kwargs
        self.assertEqual(kw6["status"], "failed")
        self.assertIn("missing id", kw6["message"])

        daemon.paseo_driver.spawn.return_value = {"driver_session_id": "sess_bad_wt", "worktree_path": str(self.repo)}
        daemon.execute_task({
            "task_id": "t_w7",
            "action": "spawn_worker",
            "swarm_id": "swm_w",
            "member_name": "a_badwt",
            "params": {
                "role": "author",
                "workspace_mode": "worktree",
                "owned_paths": ["src/app.py"],
                "repo_root": str(self.repo),
                "branch_name": "swarm/swm_w/a_badwt",
                "driver": "paseo",
                "provider_model": "codex/gpt-6.3-astra@max",
            },
        })
        daemon.paseo_driver.delete.assert_called_with("sess_bad_wt")
        kw7 = daemon._report_result.call_args.kwargs
        self.assertEqual(kw7["status"], "failed")
        self.assertIn("branch mismatch", kw7["message"])

        # refresh_diff 缺 role/mode 时须先补查并跳过共享只读仓库采集
        daemon.client.get_swarm.return_value = {
            "swarm": {"swarm_id": "swm_w", "repo_root": str(self.repo), "home_node": "dev-laptop"},
            "members": [
                {
                    "name": "ro_mem",
                    "role": "verifier",
                    "workspace_mode": "inherit",
                    "owned_paths": [],
                    "driver": "paseo",
                }
            ],
        }
        with mock.patch("matrix_swarmd.GitWorktreeManager.collect_artifact") as mock_collect:
            daemon.execute_task({
                "task_id": "t_rd1",
                "action": "refresh_diff",
                "swarm_id": "swm_w",
                "member_name": "ro_mem",
                "params": {"repo_root": str(self.repo)},
            })
            mock_collect.assert_not_called()


    def test_r4_scratch_owner_root_and_main_repo_guards(self) -> None:
        # 1) r 与 r- 零碰撞：目录标签与 .matrix-owner.json 双向隔离，防复用与误删
        isolated_scratch_root = Path(self.tmp.name) / "r4-scratch-root"
        with mock.patch("matrix_swarmd.get_scratch_root", return_value=isolated_scratch_root):
            sc_r = matrix_swarmd.ensure_scratch_dir("swm_r4", "r")
            sc_r_str = str(sc_r)
            try:
                owner_file = sc_r / matrix_swarmd.SCRATCH_OWNER_FILE
                self.assertTrue(owner_file.is_file())
                owner_data = json.loads(owner_file.read_text(encoding="utf-8"))
                self.assertEqual(owner_data, {"swarm_id": "swm_r4", "member_name": "r"})
                if os.name != "nt":
                    self.assertEqual(owner_file.stat().st_mode & 0o777, 0o600)

                # r- 不可复用 r 的目录，也不可跨成员/跨群误删
                with self.assertRaises(matrix_swarmd.SafeWorkerError):
                    matrix_swarmd.resolve_worker_cwd(
                        "",
                        worktree_path=sc_r_str,
                        role="researcher",
                        driver="cli",
                        provider_model="codex/gpt-6.3-astra@max",
                        swarm_id="swm_r4",
                        member_name="r-",
                    )
                matrix_swarmd.cleanup_scratch_dir(sc_r_str, expected_swarm_id="swm_r4", expected_member="r-")
                self.assertTrue(sc_r.exists())
                matrix_swarmd.cleanup_scratch_dir(sc_r_str, expected_swarm_id="swm_r4-", expected_member="r")
                self.assertTrue(sc_r.exists())

                # 属主文件被篡改或仿造时同样拒绝复用
                fake_dir = sc_r.parent / f"{matrix_swarmd._member_scratch_tag('r-', 'member')}-abcdef123456"
                fake_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                (fake_dir / matrix_swarmd.SCRATCH_OWNER_FILE).write_text(
                    json.dumps({"swarm_id": "swm_r4", "member_name": "r"}),
                    encoding="utf-8",
                )
                with self.assertRaises(matrix_swarmd.SafeWorkerError):
                    matrix_swarmd.resolve_worker_cwd(
                        "",
                        worktree_path=str(fake_dir),
                        role="researcher",
                        driver="cli",
                        provider_model="codex/gpt-6.3-astra@max",
                        swarm_id="swm_r4",
                        member_name="r-",
                    )
                shutil.rmtree(str(fake_dir), ignore_errors=True)

                # 原始属主 r 正常复用并清理
                reused_cwd, is_sc, note = matrix_swarmd.resolve_worker_cwd(
                    "",
                    worktree_path=sc_r_str,
                    role="researcher",
                    driver="cli",
                    provider_model="codex/gpt-6.3-astra@max",
                    swarm_id="swm_r4",
                    member_name="r",
                )
                self.assertEqual(reused_cwd, sc_r_str)
                self.assertTrue(is_sc)
                self.assertEqual(note, "scratch_readonly")
            finally:
                matrix_swarmd.cleanup_scratch_dir(sc_r_str, expected_swarm_id="swm_r4", expected_member="r")
            self.assertFalse(sc_r.exists())

            # 2) 显式将 isolated_scratch_root 本身传给 AGY researcher / collect_artifact / merge_slice 均阻断
            isolated_scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with self.assertRaises(matrix_swarmd.SafeWorkerError):
                matrix_swarmd.resolve_worker_cwd(
                    str(isolated_scratch_root),
                    role="researcher",
                    driver="cli",
                    provider_model="antigravity/gemini-4-neon-xhigh",
                    swarm_id="swm_r4",
                    member_name="agy_r",
                )
            self.assertEqual(
                matrix_swarmd.GitWorktreeManager.collect_artifact(str(isolated_scratch_root))["changed_files"],
                [],
            )
            with self.assertRaises(matrix_swarmd.SafeWorkerError):
                matrix_swarmd.GitWorktreeManager.merge_slice(
                    "swm_r4",
                    {"repo_root": str(isolated_scratch_root)},
                )

        # 3) worktree/branch 模式预填主仓路径本身必须拒绝
        for bad_mode in ("worktree", "branch"):
            with self.assertRaises(matrix_swarmd.SafeWorkerError) as ctx:
                matrix_swarmd.resolve_worker_cwd(
                    str(self.repo),
                    worktree_path=str(self.repo),
                    workspace_mode=bad_mode,
                    role="author",
                    owned_paths=["src/app.py"],
                    branch_name="main",
                    swarm_id="swm_r4",
                    member_name="a_main",
                )
            self.assertIn("main repository", str(ctx.exception))

        # 4) _hydrate_member_params 补查到新会话时覆盖旧 worktree_path/driver_session_id，保留新模型/驱动
        daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        daemon.client = mock.MagicMock()
        daemon.client.get_swarm.return_value = {
            "swarm": {"swarm_id": "swm_r4", "repo_root": str(self.repo), "home_node": "dev-laptop"},
            "members": [
                {
                    "name": "a1",
                    "role": "author",
                    "workspace_mode": "worktree",
                    "owned_paths": ["src/app.py"],
                    "branch_name": "swarm/swm_r4/a1",
                    "worktree_path": "/new/auth/wt",
                    "driver_session_id": "sess_new",
                    "driver": "paseo",
                    "provider_model": "codex/gpt-6.3-astra@max",
                }
            ],
        }
        hydrated = daemon._hydrate_member_params(
            "swm_r4",
            "a1",
            {
                "worktree_path": "/stale/old/wt",
                "driver_session_id": "sess_stale",
                "driver": "cli",
                "provider_model": "claude/claude-opus-5-5@high",
            },
        )
        self.assertEqual(hydrated["worktree_path"], "/new/auth/wt")
        self.assertEqual(hydrated["driver_session_id"], "sess_new")
        self.assertEqual(hydrated["driver"], "cli")
        self.assertEqual(hydrated["provider_model"], "claude/claude-opus-5-5@high")

    def test_p0_async_paseo_wake_queue_and_zero_ritual_inline_prompts(self) -> None:
        drv = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", dict(os.environ))
        with mock.patch("matrix_swarmd.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["paseo"],
                returncode=0,
                stdout='{"agentId":"sess_abc-full-uuid","status":"sent"}',
                stderr="",
            )
            w_ok = drv.wake("sess_abc", "Review #12")
            self.assertEqual(w_ok["status"], "sent")
            called_cmd = mock_run.call_args.args[0]
            self.assertEqual(
                called_cmd,
                ["/usr/local/bin/paseo", "send", "--no-wait", "--behavior", "queue", "--json", "sess_abc", "Review #12"],
            )

            # #79-5: 退出码 0 但空输出、坏 JSON、空对象、错会话 ID 或非法投递状态（failed/rejected）一律抛错阻断，禁默认 sent
            for bad_stdout in (
                "",
                "not-json",
                "{}",
                '{"ok":true}',
                '{"agentId":"other_session","status":"sent"}',
                '{"agentId":"sess_abc","status":"failed"}',
                '{"agentId":"sess_abc","status":"rejected"}',
            ):
                mock_run.return_value = subprocess.CompletedProcess(
                    args=["paseo"], returncode=0, stdout=bad_stdout, stderr=""
                )
                with self.assertRaises(RuntimeError):
                    drv.wake("sess_abc", "Review #12")

        with mock.patch("matrix_swarmd._is_valid_git_repo_dir", return_value=True):
            spawn_cmd = drv.build_spawn_cmd(
                "swm_tok1",
                {
                    "member_name": "arch-astra",
                    "role": "verifier",
                    "provider_model": "codex/gpt-6.3-astra@max",
                    "repo_root": str(self.repo),
                    "workspace_mode": "inherit",
                },
                "Audit changes",
            )
            self.assertIn("MATRIX_SWARM_ROLE=verifier", spawn_cmd)

        boot_prompt = matrix_swarmd.build_worker_bootstrap_prompt(
            {"member_name": "arch-astra", "role": "verifier", "brief": "Check P0 diff"},
            "swm_tok1",
            board_messages=[{"seq": 1, "channel": "main", "author": "coordinator", "body": "[epoch] Baseline summary"}],
            head_seq=5,
        )
        self.assertIn("Board baseline (complete up to #5):", boot_prompt)
        self.assertIn("Do NOT read `matrix-swarm/SKILL.md`", boot_prompt)
        self.assertIn("do NOT call `read_board` on Turn 1", boot_prompt)

        wake_prompt = matrix_swarmd.build_worker_wakeup_prompt(
            "swm_tok1",
            "arch-astra",
            [{"seq": 6, "channel": "main", "author": "coordinator", "body": "@arch-astra recheck #5"}],
            since_seq=5,
            head_seq=6,
        )
        self.assertIn("#6..#6, complete delta", wake_prompt)
        self.assertIn("do NOT read `matrix-swarm/SKILL.md`", wake_prompt)
        self.assertIn("do NOT re-call `read_board`", wake_prompt)

        # >12 条消息时仍保住首条 trigger_seq 指令帖，并诚实标注 partial/folded delta
        many_msgs = [{"seq": 10, "channel": "main", "author": "coordinator", "mentions": ["arch-astra"], "body": "@arch-astra critical task #10"}]
        many_msgs.extend({"seq": 11 + i, "channel": "main", "author": "peer", "mentions": [], "body": f"chat {i}"} for i in range(15))
        partial_wake = matrix_swarmd.build_worker_wakeup_prompt(
            "swm_tok1",
            "arch-astra",
            many_msgs,
            since_seq=9,
            head_seq=25,
            trigger_seq=10,
        )
        self.assertIn("#10 [main] coordinator: @arch-astra critical task #10", partial_wake)
        self.assertIn("partial/folded delta", partial_wake)
        self.assertNotIn("complete delta", partial_wake)

        # Paseo 0.22.3 PascalCase `Cwd` / `Id` 解析 + 900s 到期返回 timeout 阻断 + queued 后 archived 阻断
        self.assertEqual(matrix_swarmd._extract_paseo_cwd({"Id": "s1", "Cwd": str(self.repo)}), str(self.repo))
        daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        daemon.client = mock.MagicMock()
        daemon.client.node_id = "dev-laptop"
        daemon.client.read_board.return_value = {"head": 5, "messages": [{"seq": 5, "author": "c", "body": "@r1 go"}]}
        daemon._lock = __import__("threading").Lock()
        daemon._active_workers = {}
        daemon._report_result = mock.MagicMock()
        daemon.paseo_driver = mock.MagicMock()
        daemon.paseo_driver.inspect.return_value = {"Id": "p_0223", "Cwd": str(self.repo), "Status": "idle"}
        daemon.paseo_driver.wake.return_value = {"status": "queued"}
        daemon.paseo_driver.wait_until_idle.return_value = "archived"
        daemon.paseo_driver.fetch_log_tail.return_value = []

        daemon.execute_task({
            "task_id": "t_paseo_0223",
            "action": "wake_worker",
            "swarm_id": "swm_p",
            "member_name": "r1",
            "params": {
                "role": "verifier",
                "workspace_mode": "inherit",
                "owned_paths": [],
                "repo_root": str(self.repo),
                "driver": "paseo",
                "driver_session_id": "p_0223",
                "since_seq": 4,
                "trigger_seq": 5,
            },
        })
        daemon.paseo_driver.wake.assert_called_once()
        rep_kw = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_kw["status"], "failed")
        self.assertNotIn("last_seen_seq", rep_kw)

        # #79-5: queued 后直接返回 idle（无发帖、无工作树变更、无 UpdatedAt/LastUsage 推进证据）同样阻断并不推进游标
        daemon._report_result.reset_mock()
        daemon.paseo_driver.wait_until_idle.return_value = "idle"
        daemon.execute_task({
            "task_id": "t_paseo_queued_idle_no_proof",
            "action": "wake_worker",
            "swarm_id": "swm_p",
            "member_name": "r1",
            "params": {
                "role": "verifier",
                "workspace_mode": "inherit",
                "owned_paths": [],
                "repo_root": str(self.repo),
                "driver": "paseo",
                "driver_session_id": "p_0223",
                "since_seq": 4,
                "trigger_seq": 5,
            },
        })
        rep_no_proof = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_no_proof["status"], "failed")
        self.assertNotIn("last_seen_seq", rep_no_proof)

        # 当 queued 回合实际执行并推进了 Paseo UpdatedAt/LastUsage（或产出了黑板发帖）时，正常报 succeeded 并确认游标
        daemon._report_result.reset_mock()
        daemon.paseo_driver.inspect.side_effect = [
            {"Id": "p_0223", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T07:00:00Z"},
            {"Id": "p_0223", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T07:01:15Z"},
        ]
        daemon.execute_task({
            "task_id": "t_paseo_queued_with_proof",
            "action": "wake_worker",
            "swarm_id": "swm_p",
            "member_name": "r1",
            "params": {
                "role": "verifier",
                "workspace_mode": "inherit",
                "owned_paths": [],
                "repo_root": str(self.repo),
                "driver": "paseo",
                "driver_session_id": "p_0223",
                "since_seq": 4,
                "trigger_seq": 5,
            },
        })
        rep_ok = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_ok["status"], "succeeded")
        self.assertEqual(rep_ok["last_seen_seq"], 5)
        daemon.paseo_driver.inspect.side_effect = None

        # #79-4: 若增量尾窗未包含 trigger_seq，Daemon 必须先按 seq 补读并注入 prompt，补读不到时阻断且不确认游标
        daemon._report_result.reset_mock()
        daemon.paseo_driver.inspect.return_value = {"Id": "p_0223", "Cwd": str(self.repo), "Status": "idle"}
        daemon.paseo_driver.wake.reset_mock()
        daemon.paseo_driver.wake.return_value = {"status": "sent", "agent_id": "p_0223"}

        def _fake_read_board(sid, **kw):
            if kw.get("seq") == 2:
                return {"head": 85, "messages": [{"seq": 2, "channel": "main", "author": "coordinator", "mentions": ["r1"], "body": "@r1 trigger #2"}]}
            return {"head": 85, "omitted_count": 4, "messages": [{"seq": 6 + i, "channel": "main", "author": "peer", "body": f"chat {i}"} for i in range(80)]}

        daemon.client.read_board.side_effect = _fake_read_board
        daemon.execute_task({
            "task_id": "t_fetch_missing_trigger",
            "action": "wake_worker",
            "swarm_id": "swm_p",
            "member_name": "r1",
            "params": {
                "role": "verifier",
                "workspace_mode": "inherit",
                "owned_paths": [],
                "repo_root": str(self.repo),
                "driver": "paseo",
                "driver_session_id": "p_0223",
                "since_seq": 1,
                "trigger_seq": 2,
            },
        })
        sent_prompt = daemon.paseo_driver.wake.call_args.args[1]
        self.assertIn("#2 [main] coordinator: @r1 trigger #2", sent_prompt)
        self.assertEqual(daemon._report_result.call_args.kwargs["status"], "succeeded")
        self.assertEqual(daemon._report_result.call_args.kwargs["last_seen_seq"], 85)

    def test_review_v4_queued_real_wait_until_idle_running_failed_and_rollback_ts(self) -> None:
        """回归 #83-4：仅模拟 Paseo CLI subprocess.run，走真实 PaseoWorkerDriver.wait_until_idle：
        1) 旧轮 running(T1) -> queued -> 旧轮进度 running(T2) -> 短暂 idle(T2) -> 新轮 running(T3) 持续至超时：绝不能误判 succeeded 或推进游标；
        2) 最终 inspect 为 failed：必须报 failed 且不推进游标；
        3) 时间戳倒退 (T0 < T1)：必须报 failed 且不推进游标；
        4) 旧轮 running(T1) -> idle(T2) -> 新轮 running(T3) -> 新轮真实终态 idle(T4)：正常报 succeeded 并推进游标。
        """
        real_driver = matrix_swarmd.PaseoWorkerDriver("/usr/bin/paseo", {})
        daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        daemon.client = mock.MagicMock()
        daemon.client.node_id = "dev-laptop"
        daemon.client.read_board.return_value = {"head": 9, "messages": [{"seq": 9, "author": "coordinator", "mentions": ["r1"], "body": "@r1 check"}]}
        daemon._lock = __import__("threading").Lock()
        daemon._active_workers = {}
        daemon._report_result = mock.MagicMock()
        daemon.paseo_driver = real_driver

        task_payload = {
            "task_id": "t_v4_q",
            "action": "wake_worker",
            "swarm_id": "swm_v4",
            "member_name": "r1",
            "params": {
                "role": "verifier",
                "workspace_mode": "inherit",
                "owned_paths": [],
                "repo_root": str(self.repo),
                "driver": "paseo",
                "driver_session_id": "p_real_wait",
                "since_seq": 8,
                "trigger_seq": 9,
            },
        }

        def _make_cli_runner(inspect_seq):
            it = iter(inspect_seq)
            last_item = inspect_seq[-1]

            def _fake_run(cmd, **kw):
                subcmd = cmd[1] if len(cmd) > 1 else ""
                if subcmd == "inspect":
                    cur = next(it, last_item)
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(cur), stderr="")
                if subcmd == "send":
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"status": "queued", "agentId": "p_real_wait"}), stderr="")
                if subcmd == "wait":
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if subcmd == "logs":
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

            return _fake_run

        # 1) 旧轮 running(T1) -> running(T2) -> 短暂 idle(T2) -> 进入新轮 running(T3) 未完成即超时
        clock = {"t": 100.0}

        def _fast_mono():
            clock["t"] += 6.0
            return clock["t"]

        seq_still_running = [
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:01Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:03Z"},
        ]
        with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
             mock.patch.object(matrix_swarmd.time, "monotonic", side_effect=_fast_mono), \
             mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_make_cli_runner(seq_still_running)):
            daemon._report_result.reset_mock()
            daemon.execute_task(task_payload)
            rep1 = daemon._report_result.call_args.kwargs
            self.assertEqual(rep1["status"], "failed")
            self.assertNotIn("last_seen_seq", rep1)

        # 2) 最终 inspect 为 failed -> 报 failed 且不推进游标
        seq_final_failed = [
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:01Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "failed", "UpdatedAt": "2026-12-23T08:00:03Z"},
        ]
        with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
             mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_make_cli_runner(seq_final_failed)):
            daemon._report_result.reset_mock()
            daemon.execute_task(task_payload)
            rep2 = daemon._report_result.call_args.kwargs
            self.assertEqual(rep2["status"], "failed")
            self.assertNotIn("last_seen_seq", rep2)

        # 3) 时间戳倒退 (07:59:50Z < 08:00:10Z) -> 拒绝误判为新回合完成
        seq_ts_rollback = [
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:10Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T07:59:50Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T07:59:50Z"},
        ]
        with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
             mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_make_cli_runner(seq_ts_rollback)):
            daemon._report_result.reset_mock()
            daemon.execute_task(task_payload)
            rep3 = daemon._report_result.call_args.kwargs
            self.assertEqual(rep3["status"], "failed")
            self.assertNotIn("last_seen_seq", rep3)

        # 4) 旧轮 running(T1) -> 旧轮收尾 idle(T2) -> 新轮 running(T3) -> 新轮完成 idle(T4) -> 正常报 succeeded 并推进游标
        seq_two_turns_done = [
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:01Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:03Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:03Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:05Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:05Z"},
        ]
        with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
             mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_make_cli_runner(seq_two_turns_done)):
            daemon._report_result.reset_mock()
            daemon.execute_task(task_payload)
            rep4 = daemon._report_result.call_args.kwargs
            self.assertEqual(rep4["status"], "succeeded")
            self.assertEqual(rep4["last_seen_seq"], 9)

        # 5) #87-3a: running(1) -> queued -> idle(2) -> running(3) -> idle(2) -> idle(2)（复用旧轮完成点且从 3 倒退回 2）-> 必须报 failed 且不推进游标
        seq_reuse_old_marker = [
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:01Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:03Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
        ]
        with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
             mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_make_cli_runner(seq_reuse_old_marker)):
            daemon._report_result.reset_mock()
            daemon.execute_task(task_payload)
            rep5 = daemon._report_result.call_args.kwargs
            self.assertEqual(rep5["status"], "failed")
            self.assertNotIn("last_seen_seq", rep5)

        # 6) #87-3b: running(1) -> idle(2) -> idle(4) -> idle(3)（中途从 4 倒退回 3）-> 必须报 failed 且不推进游标
        seq_mid_regression = [
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:01Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:04Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:03Z"},
        ]
        with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
             mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_make_cli_runner(seq_mid_regression)):
            daemon._report_result.reset_mock()
            daemon.execute_task(task_payload)
            rep6 = daemon._report_result.call_args.kwargs
            self.assertEqual(rep6["status"], "failed")
            self.assertNotIn("last_seen_seq", rep6)

        # 7) #87-3c: idle(1) -> failed(2) -> idle(3)（中途失败绝不能被后续无关 idle 抹掉）-> 必须报 failed 且不推进游标
        seq_failed_then_idle = [
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:01Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "failed", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:03Z"},
        ]
        with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
             mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_make_cli_runner(seq_failed_then_idle)):
            daemon._report_result.reset_mock()
            daemon.execute_task(task_payload)
            rep7 = daemon._report_result.call_args.kwargs
            self.assertEqual(rep7["status"], "failed")
            self.assertNotIn("last_seen_seq", rep7)

        # 8) #91-4: 旧轮 running(1) 在 send 入队期间发了一条收尾帖 #10，随后仅落入旧轮终点 idle(2), idle(2), idle(2)（无新轮证据）-> 必须报 failed！
        board_state = {"head": 9, "msgs": [{"seq": 9, "author": "coordinator", "mentions": ["r1"], "body": "@r1 check"}]}

        def _dynamic_read_board(sid, **kw):
            s_floor = int(kw.get("since") or 0)
            return {
                "head": board_state["head"],
                "messages": [m for m in board_state["msgs"] if int(m["seq"]) > s_floor],
            }

        daemon.client.read_board.side_effect = _dynamic_read_board

        def _cli_old_turn_posts_before_idle(inspect_seq):
            it = iter(inspect_seq)
            last_item = inspect_seq[-1]

            def _fake_run(cmd, **kw):
                subcmd = cmd[1] if len(cmd) > 1 else ""
                if subcmd == "send":
                    # 模拟旧轮在 send 入队期间发出了收尾帖 #10
                    board_state["head"] = 10
                    board_state["msgs"].append({"seq": 10, "author": "r1", "mentions": ["coordinator"], "body": "[done] old turn closing post"})
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"status": "queued", "agentId": "p_real_wait"}), stderr="")
                if subcmd == "inspect":
                    cur = next(it, last_item)
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(cur), stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            return _fake_run

        seq_only_old_idle = [
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:01Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
        ]
        with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
             mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_cli_old_turn_posts_before_idle(seq_only_old_idle)):
            daemon._report_result.reset_mock()
            daemon.execute_task(task_payload)
            rep8 = daemon._report_result.call_args.kwargs
            self.assertEqual(rep8["status"], "failed")
            self.assertNotIn("last_seen_seq", rep8)

        # 加上旧帖甚至新帖后若发生 running(3) -> idle(2) 时间倒退，也必须无条件失败！
        board_state = {"head": 9, "msgs": [{"seq": 9, "author": "coordinator", "mentions": ["r1"], "body": "@r1 check"}]}
        seq_post_with_regression = [
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:01Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:03Z"},
            {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
        ]
        with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
             mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_cli_old_turn_posts_before_idle(seq_post_with_regression)):
            daemon._report_result.reset_mock()
            daemon.execute_task(task_payload)
            rep9 = daemon._report_result.call_args.kwargs
            self.assertEqual(rep9["status"], "failed")
            self.assertNotIn("last_seen_seq", rep9)

        # #91-2 & #91-6: 新线程注册后旧线程 unregister 绝不误删新线程心跳，且 60x140 汉字 wakeup prompt <= 24576 B
        daemon._active_tasks_by_id = {}
        daemon._register_active("swm_v4", "r1", {"started_at": 1.0}, task_id="tid_old")
        daemon._register_active("swm_v4", "r1", {"started_at": 2.0}, task_id="tid_new")
        daemon._unregister_active("swm_v4", "r1", task_id="tid_old")
        snap_act = daemon._snapshot_active_members()
        self.assertEqual(snap_act, [{"swarm_id": "swm_v4", "member_name": "r1", "task_id": "tid_new"}])

        sixty_big_msgs = [
            {"seq": i, "channel": "main", "author": "coordinator", "mentions": ["r1"], "body": f"@r1 {'令' * 140} #{i}"}
            for i in range(1, 61)
        ]
        big_wake_prompt = matrix_swarmd.build_worker_wakeup_prompt(
            "swm_60",
            "r1",
            sixty_big_msgs,
            since_seq=0,
            head_seq=60,
            trigger_seq=1,
        )
        self.assertLessEqual(len(big_wake_prompt.encode("utf-8")), 24576)

        # #95-2a: 倒序注册新旧线程再退出旧线程 -> 活跃快照仍为 1 (tid_new)
        daemon._active_workers = {}
        daemon._active_tasks_by_id = {}
        daemon._register_active("swm_v4", "r1", {"started_at": 2.0}, task_id="tid_new_first", task_seq=3)
        daemon._register_active("swm_v4", "r1", {"started_at": 1.0}, task_id="tid_old_late", task_seq=2)
        daemon._unregister_active("swm_v4", "r1", task_id="tid_old_late")
        self.assertEqual(
            daemon._snapshot_active_members(),
            [{"swarm_id": "swm_v4", "member_name": "r1", "task_id": "tid_new_first"}],
        )

        # #95-2b: 迟到旧 stop_worker 在新 wake_worker 处于 working 时到达 -> 驱动绝不收到 stop('session-1')，活跃快照保持 1
        stop_daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        stop_daemon.client = mock.MagicMock()
        stop_daemon.client.node_id = "dev-laptop"
        stop_daemon.client.report_task_progress.side_effect = matrix_swarm.SwarmApiError(409, "TASK_SUPERSEDED")
        stop_daemon._lock = __import__("threading").Lock()
        stop_daemon._active_workers = {}
        stop_daemon._active_tasks_by_id = {}
        stop_daemon._report_result = mock.MagicMock()
        stop_daemon.paseo_driver = mock.MagicMock()
        stop_daemon._note_member_task_seq("swm_v7", "r1", 3)
        stop_daemon._register_active("swm_v7", "r1", {"started_at": 3.0}, task_id="tid_wake_3", task_seq=3)
        stop_daemon.execute_task(
            {
                "task_id": "tid_stop_2",
                "task_seq": 2,
                "action": "stop_worker",
                "swarm_id": "swm_v7",
                "member_name": "r1",
                "params": {"driver": "paseo", "driver_session_id": "session-1"},
            }
        )
        stop_daemon.paseo_driver.stop.assert_not_called()
        self.assertEqual(
            stop_daemon._snapshot_active_members(),
            [{"swarm_id": "swm_v7", "member_name": "r1", "task_id": "tid_wake_3"}],
        )

        # #95-3 & #95-6: 2..45 楼合并 digest + 第 3 楼补读 ~29 KB 全文 + 单条 ~29 KB 合法长帖 -> 绝不抛 IndexError 且 prompt <= 24576 B
        digest_2_45 = {
            "seq": 2,
            "channel": "main",
            "author": "system",
            "kind": "digest",
            "mentions": ["audit"],
            "coalesced_seqs": list(range(2, 46)),
            "coalesced_mention_seqs": [s for s in range(3, 46, 2)],
            "truncated": True,
            "body": "[#2..#45 共 44 条消息已按预算折叠索引: " + ",".join(f"#{s}" for s in range(2, 46)) + "]",
        }
        trig_29kb = {
            "seq": 3,
            "channel": "main",
            "author": "coordinator",
            "mentions": ["audit"],
            "body": "@audit " + ("巨" * 9800),
        }
        tail_46_81 = [
            {
                "seq": s,
                "channel": "main",
                "author": "coordinator",
                "mentions": ["audit"] if s % 2 == 1 else [],
                "body": f"Floor {s} {'文' * 140}" + (" @audit" if s % 2 == 1 else ""),
            }
            for s in range(46, 82)
        ]
        prompt_digest_plus_29kb = matrix_swarmd.build_worker_wakeup_prompt(
            "swm_idx",
            "audit",
            [digest_2_45, trig_29kb, *tail_46_81],
            since_seq=0,
            head_seq=81,
            trigger_seq=3,
        )
        self.assertLessEqual(len(prompt_digest_plus_29kb.encode("utf-8")), 24576)
        self.assertIn("#3", prompt_digest_plus_29kb)

        prompt_single_29kb = matrix_swarmd.build_worker_wakeup_prompt(
            "swm_1big",
            "audit",
            [trig_29kb],
            since_seq=2,
            head_seq=3,
            trigger_seq=3,
        )
        self.assertLessEqual(len(prompt_single_29kb.encode("utf-8")), 24576)
        self.assertIn("read_board(seq=3, full=true)", prompt_single_29kb)

        # #95-4: old_turn_end 时 limit=1 读板超时一次（乃至持续失败）-> 绝不回退沿用发送前旧基线误判成功
        for fail_times in (1, 5):
            board_state_95 = {"head": 1, "msgs": [{"seq": 1, "author": "coordinator", "mentions": ["r1"], "body": "@r1 check"}]}
            lim1_calls = {"n": 0}

            def _flaky_boundary_read_board(sid, **kw):
                if kw.get("limit") == 1:
                    lim1_calls["n"] += 1
                    if lim1_calls["n"] <= fail_times:
                        raise TimeoutError("simulated limit=1 boundary timeout")
                s_floor = int(kw.get("since") or 0)
                return {
                    "head": board_state_95["head"],
                    "messages": [m for m in board_state_95["msgs"] if int(m["seq"]) > s_floor],
                }

            daemon.client.read_board.side_effect = _flaky_boundary_read_board

            def _cli_old_turn_posts_95(inspect_seq):
                it = iter(inspect_seq)
                last_item = inspect_seq[-1]
                orig_run = subprocess.run

                def _fake_run(cmd, **kw):
                    if cmd and cmd[0] == "git":
                        return orig_run(cmd, **kw)
                    subcmd = cmd[1] if len(cmd) > 1 else ""
                    if subcmd == "send":
                        board_state_95["head"] = 3
                        board_state_95["msgs"].append({"seq": 3, "author": "r1", "mentions": ["coordinator"], "body": "[done] old turn tail"})
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"status": "queued", "agentId": "p_real_wait"}), stderr="")
                    if subcmd == "inspect":
                        cur = next(it, last_item)
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(cur), stderr="")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                return _fake_run

            seq_95_4 = [
                {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:01Z"},
                {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
                {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
                {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            ]
            task_95_4 = {
                **task_payload,
                "params": {**task_payload["params"], "since_seq": 0, "trigger_seq": 1},
            }
            with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
                 mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_cli_old_turn_posts_95(seq_95_4)):
                daemon._report_result.reset_mock()
                daemon.execute_task(task_95_4)
                rep_95_4 = daemon._report_result.call_args.kwargs
                self.assertEqual(rep_95_4["status"], "failed")
                self.assertNotIn("last_seen_seq", rep_95_4)

        # #99-1: wake 在 inspect 暂停期间执行新 stop 至成功 -> 恢复旧 wake 线程后绝不调用 wake('session-1')
        race_daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        race_daemon.client = mock.MagicMock()
        race_daemon.client.node_id = "dev-laptop"
        race_daemon.client.read_board.return_value = {
            "head": 2,
            "messages": [{"seq": 2, "author": "coordinator", "mentions": ["r1"], "body": "@r1 wake"}],
        }
        race_daemon._lock = __import__("threading").Lock()
        race_daemon._active_workers = {}
        race_daemon._active_tasks_by_id = {}
        race_daemon._report_result = mock.MagicMock()
        race_daemon.paseo_driver = mock.MagicMock()
        insp_entered = __import__("threading").Event()
        stop_finished = __import__("threading").Event()
        hub_stopped = {"flag": False}

        def _pause_in_inspect(_sid):
            insp_entered.set()
            stop_finished.wait(timeout=5.0)
            return {"Id": "session-1", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T09:00:00Z"}

        def _fake_prog(tid, **kw):
            if tid == "tid_wake_paused" and hub_stopped["flag"]:
                raise matrix_swarm.SwarmApiError(409, "TASK_SUPERSEDED")
            return {"ok": True}

        race_daemon.paseo_driver.inspect.side_effect = _pause_in_inspect
        race_daemon.client.report_task_progress.side_effect = _fake_prog

        t_wake_thread = __import__("threading").Thread(
            target=race_daemon.execute_task,
            args=(
                {
                    "task_id": "tid_wake_paused",
                    "task_seq": 1,
                    "action": "wake_worker",
                    "swarm_id": "swm_99_1",
                    "member_name": "r1",
                    "params": {
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(self.repo),
                        "driver": "paseo",
                        "driver_session_id": "session-1",
                        "since_seq": 1,
                        "trigger_seq": 2,
                    },
                },
            ),
        )
        t_wake_thread.start()
        self.assertTrue(insp_entered.wait(timeout=3.0))
        race_daemon.execute_task(
            {
                "task_id": "tid_stop_newer",
                "task_seq": 2,
                "action": "stop_worker",
                "swarm_id": "swm_99_1",
                "member_name": "r1",
                "params": {"driver": "paseo", "driver_session_id": "session-1"},
            }
        )
        hub_stopped["flag"] = True
        stop_finished.set()
        t_wake_thread.join(timeout=3.0)
        race_daemon.paseo_driver.stop.assert_called_once_with("session-1")
        race_daemon.paseo_driver.wake.assert_not_called()

        # #99-4: 冷启动 spawn 在 66..78 未逐条索引时必须将游标封顶在 65，绝不能直接跳到 100
        cold_digest_1_78 = {
            "seq": 1,
            "channel": "main",
            "author": "system",
            "kind": "digest",
            "mentions": ["audit"],
            "coalesced_seqs": list(range(1, 79)),
            "coalesced_mention_seqs": list(range(1, 79)),
            "meta": {"unindexed_mention_seqs": list(range(66, 79))},
            "truncated": True,
            "body": "[#1..#78 共 78 条消息已按预算折叠索引: " + ",".join(f"#{s}" for s in range(1, 66)) + "..#78(78p)]",
        }
        cold_tail_79_100 = [
            {"seq": s, "channel": "main", "author": "coordinator", "mentions": ["audit"], "body": f"@audit cmd {s}"}
            for s in range(79, 101)
        ]
        cold_msgs = [cold_digest_1_78, *cold_tail_79_100]
        boot_p = matrix_swarmd.build_worker_bootstrap_prompt(
            {"member_name": "audit", "role": "verifier", "brief": ""},
            "swm_99_4",
            board_messages=cold_msgs,
            head_seq=100,
            compact_seq=0,
        )
        adv_cold = matrix_swarmd._compute_delivered_cursor_seq(
            "audit",
            since_seq=0,
            pre_head_seq=100,
            fetched_msgs=cold_msgs,
            rendered_prompt=boot_p,
            inline_brief="",
        )
        self.assertEqual(adv_cold, 65)

        # #99-5a: 旧轮发帖、边界读板两次均超时，最终 inspect 为 stopped 或 archived -> 必须检查 board_baseline_valid 并报 failed
        for term_st in ("stopped", "archived"):
            board_state_99 = {"head": 1, "msgs": [{"seq": 1, "author": "coordinator", "mentions": ["r1"], "body": "@r1 check"}]}

            def _fail_lim1_always(sid, **kw):
                if kw.get("limit") == 1:
                    raise TimeoutError("boundary read_board failed twice")
                s_floor = int(kw.get("since") or 0)
                return {
                    "head": board_state_99["head"],
                    "messages": [m for m in board_state_99["msgs"] if int(m["seq"]) > s_floor],
                }

            daemon.client.read_board.side_effect = _fail_lim1_always
            seq_99_5a = [
                {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "running", "UpdatedAt": "2026-12-23T08:00:01Z"},
                {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
                {"Id": "p_real_wait", "Cwd": str(self.repo), "Status": term_st, "UpdatedAt": "2026-12-23T08:00:02Z"},
            ]

            def _cli_99_5a(inspect_seq):
                it = iter(inspect_seq)
                last_item = inspect_seq[-1]
                orig_run = subprocess.run

                def _fake_run(cmd, **kw):
                    if cmd and cmd[0] == "git":
                        return orig_run(cmd, **kw)
                    subcmd = cmd[1] if len(cmd) > 1 else ""
                    if subcmd == "send":
                        board_state_99["head"] = 3
                        board_state_99["msgs"].append({"seq": 3, "author": "r1", "mentions": ["coordinator"], "body": "[done] old"})
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"status": "queued", "agentId": "p_real_wait"}), stderr="")
                    if subcmd == "inspect":
                        cur = next(it, last_item)
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(cur), stderr="")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                return _fake_run

            with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
                 mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_cli_99_5a(seq_99_5a)):
                daemon._report_result.reset_mock()
                daemon.execute_task({**task_payload, "params": {**task_payload["params"], "since_seq": 0, "trigger_seq": 1}})
                rep_5a = daemon._report_result.call_args.kwargs
                self.assertEqual(rep_5a["status"], "failed")
                self.assertNotIn("last_seen_seq", rep_5a)

        # #99-5b: author 无发帖无改动，running1->idle2 不变，边界或最终 git rev-parse --show-toplevel 超时 -> 绝不能把采集失败当成真实差异报 succeeded
        wt_99, br_99, base_99 = matrix_swarmd.GitWorktreeManager.ensure_worktree(
            str(self.repo),
            swarm_id="swm_99_5b",
            member_name="a1",
            base_ref=self.base_sha,
        )
        author_task_99 = {
            "task_id": "t_99_5b",
            "action": "wake_worker",
            "swarm_id": "swm_99_5b",
            "member_name": "a1",
            "params": {
                "role": "author",
                "workspace_mode": "worktree",
                "owned_paths": ["src/"],
                "repo_root": str(self.repo),
                "worktree_path": wt_99,
                "branch_name": br_99,
                "base_commit": base_99,
                "driver": "paseo",
                "driver_session_id": "p_author_wait",
                "since_seq": 0,
                "trigger_seq": 1,
            },
        }
        daemon.client.read_board.side_effect = None
        daemon.client.read_board.return_value = {"head": 1, "messages": [{"seq": 1, "author": "coordinator", "mentions": ["a1"], "body": "@a1 edit"}]}
        seq_author_idle = [
            {"Id": "p_author_wait", "Cwd": wt_99, "Status": "running", "UpdatedAt": "2026-12-23T08:00:01Z"},
            {"Id": "p_author_wait", "Cwd": wt_99, "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_author_wait", "Cwd": wt_99, "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_author_wait", "Cwd": wt_99, "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
        ]
        real_subproc_run = subprocess.run
        for fail_target_range in ({2, 3}, {4, 5}):
            git_top_calls = {"n": 0}

            def _cli_and_flaky_git(cmd, **kw):
                if cmd and cmd[0] == "git":
                    if len(cmd) >= 3 and cmd[1] == "rev-parse" and cmd[2] == "--show-toplevel":
                        git_top_calls["n"] += 1
                        if git_top_calls["n"] in fail_target_range:
                            raise subprocess.TimeoutExpired(cmd, 5.0)
                    return real_subproc_run(cmd, **kw)
                subcmd = cmd[1] if len(cmd) > 1 else ""
                if subcmd == "send":
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"status": "queued", "agentId": "p_author_wait"}), stderr="")
                if subcmd == "inspect":
                    cur = next(it_a, seq_author_idle[-1])
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(cur), stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            it_a = iter(seq_author_idle)
            with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
                 mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_cli_and_flaky_git):
                daemon._report_result.reset_mock()
                daemon.execute_task(author_task_99)
                rep_5b = daemon._report_result.call_args.kwargs
                self.assertEqual(rep_5b["status"], "failed")
                self.assertNotIn("last_seen_seq", rep_5b)

        # #103-1: CLI wake 暂停在 build_cli_command 期间执行 stop 至 succeeded -> 恢复后绝不调用 subprocess.run，也绝不代发回板
        cli_race_daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        cli_race_daemon.client = mock.MagicMock()
        cli_race_daemon.client.node_id = "dev-laptop"
        cli_race_daemon.client.read_board.return_value = {
            "head": 2,
            "messages": [{"seq": 2, "author": "coordinator", "mentions": ["audit"], "body": "@audit cli check"}],
        }
        cli_race_daemon._lock = __import__("threading").Lock()
        cli_race_daemon._active_workers = {}
        cli_race_daemon._active_tasks_by_id = {}
        cli_race_daemon._report_result = mock.MagicMock()
        cli_race_daemon.paseo_driver = None
        cli_cmd_entered = __import__("threading").Event()
        cli_stop_done = __import__("threading").Event()
        cli_hub_stopped = {"flag": False}

        def _pause_in_build_cmd(*_a, **_kw):
            cli_cmd_entered.set()
            cli_stop_done.wait(timeout=5.0)
            return (["/bin/codex", "exec", "hi"], "codex")

        def _cli_prog(tid, **_kw):
            if tid == "tid_cli_wake_1" and cli_hub_stopped["flag"]:
                raise matrix_swarm.SwarmApiError(409, "TASK_SUPERSEDED")
            return {"ok": True}

        cli_race_daemon.client.report_task_progress.side_effect = _cli_prog
        cli_race_daemon.client.get_swarm.side_effect = lambda *_a, **_kw: {
            "members": [
                {
                    "name": "audit",
                    "state": "stopped" if cli_hub_stopped["flag"] else "working",
                    "active_task_id": None if cli_hub_stopped["flag"] else "tid_cli_wake_1",
                }
            ]
        }
        codex_exec_calls = []

        def _cli_run_guard(cmd, **kw):
            if cmd and cmd[0] == "git":
                return real_subproc_run(cmd, **kw)
            codex_exec_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout='{"result":"should never post"}', stderr="")

        with mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "build_cli_command", side_effect=_pause_in_build_cmd), \
             mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_cli_run_guard):
            t_cli = __import__("threading").Thread(
                target=cli_race_daemon.execute_task,
                args=(
                    {
                        "task_id": "tid_cli_wake_1",
                        "task_seq": 1,
                        "action": "wake_worker",
                        "swarm_id": "swm_103_1",
                        "member_name": "audit",
                        "params": {
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(self.repo),
                            "driver": "cli",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "since_seq": 1,
                            "trigger_seq": 2,
                        },
                    },
                ),
            )
            t_cli.start()
            self.assertTrue(cli_cmd_entered.wait(timeout=3.0))
            cli_race_daemon.execute_task(
                {
                    "task_id": "tid_cli_stop_2",
                    "task_seq": 2,
                    "action": "stop_worker",
                    "swarm_id": "swm_103_1",
                    "member_name": "audit",
                    "params": {"driver": "cli"},
                }
            )
            cli_hub_stopped["flag"] = True
            cli_stop_done.set()
            t_cli.join(timeout=3.0)
            self.assertEqual(codex_exec_calls, [])
            cli_race_daemon.client.post_message.assert_not_called()

        # #103-2: Paseo 首启 spawn 尚未返回时排入并执行 stop/kill（params 中 driver_session_id 为 None）-> 新建会话必须被 stop 或 delete 回收 1 次！
        for ctrl_act, expected_hub_st in (("stop_worker", "stopped"), ("kill_worker", "killed")):
            sp_daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
            sp_daemon.client = mock.MagicMock()
            sp_daemon.client.node_id = "dev-laptop"
            sp_daemon.client.read_board.return_value = {"head": 1, "messages": []}
            sp_daemon._lock = __import__("threading").Lock()
            sp_daemon._active_workers = {}
            sp_daemon._active_tasks_by_id = {}
            sp_daemon._report_result = mock.MagicMock()
            sp_daemon.paseo_driver = mock.MagicMock()
            sp_entered = __import__("threading").Event()
            sp_release = __import__("threading").Event()
            sp_superseded = {"flag": False}

            def _slow_spawn(*_a, **_kw):
                sp_entered.set()
                sp_release.wait(timeout=5.0)
                return {"driver_session_id": "newly_spawned_sid", "worktree_path": str(self.repo)}

            def _sp_prog(tid, **_kw):
                if tid == "tid_sp_1" and sp_superseded["flag"]:
                    raise matrix_swarm.SwarmApiError(409, "TASK_SUPERSEDED")
                return {"ok": True}

            sp_daemon.paseo_driver.spawn.side_effect = _slow_spawn
            sp_daemon.client.report_task_progress.side_effect = _sp_prog
            sp_daemon.client.get_swarm.side_effect = lambda *_a, **_kw: {
                "members": [
                    {
                        "name": "p_sp",
                        "state": expected_hub_st if sp_superseded["flag"] else "working",
                        "active_task_id": None if sp_superseded["flag"] else "tid_sp_1",
                    }
                ]
            }
            t_sp_th = __import__("threading").Thread(
                target=sp_daemon.execute_task,
                args=(
                    {
                        "task_id": "tid_sp_1",
                        "task_seq": 1,
                        "action": "spawn_worker",
                        "swarm_id": f"swm_103_2_{ctrl_act}",
                        "member_name": "p_sp",
                        "params": {
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(self.repo),
                            "driver": "paseo",
                            "brief": "init",
                        },
                    },
                ),
            )
            t_sp_th.start()
            self.assertTrue(sp_entered.wait(timeout=3.0))
            sp_superseded["flag"] = True
            sp_daemon.execute_task(
                {
                    "task_id": "tid_ctrl_2",
                    "task_seq": 2,
                    "action": ctrl_act,
                    "swarm_id": f"swm_103_2_{ctrl_act}",
                    "member_name": "p_sp",
                    "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)},
                }
            )
            sp_release.set()
            t_sp_th.join(timeout=3.0)
            if ctrl_act == "stop_worker":
                sp_daemon.paseo_driver.stop.assert_called_once_with("newly_spawned_sid")
            else:
                sp_daemon.paseo_driver.delete.assert_called_once_with("newly_spawned_sid")

        # #103-4: 固定 HEAD 与 base_commit 不同，边界或最终 git cat-file -t 返回 1 时 strict 拒绝基线切换；有真实遥测但终态采集失败时不推旧基线且报 failed
        (Path(wt_99) / "src" / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
        _git(Path(wt_99), "add", "src/app.py")
        _git(Path(wt_99), "commit", "-m", "advance head past base_99")
        for cat_fail_set in ({2, 3}, {4, 5}):
            cat_calls = {"n": 0}

            def _cli_and_flaky_catfile(cmd, **kw):
                if cmd and cmd[0] == "git":
                    if len(cmd) >= 3 and cmd[1] == "cat-file" and cmd[2] == "-t":
                        cat_calls["n"] += 1
                        if cat_calls["n"] in cat_fail_set:
                            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
                    return real_subproc_run(cmd, **kw)
                subcmd = cmd[1] if len(cmd) > 1 else ""
                if subcmd == "send":
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"status": "queued", "agentId": "p_author_wait"}), stderr="")
                if subcmd == "inspect":
                    cur = next(it_c, seq_author_idle[-1])
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(cur), stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            it_c = iter(seq_author_idle)
            with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
                 mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_cli_and_flaky_catfile):
                daemon.client.push_artifact.reset_mock()
                daemon._report_result.reset_mock()
                daemon.execute_task(author_task_99)
                self.assertEqual(daemon._report_result.call_args.kwargs["status"], "failed")

        # 终态采集连续失败两次（即使有真实遥测推进 T1->T2->T5）：绝不推送旧基线补丁或报 succeeded
        seq_author_real_telemetry = [
            {"Id": "p_author_wait", "Cwd": wt_99, "Status": "running", "UpdatedAt": "2026-12-23T08:00:01Z"},
            {"Id": "p_author_wait", "Cwd": wt_99, "Status": "idle", "UpdatedAt": "2026-12-23T08:00:02Z"},
            {"Id": "p_author_wait", "Cwd": wt_99, "Status": "running", "UpdatedAt": "2026-12-23T08:00:03Z"},
            {"Id": "p_author_wait", "Cwd": wt_99, "Status": "idle", "UpdatedAt": "2026-12-23T08:00:05Z"},
            {"Id": "p_author_wait", "Cwd": wt_99, "Status": "idle", "UpdatedAt": "2026-12-23T08:00:05Z"},
        ]
        top_final_calls = {"n": 0}

        def _cli_real_telemetry_final_git_fail(cmd, **kw):
            if cmd and cmd[0] == "git":
                if len(cmd) >= 3 and cmd[1] == "rev-parse" and cmd[2] == "--show-toplevel":
                    top_final_calls["n"] += 1
                    if top_final_calls["n"] >= 3:
                        raise subprocess.TimeoutExpired(cmd, 5.0)
                return real_subproc_run(cmd, **kw)
            subcmd = cmd[1] if len(cmd) > 1 else ""
            if subcmd == "send":
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"status": "queued", "agentId": "p_author_wait"}), stderr="")
            if subcmd == "inspect":
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(next(it_rt, seq_author_real_telemetry[-1])), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        it_rt = iter(seq_author_real_telemetry)
        with mock.patch.object(matrix_swarmd.time, "sleep", lambda *_a: None), \
             mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_cli_real_telemetry_final_git_fail):
            daemon.client.push_artifact.reset_mock()
            daemon._report_result.reset_mock()
            daemon.execute_task(author_task_99)
            self.assertEqual(daemon._report_result.call_args.kwargs["status"], "failed")
            daemon.client.push_artifact.assert_not_called()

        # #103-6b: ~29.4 KB 合法长 brief 在 build_worker_bootstrap_prompt 下 <= 24576 B 且同时保留 Assignment 尾部与 post_message 回板指令
        huge_brief = "HEAD_SPEC_START " + ("架" * 9800) + " TAIL_ACCEPTANCE_MUST_SURVIVE"
        self.assertGreater(len(huge_brief.encode("utf-8")), 29000)
        boot_29k = matrix_swarmd.build_worker_bootstrap_prompt(
            {"member_name": "impl", "role": "author", "brief": huge_brief, "owned_paths": ["hub/"]},
            "swm_29k",
            board_messages=[{"seq": 1, "channel": "main", "author": "coordinator", "mentions": ["impl"], "body": f"@impl {huge_brief}"}],
            head_seq=1,
            compact_seq=0,
        )
        self.assertLessEqual(len(boot_29k.encode("utf-8")), 24576)
        self.assertIn("HEAD_SPEC_START", boot_29k)
        self.assertIn("TAIL_ACCEPTANCE_MUST_SURVIVE", boot_29k)
        self.assertIn("post_message", boot_29k)
        self.assertIn("read_board(seq=1, full=true)", boot_29k)

        # #107-1a: 代发前 channel="*" 读板暂停期间执行 stop 至 succeeded -> 恢复后绝不发出代发帖
        relay_daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        relay_daemon.client = mock.MagicMock()
        relay_daemon.client.node_id = "dev-laptop"
        relay_daemon._lock = __import__("threading").Lock()
        relay_daemon._active_workers = {}
        relay_daemon._active_tasks_by_id = {}
        relay_daemon._report_result = mock.MagicMock()
        relay_daemon.paseo_driver = None
        rb_star_entered = __import__("threading").Event()
        rb_star_release = __import__("threading").Event()
        relay_stopped = {"flag": False}

        def _rb_pause_on_star(sid, **kw):
            if kw.get("channel") == "*":
                rb_star_entered.set()
                rb_star_release.wait(timeout=5.0)
                return {"head": 2, "messages": []}
            return {"head": 2, "messages": [{"seq": 2, "author": "coordinator", "mentions": ["audit"], "body": "@audit go"}]}

        def _relay_prog(tid, **_kw):
            if tid == "t_relay_1" and relay_stopped["flag"]:
                raise matrix_swarm.SwarmApiError(409, "TASK_SUPERSEDED")
            return {"ok": True}

        relay_daemon.client.read_board.side_effect = _rb_pause_on_star
        relay_daemon.client.report_task_progress.side_effect = _relay_prog
        relay_daemon.client.get_swarm.side_effect = lambda *_a, **_kw: {
            "members": [
                {
                    "name": "audit",
                    "state": "stopped" if relay_stopped["flag"] else "working",
                    "active_task_id": None if relay_stopped["flag"] else "t_relay_1",
                }
            ]
        }

        def _cli_ok_run(cmd, **kw):
            if cmd and cmd[0] == "git":
                return real_subproc_run(cmd, **kw)
            return subprocess.CompletedProcess(cmd, 0, stdout='{"result":"auto relay text"}', stderr="")

        with mock.patch("matrix_swarmd.find_cli_binary", return_value="/bin/codex"), \
             mock.patch.object(matrix_swarmd.subprocess, "run", side_effect=_cli_ok_run):
            th_r = __import__("threading").Thread(
                target=relay_daemon.execute_task,
                args=(
                    {
                        "task_id": "t_relay_1",
                        "task_seq": 1,
                        "action": "wake_worker",
                        "swarm_id": "swm_107_1",
                        "member_name": "audit",
                        "params": {
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(self.repo),
                            "driver": "cli",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "since_seq": 1,
                            "trigger_seq": 2,
                        },
                    },
                ),
            )
            th_r.start()
            self.assertTrue(rb_star_entered.wait(timeout=3.0))
            relay_stopped["flag"] = True
            relay_daemon.execute_task(
                {"task_id": "t_relay_stop_2", "task_seq": 2, "action": "stop_worker", "swarm_id": "swm_107_1", "member_name": "audit", "params": {"driver": "cli"}}
            )
            rb_star_release.set()
            th_r.join(timeout=3.0)
            relay_daemon.client.post_message.assert_not_called()
            self.assertEqual(getattr(relay_daemon, "_member_cli_procs", {}), {})

        # #107-1b: push_remote_branch 在 commit_clean_worktree_changes 暂停期间 stop -> 恢复后绝不执行 git push
        push_calls = []
        commit_entered = __import__("threading").Event()
        commit_release = __import__("threading").Event()

        def _pause_commit(*_a, **_kw):
            commit_entered.set()
            commit_release.wait(timeout=5.0)
            return "deadbeef"

        def _spy_run_git(cwd, *args, **kw):
            if args and args[0] == "push":
                push_calls.append(args)
            return subprocess.CompletedProcess(["git", *args], 0, stdout="", stderr="")

        push_lock = __import__("threading").RLock()
        push_superseded = {"flag": False}

        def _chk_push():
            if push_superseded["flag"]:
                raise matrix_swarmd.SafeWorkerError("superseded before git push", is_quota=False)

        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "commit_clean_worktree_changes", side_effect=_pause_commit), \
             mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_spy_run_git):
            err_holder = []
            th_p = __import__("threading").Thread(
                target=lambda: (
                    err_holder.append("ok")
                    if matrix_swarmd.GitWorktreeManager.push_remote_branch(
                        str(self.repo),
                        swarm_id="swm_107_p",
                        member_name="a1",
                        branch_name="swarm/swm_107_p/a1",
                        push_lock=push_lock,
                        pre_push_check=_chk_push,
                    )
                    else None
                )
            )

            def _run_push_expect_err():
                try:
                    matrix_swarmd.GitWorktreeManager.push_remote_branch(
                        str(self.repo),
                        swarm_id="swm_107_p",
                        member_name="a1",
                        branch_name="swarm/swm_107_p/a1",
                        push_lock=push_lock,
                        pre_push_check=_chk_push,
                    )
                except matrix_swarmd.SafeWorkerError as e:
                    err_holder.append(str(e))

            th_p = __import__("threading").Thread(target=_run_push_expect_err)
            th_p.start()
            self.assertTrue(commit_entered.wait(timeout=3.0))
            with push_lock:
                push_superseded["flag"] = True
            commit_release.set()
            th_p.join(timeout=3.0)
            self.assertEqual(push_calls, [])
            self.assertEqual(len(err_holder), 1)

        # #107-2a: spawn -> stop -> wake -> stop 同一会话第二次 stop 必须再次调用驱动 stop（合计 2 次！）
        s2_daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        s2_daemon.client = mock.MagicMock()
        s2_daemon.client.node_id = "dev-laptop"
        s2_daemon.client.read_board.return_value = {"head": 2, "messages": [{"seq": 2, "author": "c", "mentions": ["p1"], "body": "@p1 hi"}]}
        s2_daemon.client.report_task_progress.return_value = {"ok": True}
        s2_daemon.client.get_swarm.return_value = {"members": [{"name": "p1", "state": "working", "active_task_id": None}]}
        s2_daemon._lock = __import__("threading").Lock()
        s2_daemon._active_workers = {}
        s2_daemon._active_tasks_by_id = {}
        s2_daemon._report_result = mock.MagicMock()
        s2_daemon.paseo_driver = mock.MagicMock()
        s2_daemon.paseo_driver.spawn.return_value = {"driver_session_id": "sess-1", "worktree_path": str(self.repo)}
        s2_daemon.paseo_driver.inspect.return_value = {"Id": "sess-1", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T10:00:00Z"}
        s2_daemon.paseo_driver.wake.return_value = {"status": "sent"}
        s2_daemon.paseo_driver.wait_until_idle.return_value = "idle"
        s2_daemon.paseo_driver.fetch_log_tail.return_value = []

        base_p1_params = {"role": "verifier", "workspace_mode": "inherit", "owned_paths": [], "repo_root": str(self.repo), "driver": "paseo", "brief": "go"}
        s2_daemon.execute_task({"task_id": "t_s2_1", "task_seq": 1, "action": "spawn_worker", "swarm_id": "swm_s2", "member_name": "p1", "params": base_p1_params})
        s2_daemon.execute_task({"task_id": "t_s2_2", "task_seq": 2, "action": "stop_worker", "swarm_id": "swm_s2", "member_name": "p1", "params": {"driver": "paseo", "driver_session_id": "sess-1"}})
        s2_daemon.execute_task({"task_id": "t_s2_3", "task_seq": 3, "action": "wake_worker", "swarm_id": "swm_s2", "member_name": "p1", "params": {**base_p1_params, "driver_session_id": "sess-1", "since_seq": 1, "trigger_seq": 2}})
        s2_daemon.execute_task({"task_id": "t_s2_4", "task_seq": 4, "action": "stop_worker", "swarm_id": "swm_s2", "member_name": "p1", "params": {"driver": "paseo", "driver_session_id": "sess-1"}})
        self.assertEqual(s2_daemon.paseo_driver.stop.call_count, 2)

        # #107-2b: 首启 A 挂起 -> 切模 B 成功 (sess-B) -> A 迟到返回 (sess-A) -> kill(sess-B) 必须同时完成 delete(sess-A) 与 delete(sess-B)！
        ab_daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        ab_daemon.client = mock.MagicMock()
        ab_daemon.client.node_id = "dev-laptop"
        ab_daemon.client.read_board.return_value = {"head": 1, "messages": []}
        ab_daemon._lock = __import__("threading").Lock()
        ab_daemon._active_workers = {}
        ab_daemon._active_tasks_by_id = {}
        ab_daemon._report_result = mock.MagicMock()
        ab_daemon.paseo_driver = mock.MagicMock()
        ab_daemon.paseo_driver.wait_until_idle.return_value = "idle"
        ab_daemon.paseo_driver.fetch_log_tail.return_value = []
        a_entered = __import__("threading").Event()
        a_release = __import__("threading").Event()
        b_active = {"flag": False}

        def _spawn_a_or_b(_sid, p_dict, *_a, **_kw):
            if p_dict.get("provider_model") == "model-A":
                a_entered.set()
                a_release.wait(timeout=5.0)
                return {"driver_session_id": "sess-A", "worktree_path": str(self.repo)}
            return {"driver_session_id": "sess-B", "worktree_path": str(self.repo)}

        def _ab_prog(tid, **_kw):
            if tid == "t_a_1" and b_active["flag"]:
                raise matrix_swarm.SwarmApiError(409, "TASK_SUPERSEDED")
            return {"ok": True}

        ab_daemon.paseo_driver.spawn.side_effect = _spawn_a_or_b
        ab_daemon.client.report_task_progress.side_effect = _ab_prog
        ab_daemon.client.get_swarm.side_effect = lambda *_a, **_kw: {
            "members": [
                {
                    "name": "ab",
                    "state": "waiting" if b_active["flag"] else "working",
                    "active_task_id": "t_b_2" if b_active["flag"] else "t_a_1",
                }
            ]
        }
        th_a = __import__("threading").Thread(
            target=ab_daemon.execute_task,
            args=({"task_id": "t_a_1", "task_seq": 1, "action": "spawn_worker", "swarm_id": "swm_ab", "member_name": "ab", "params": {**base_p1_params, "provider_model": "model-A"}},),
        )
        th_a.start()
        self.assertTrue(a_entered.wait(timeout=3.0))
        b_active["flag"] = True
        ab_daemon.execute_task({"task_id": "t_b_2", "task_seq": 2, "action": "switch_model", "swarm_id": "swm_ab", "member_name": "ab", "params": {**base_p1_params, "provider_model": "model-B", "driver_session_id": None}})
        a_release.set()
        th_a.join(timeout=3.0)
        ab_daemon.client.get_swarm.side_effect = lambda *_a, **_kw: {"members": [{"name": "ab", "state": "killed", "active_task_id": "t_kill_3"}]}
        ab_daemon.execute_task({"task_id": "t_kill_3", "task_seq": 3, "action": "kill_worker", "swarm_id": "swm_ab", "member_name": "ab", "params": {"driver": "paseo", "driver_session_id": "sess-B", "repo_root": str(self.repo)}})
        deleted_sids = [c.args[0] for c in ab_daemon.paseo_driver.delete.call_args_list]
        self.assertEqual(deleted_sids, ["sess-A", "sess-B"])

        # #107-3: paseo delete 退出码 1 时必须抛异常使 kill_worker 报 failed（绝不静默成功），且已不存在提示视为幂等成功
        real_p_drv = matrix_swarmd.PaseoWorkerDriver("/usr/bin/paseo", {})
        with mock.patch.object(
            matrix_swarmd.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["/usr/bin/paseo", "delete", "s1"], 1, stdout="", stderr="daemon internal error"),
        ):
            with self.assertRaises(RuntimeError):
                real_p_drv.delete("s1")
        with mock.patch.object(
            matrix_swarmd.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["/usr/bin/paseo", "delete", "s1"], 1, stdout="", stderr="Session s1 not found"),
        ):
            real_p_drv.delete("s1")

        # #111-3①: "connect: no such file or directory (daemon socket)" 严禁被误判为会话不存在！
        with mock.patch.object(
            matrix_swarmd.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                ["/usr/bin/paseo", "delete", "s1"],
                1,
                stdout="",
                stderr="connect: no such file or directory (daemon socket)",
            ),
        ):
            with self.assertRaises(RuntimeError):
                real_p_drv.delete("s1")

        # #111-1: 交接等待超时绝不能提前报 succeeded，且放行迟到首启后首启端必须自行完成 stop/delete 回收！
        for ctrl_act_111, hub_st_111 in (("stop_worker", "stopped"), ("kill_worker", "killed")):
            to_daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
            to_daemon.client = mock.MagicMock()
            to_daemon.client.node_id = "dev-laptop"
            to_daemon.client.hub_url = f"http://v11-timeout-{ctrl_act_111}"
            to_daemon.client.read_board.return_value = {"head": 1, "messages": []}
            to_daemon._lock = __import__("threading").Lock()
            to_daemon._active_workers = {}
            to_daemon._active_tasks_by_id = {}
            to_daemon._report_result = mock.MagicMock()
            to_daemon.paseo_driver = mock.MagicMock()
            sp_in_111 = __import__("threading").Event()
            sp_go_111 = __import__("threading").Event()
            ctrl_started = {"flag": False}

            def _slow_sp_111(*_a, **_kw):
                sp_in_111.set()
                sp_go_111.wait(timeout=5.0)
                return {"driver_session_id": f"late_sid_{ctrl_act_111}", "worktree_path": str(self.repo)}

            def _prog_111(tid, **_kw):
                if tid == "t_sp_slow" and ctrl_started["flag"]:
                    raise matrix_swarm.SwarmApiError(409, "TASK_SUPERSEDED")
                return {"ok": True}

            to_daemon.paseo_driver.spawn.side_effect = _slow_sp_111
            to_daemon.client.report_task_progress.side_effect = _prog_111
            to_daemon.client.get_swarm.side_effect = lambda *_a, **_kw: {
                "members": [
                    {
                        "name": "m_to",
                        "state": hub_st_111 if ctrl_started["flag"] else "working",
                        "active_task_id": "t_ctrl_to" if ctrl_started["flag"] else "t_sp_slow",
                    }
                ]
            }
            th_sp_111 = __import__("threading").Thread(
                target=to_daemon.execute_task,
                args=({"task_id": "t_sp_slow", "task_seq": 1, "action": "spawn_worker", "swarm_id": f"swm_111_1_{ctrl_act_111}", "member_name": "m_to", "params": base_p1_params},),
            )
            th_sp_111.start()
            self.assertTrue(sp_in_111.wait(timeout=3.0))
            ctrl_started["flag"] = True
            to_daemon.execute_task(
                {
                    "task_id": "t_ctrl_to",
                    "task_seq": 2,
                    "action": ctrl_act_111,
                    "swarm_id": f"swm_111_1_{ctrl_act_111}",
                    "member_name": "m_to",
                    "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo), "_inflight_wait_timeout_sec": 0.03},
                }
            )
            # 控制端超时必须报 failed，绝不能报 succeeded！
            ctrl_rep = [c.kwargs for c in to_daemon._report_result.call_args_list if c.args and c.args[0] == "t_ctrl_to"][0]
            self.assertEqual(ctrl_rep["status"], "failed")
            # 放行迟到首启 -> 首启端看到 accepted_by_ctrl 为空，必须自行回收 late_sid！
            sp_go_111.set()
            th_sp_111.join(timeout=3.0)
            if ctrl_act_111 == "stop_worker":
                to_daemon.paseo_driver.stop.assert_called_once_with(f"late_sid_{ctrl_act_111}")
            else:
                to_daemon.paseo_driver.delete.assert_called_once_with(f"late_sid_{ctrl_act_111}")

        # #111-2①: 首启 A 与强制切模 B 同时在途时执行 kill -> A 与 B 两个句柄均必须被 delete！
        dual_daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        dual_daemon.client = mock.MagicMock()
        dual_daemon.client.node_id = "dev-laptop"
        dual_daemon.client.hub_url = "http://v11-dual"
        dual_daemon.client.read_board.return_value = {"head": 1, "messages": []}
        dual_daemon.client.report_task_progress.return_value = {"ok": True}
        dual_daemon.client.get_swarm.return_value = {"members": [{"name": "m_dual", "state": "working", "active_task_id": None}]}
        dual_daemon._lock = __import__("threading").Lock()
        dual_daemon._active_workers = {}
        dual_daemon._active_tasks_by_id = {}
        dual_daemon._report_result = mock.MagicMock()
        dual_daemon.paseo_driver = mock.MagicMock()
        ev_a_in = __import__("threading").Event()
        ev_b_in = __import__("threading").Event()
        ev_ab_go = __import__("threading").Event()

        def _dual_spawn(_sid, p_d, *_a, **_kw):
            if p_d.get("provider_model") == "mA":
                ev_a_in.set()
                ev_ab_go.wait(timeout=5.0)
                return {"driver_session_id": "dual-A", "worktree_path": str(self.repo)}
            ev_b_in.set()
            ev_ab_go.wait(timeout=5.0)
            return {"driver_session_id": "dual-B", "worktree_path": str(self.repo)}

        dual_daemon.paseo_driver.spawn.side_effect = _dual_spawn
        th_da = __import__("threading").Thread(
            target=dual_daemon.execute_task,
            args=({"task_id": "t_da", "task_seq": 1, "action": "spawn_worker", "swarm_id": "swm_dual", "member_name": "m_dual", "params": {**base_p1_params, "provider_model": "mA"}},),
        )
        th_db = __import__("threading").Thread(
            target=dual_daemon.execute_task,
            args=({"task_id": "t_db", "task_seq": 2, "action": "switch_model", "swarm_id": "swm_dual", "member_name": "m_dual", "params": {**base_p1_params, "provider_model": "mB", "driver_session_id": None}},),
        )
        th_da.start()
        self.assertTrue(ev_a_in.wait(timeout=3.0))
        th_db.start()
        self.assertTrue(ev_b_in.wait(timeout=3.0))
        dual_daemon.client.get_swarm.return_value = {"members": [{"name": "m_dual", "state": "killed", "active_task_id": "t_dk"}]}
        th_dk = __import__("threading").Thread(
            target=dual_daemon.execute_task,
            args=({"task_id": "t_dk", "task_seq": 3, "action": "kill_worker", "swarm_id": "swm_dual", "member_name": "m_dual", "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)}},),
        )
        th_dk.start()
        __import__("time").sleep(0.03)
        ev_ab_go.set()
        th_da.join(timeout=3.0)
        th_db.join(timeout=3.0)
        th_dk.join(timeout=3.0)
        self.assertEqual({c.args[0] for c in dual_daemon.paseo_driver.delete.call_args_list}, {"dual-A", "dual-B"})

        # #111-2②: 第 1 代 A 挂起，第 2 代 stop 等待 A，期间第 3 代 wake 已成功创建 B，再令 A 无句柄失败 -> 旧 stop 恢复后绝不能 stop(B)！
        g3_daemon = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        g3_daemon.client = mock.MagicMock()
        g3_daemon.client.node_id = "dev-laptop"
        g3_daemon.client.hub_url = "http://v11-g3"
        g3_daemon.client.read_board.return_value = {"head": 2, "messages": [{"seq": 2, "author": "c", "mentions": ["m_g3"], "body": "@m_g3 go"}]}
        g3_daemon._lock = __import__("threading").Lock()
        g3_daemon._active_workers = {}
        g3_daemon._active_tasks_by_id = {}
        g3_daemon._report_result = mock.MagicMock()
        g3_daemon.paseo_driver = mock.MagicMock()
        g3_daemon.paseo_driver.inspect.return_value = {
            "Id": "sess-g3-B",
            "Cwd": str(self.repo),
            "Status": "idle",
            "UpdatedAt": "2026-12-23T10:00:00Z",
        }
        g3_daemon.paseo_driver.wait_until_idle.return_value = "idle"
        g3_daemon.paseo_driver.fetch_log_tail.return_value = []
        g1_in = __import__("threading").Event()
        g1_fail_go = __import__("threading").Event()
        cur_hub_ep = {"seq": 1, "act": "t_g1", "st": "working"}

        def _g3_spawn(_sid, p_d, *_a, **_kw):
            if p_d.get("provider_model") == "g1":
                g1_in.set()
                g1_fail_go.wait(timeout=5.0)
                raise RuntimeError("g1 spawn failed without handle")
            return {"driver_session_id": "sess-g3-B", "worktree_path": str(self.repo)}

        def _g3_prog(tid, **_kw):
            if tid != cur_hub_ep["act"]:
                raise matrix_swarm.SwarmApiError(409, "TASK_SUPERSEDED")
            return {"ok": True}

        g3_daemon.paseo_driver.spawn.side_effect = _g3_spawn
        g3_daemon.client.report_task_progress.side_effect = _g3_prog
        g3_daemon.client.get_swarm.side_effect = lambda *_a, **_kw: {
            "members": [{"name": "m_g3", "state": cur_hub_ep["st"], "active_task_id": cur_hub_ep["act"], "task_epoch": cur_hub_ep["seq"]}]
        }
        th_g1 = __import__("threading").Thread(
            target=g3_daemon.execute_task,
            args=({"task_id": "t_g1", "task_seq": 1, "action": "spawn_worker", "swarm_id": "swm_g3", "member_name": "m_g3", "params": {**base_p1_params, "provider_model": "g1"}},),
        )
        th_g1.start()
        self.assertTrue(g1_in.wait(timeout=3.0))
        cur_hub_ep.update({"seq": 2, "act": "t_g2_stop", "st": "stopped"})
        th_g2 = __import__("threading").Thread(
            target=g3_daemon.execute_task,
            args=({"task_id": "t_g2_stop", "task_seq": 2, "action": "stop_worker", "swarm_id": "swm_g3", "member_name": "m_g3", "params": {"driver": "paseo", "driver_session_id": None}},),
        )
        th_g2.start()
        __import__("time").sleep(0.03)
        # 第 3 代创建 sess-g3-B 并真正完成至 succeeded + waiting
        cur_hub_ep.update({"seq": 3, "act": "t_g3_wake", "st": "working"})
        g3_daemon.execute_task({"task_id": "t_g3_wake", "task_seq": 3, "action": "wake_worker", "swarm_id": "swm_g3", "member_name": "m_g3", "params": {**base_p1_params, "provider_model": "g3", "driver_session_id": None, "since_seq": 1, "trigger_seq": 2}})
        g3_wake_calls = [c for c in g3_daemon._report_result.call_args_list if c.args and c.args[0] == "t_g3_wake"]
        self.assertEqual(len(g3_wake_calls), 1)
        self.assertEqual(g3_wake_calls[0].kwargs["status"], "succeeded")
        self.assertEqual(g3_wake_calls[0].kwargs["member_state"], "waiting")
        self.assertEqual(g3_wake_calls[0].kwargs["driver_session_id"], "sess-g3-B")
        cur_hub_ep["st"] = "waiting"
        # 放行第 1 代失败 -> 第 2 代旧 stop 恢复后绝不能误停 sess-g3-B！
        g1_fail_go.set()
        th_g1.join(timeout=3.0)
        th_g2.join(timeout=3.0)
        g3_daemon.paseo_driver.stop.assert_not_called()

        # #111-3② (SDK 侧本地持久化账本): 更换全新 daemon 实例后重试无 driver_session_id 的 kill_worker 仍按账本精确 delete
        ledger_file = Path(self.tmp.name) / "cleanup-ledger.json"
        d_inst1 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        d_inst1.client = mock.MagicMock()
        d_inst1.client.node_id = "dev-laptop"
        d_inst1.client.hub_url = "http://v11-persist"
        d_inst1.client.report_task_progress.return_value = {"ok": True}
        d_inst1.client.get_swarm.return_value = {"members": [{"name": "mp", "state": "killed", "active_task_id": "tk1"}]}
        d_inst1._cleanup_state_path = ledger_file
        d_inst1._lock = __import__("threading").Lock()
        d_inst1._active_workers = {}
        d_inst1._active_tasks_by_id = {}
        d_inst1._report_result = mock.MagicMock()
        d_inst1.paseo_driver = mock.MagicMock()
        d_inst1.paseo_driver.delete.side_effect = subprocess.TimeoutExpired(["paseo", "delete"], 25.0)
        d_inst1._add_persisted_pending_target("swm_pers", "mp", {"driver": "paseo", "driver_session_id": "sid_pers_1", "repo_root": str(self.repo), "task_seq": 1})
        d_inst1.execute_task({"task_id": "tk1", "task_seq": 2, "action": "kill_worker", "swarm_id": "swm_pers", "member_name": "mp", "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)}})
        self.assertEqual(d_inst1._report_result.call_args.kwargs["status"], "failed")

        # 更换全新 daemon 实例 d_inst2，即使重试参数仍无 driver_session_id，也能从持久化账本恢复并完成 delete('sid_pers_1')！
        d_inst2 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        d_inst2.client = mock.MagicMock()
        d_inst2.client.node_id = "dev-laptop"
        d_inst2.client.hub_url = "http://v11-persist"
        d_inst2.client.report_task_progress.return_value = {"ok": True}
        d_inst2.client.get_swarm.return_value = {"members": [{"name": "mp", "state": "killed", "active_task_id": "tk2"}]}
        d_inst2._cleanup_state_path = ledger_file
        d_inst2._lock = __import__("threading").Lock()
        d_inst2._active_workers = {}
        d_inst2._active_tasks_by_id = {}
        d_inst2._report_result = mock.MagicMock()
        d_inst2.paseo_driver = mock.MagicMock()
        d_inst2.execute_task({"task_id": "tk2", "task_seq": 3, "action": "kill_worker", "swarm_id": "swm_pers", "member_name": "mp", "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)}})
        d_inst2.paseo_driver.delete.assert_called_once_with("sid_pers_1")
        self.assertEqual(d_inst2._report_result.call_args.kwargs["status"], "succeeded")

        # ==================== #115 V12 回归测试 ====================
        # #115-1: kill 持席位锁等待首次 progress 响应期间让 spawn 返回 -> 席位锁内原子移交，kill 必不漏删！
        v12_1 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v12_1.client = mock.MagicMock()
        v12_1.client.node_id = "dev-laptop"
        v12_1.client.hub_url = "http://v12-1"
        v12_1.client.read_board.return_value = {"head": 1, "messages": []}
        v12_1._lock = __import__("threading").Lock()
        v12_1._active_workers = {}
        v12_1._active_tasks_by_id = {}
        v12_1._report_result = mock.MagicMock()
        v12_1.paseo_driver = mock.MagicMock()
        sp_in_v12 = __import__("threading").Event()
        sp_ret_go = __import__("threading").Event()
        kill_prog1_in = __import__("threading").Event()
        kill_prog1_go = __import__("threading").Event()
        k1_active = {"flag": False}
        v12_1.client.get_swarm.side_effect = lambda *_a, **_kw: {
            "members": [
                {
                    "name": "m1",
                    "state": "killed" if k1_active["flag"] else "working",
                    "active_task_id": "tk_v12_1" if k1_active["flag"] else "tsp_v12_1",
                }
            ]
        }

        def _v12_1_spawn(*_a, **_kw):
            sp_in_v12.set()
            sp_ret_go.wait(timeout=5.0)
            return {"driver_session_id": "sid_gap_1", "worktree_path": str(self.repo)}

        kill_prog_cnt = {"n": 0}

        def _v12_1_prog(tid, **_kw):
            if tid == "tk_v12_1":
                kill_prog_cnt["n"] += 1
                if kill_prog_cnt["n"] == 1:
                    kill_prog1_in.set()
                    kill_prog1_go.wait(timeout=5.0)
                return {"ok": True}
            if not k1_active["flag"]:
                return {"ok": True}
            raise matrix_swarm.SwarmApiError(409, "TASK_SUPERSEDED")

        v12_1.paseo_driver.spawn.side_effect = _v12_1_spawn
        v12_1.client.report_task_progress.side_effect = _v12_1_prog
        th_sp_gap = __import__("threading").Thread(
            target=v12_1.execute_task,
            args=({"task_id": "tsp_v12_1", "task_seq": 1, "action": "spawn_worker", "swarm_id": "swm_v12_1", "member_name": "m1", "params": base_p1_params},),
        )
        th_sp_gap.start()
        self.assertTrue(sp_in_v12.wait(timeout=3.0))
        k1_active["flag"] = True
        th_k_gap = __import__("threading").Thread(
            target=v12_1.execute_task,
            args=({"task_id": "tk_v12_1", "task_seq": 2, "action": "kill_worker", "swarm_id": "swm_v12_1", "member_name": "m1", "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)}},),
        )
        th_k_gap.start()
        self.assertTrue(kill_prog1_in.wait(timeout=3.0))
        # 在 kill 持席位锁等待首次 progress 期间让 spawn 返回并进入席位锁等待
        sp_ret_go.set()
        __import__("time").sleep(0.05)
        kill_prog1_go.set()
        th_sp_gap.join(timeout=3.0)
        th_k_gap.join(timeout=3.0)
        v12_1.paseo_driver.delete.assert_called_once_with("sid_gap_1")
        k1_rep = [c.kwargs for c in v12_1._report_result.call_args_list if c.args and c.args[0] == "tk_v12_1"][0]
        self.assertEqual(k1_rep["status"], "succeeded")

        # #115-2①: kill 接收首启句柄后第二次 progress 抛 503 -> 必须报 failed 且本地账本 + Hub 回执均保留句柄供重试删除！
        v12_2a = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v12_2a.client = mock.MagicMock()
        v12_2a.client.node_id = "dev-laptop"
        v12_2a.client.hub_url = "http://v12-2a"
        v12_2a.client.read_board.return_value = {"head": 1, "messages": []}
        v12_2a._cleanup_state_path = Path(self.tmp.name) / "v12-2a-ledger.json"
        v12_2a._lock = __import__("threading").Lock()
        v12_2a._active_workers = {}
        v12_2a._active_tasks_by_id = {}
        v12_2a._report_result = mock.MagicMock()
        v12_2a.paseo_driver = mock.MagicMock()
        sp2a_in = __import__("threading").Event()
        sp2a_go = __import__("threading").Event()
        k2a_cur = {"st": "working", "act": "tsp_2a"}
        v12_2a.client.get_swarm.side_effect = lambda *_a, **_kw: {
            "members": [{"name": "m2a", "state": k2a_cur["st"], "active_task_id": k2a_cur["act"]}]
        }

        def _sp_2a(*_a, **_kw):
            sp2a_in.set()
            sp2a_go.wait(timeout=5.0)
            return {"driver_session_id": "sid_503", "worktree_path": str(self.repo)}

        p2a_cnt = {"n": 0}

        def _prog_2a(tid, **_kw):
            if tid == "tk_2a_1":
                p2a_cnt["n"] += 1
                if p2a_cnt["n"] == 2:
                    raise matrix_swarm.SwarmApiError(503, "Hub unavailable on 2nd progress")
                return {"ok": True}
            if tid == k2a_cur["act"]:
                return {"ok": True}
            raise matrix_swarm.SwarmApiError(409, "TASK_SUPERSEDED")

        v12_2a.paseo_driver.spawn.side_effect = _sp_2a
        v12_2a.client.report_task_progress.side_effect = _prog_2a
        th_sp2a = __import__("threading").Thread(
            target=v12_2a.execute_task,
            args=({"task_id": "tsp_2a", "task_seq": 1, "action": "spawn_worker", "swarm_id": "swm_2a", "member_name": "m2a", "params": base_p1_params},),
        )
        th_sp2a.start()
        self.assertTrue(sp2a_in.wait(timeout=3.0))
        k2a_cur.update({"st": "killed", "act": "tk_2a_1"})
        th_k2a = __import__("threading").Thread(
            target=v12_2a.execute_task,
            args=({"task_id": "tk_2a_1", "task_seq": 2, "action": "kill_worker", "swarm_id": "swm_2a", "member_name": "m2a", "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)}},),
        )
        th_k2a.start()
        __import__("time").sleep(0.03)
        sp2a_go.set()
        th_sp2a.join(timeout=3.0)
        th_k2a.join(timeout=3.0)
        k2a_rep = [c.kwargs for c in v12_2a._report_result.call_args_list if c.args and c.args[0] == "tk_2a_1"][0]
        self.assertEqual(k2a_rep["status"], "failed")
        self.assertEqual(k2a_rep["driver_session_id"], "sid_503")
        self.assertEqual(k2a_rep["data"]["pending_cleanup_targets"][0]["driver_session_id"], "sid_503")
        # 重试时即使参数全空亦能精确完成 delete('sid_503')
        k2a_cur.update({"st": "killed", "act": "tk_2a_2"})
        v12_2a.execute_task({"task_id": "tk_2a_2", "task_seq": 3, "action": "kill_worker", "swarm_id": "swm_2a", "member_name": "m2a", "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)}})
        v12_2a.paseo_driver.delete.assert_called_once_with("sid_503")

        # #115-2②: 首启返回有效 ID 但 cwd 不符，且 delete 抛超时 -> 等待的 kill 必报 failed 并保留有效 ID（不含无效路径），绝不清理无效工作树！
        v12_2b = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v12_2b.client = mock.MagicMock()
        v12_2b.client.node_id = "dev-laptop"
        v12_2b.client.hub_url = "http://v12-2b"
        v12_2b.client.read_board.return_value = {"head": 1, "messages": []}
        v12_2b.client.report_task_progress.return_value = {"ok": True}
        v12_2b._cleanup_state_path = Path(self.tmp.name) / "v12-2b-ledger.json"
        v12_2b._lock = __import__("threading").Lock()
        v12_2b._active_workers = {}
        v12_2b._active_tasks_by_id = {}
        v12_2b._report_result = mock.MagicMock()
        v12_2b.paseo_driver = mock.MagicMock()
        v12_2b.paseo_driver.delete.side_effect = subprocess.TimeoutExpired(["paseo", "delete"], 25.0)
        sp2b_in = __import__("threading").Event()
        sp2b_go = __import__("threading").Event()
        k2b_cur = {"st": "working", "act": "tsp_2b"}
        v12_2b.client.get_swarm.side_effect = lambda *_a, **_kw: {
            "members": [{"name": "m2b", "state": k2b_cur["st"], "active_task_id": k2b_cur["act"]}]
        }

        def _sp_2b(*_a, **_kw):
            sp2b_in.set()
            sp2b_go.wait(timeout=5.0)
            return {"driver_session_id": "sid_bad_cwd_to", "worktree_path": "/invalid/nonexistent/worktree"}

        v12_2b.paseo_driver.spawn.side_effect = _sp_2b
        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "cleanup_worktree") as mock_clean_wt_2b:
            th_sp2b = __import__("threading").Thread(
                target=v12_2b.execute_task,
                args=({"task_id": "tsp_2b", "task_seq": 1, "action": "spawn_worker", "swarm_id": "swm_2b", "member_name": "m2b", "params": {**base_p1_params, "role": "author", "workspace_mode": "worktree", "branch_name": "swarm/swm_2b/m2b"}},),
            )
            th_sp2b.start()
            self.assertTrue(sp2b_in.wait(timeout=3.0))
            k2b_cur.update({"st": "killed", "act": "tk_2b_1"})
            th_k2b = __import__("threading").Thread(
                target=v12_2b.execute_task,
                args=({"task_id": "tk_2b_1", "task_seq": 2, "action": "kill_worker", "swarm_id": "swm_2b", "member_name": "m2b", "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)}},),
            )
            th_k2b.start()
            __import__("time").sleep(0.03)
            sp2b_go.set()
            th_sp2b.join(timeout=3.0)
            th_k2b.join(timeout=3.0)
            k2b_rep = [c.kwargs for c in v12_2b._report_result.call_args_list if c.args and c.args[0] == "tk_2b_1"][0]
            self.assertEqual(k2b_rep["status"], "failed")
            self.assertEqual(k2b_rep["driver_session_id"], "sid_bad_cwd_to")
            self.assertIsNone(k2b_rep.get("worktree_path"))
            mock_clean_wt_2b.assert_not_called()
            # 重试时恢复正常 delete -> 删除会话且绝不对无效路径调用 cleanup_worktree！
            v12_2b.paseo_driver.delete.side_effect = None
            k2b_cur.update({"st": "killed", "act": "tk_2b_2"})
            v12_2b.execute_task({"task_id": "tk_2b_2", "task_seq": 3, "action": "kill_worker", "swarm_id": "swm_2b", "member_name": "m2b", "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)}})
            self.assertEqual(v12_2b.paseo_driver.delete.call_args.args[0], "sid_bad_cwd_to")
            mock_clean_wt_2b.assert_not_called()

        # #115-3: 首启交接给 stop 后再 kill -> stop 调用 1 次并保留句柄/工作树，随后同一 daemon kill 必须调用 delete 1 次！
        v12_3 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v12_3.client = mock.MagicMock()
        v12_3.client.node_id = "dev-laptop"
        v12_3.client.hub_url = "http://v12-3"
        v12_3.client.read_board.return_value = {"head": 1, "messages": []}
        v12_3.client.report_task_progress.return_value = {"ok": True}
        v12_3._cleanup_state_path = Path(self.tmp.name) / "v12-3-ledger.json"
        v12_3._lock = __import__("threading").Lock()
        v12_3._active_workers = {}
        v12_3._active_tasks_by_id = {}
        v12_3._report_result = mock.MagicMock()
        v12_3.paseo_driver = mock.MagicMock()
        sp3_in = __import__("threading").Event()
        sp3_go = __import__("threading").Event()
        k3_cur = {"st": "working", "act": "tsp_3"}
        v12_3.client.get_swarm.side_effect = lambda *_a, **_kw: {
            "members": [{"name": "m3", "state": k3_cur["st"], "active_task_id": k3_cur["act"]}]
        }

        def _sp_3(*_a, **_kw):
            sp3_in.set()
            sp3_go.wait(timeout=5.0)
            return {"driver_session_id": "sid_stop_then_kill", "worktree_path": str(self.repo)}

        v12_3.paseo_driver.spawn.side_effect = _sp_3
        th_sp3 = __import__("threading").Thread(
            target=v12_3.execute_task,
            args=({"task_id": "tsp_3", "task_seq": 1, "action": "spawn_worker", "swarm_id": "swm_3", "member_name": "m3", "params": base_p1_params},),
        )
        th_sp3.start()
        self.assertTrue(sp3_in.wait(timeout=3.0))
        k3_cur.update({"st": "stopped", "act": "tst_3"})
        th_st3 = __import__("threading").Thread(
            target=v12_3.execute_task,
            args=({"task_id": "tst_3", "task_seq": 2, "action": "stop_worker", "swarm_id": "swm_3", "member_name": "m3", "params": {"driver": "paseo", "driver_session_id": None}},),
        )
        th_st3.start()
        __import__("time").sleep(0.03)
        sp3_go.set()
        th_sp3.join(timeout=3.0)
        th_st3.join(timeout=3.0)
        v12_3.paseo_driver.stop.assert_called_once_with("sid_stop_then_kill")
        st3_rep = [c.kwargs for c in v12_3._report_result.call_args_list if c.args and c.args[0] == "tst_3"][0]
        self.assertEqual(st3_rep["status"], "succeeded")
        self.assertEqual(st3_rep["driver_session_id"], "sid_stop_then_kill")
        # 同一 daemon 随后执行无参 kill -> 必须真正 delete('sid_stop_then_kill') 1 次！
        k3_cur.update({"st": "killed", "act": "tk_3"})
        v12_3.execute_task({"task_id": "tk_3", "task_seq": 3, "action": "kill_worker", "swarm_id": "swm_3", "member_name": "m3", "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)}})
        v12_3.paseo_driver.delete.assert_called_once_with("sid_stop_then_kill")

        # #115-4: paseo_driver=None (paseo_ready=false) 或非目标错误 ("Session store not found" / "agent other-id not found") 必报失败并暂缓工作树清理！
        real_drv_v12 = matrix_swarmd.PaseoWorkerDriver("/usr/bin/paseo", {})
        for bad_stderr in ("Session store not found", "agent other-id not found"):
            with mock.patch.object(
                matrix_swarmd.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["/usr/bin/paseo", "delete", "session-1"], 1, stdout="", stderr=bad_stderr),
            ):
                with self.assertRaises(RuntimeError):
                    real_drv_v12.delete("session-1")

        v12_4 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v12_4.client = mock.MagicMock()
        v12_4.client.node_id = "dev-laptop"
        v12_4.client.hub_url = "http://v12-4"
        v12_4.client.report_task_progress.return_value = {"ok": True}
        v12_4.client.get_swarm.return_value = {"members": [{"name": "m4", "state": "killed", "active_task_id": "tk_no_drv"}]}
        v12_4._cleanup_state_path = Path(self.tmp.name) / "v12-4-ledger.json"
        v12_4._lock = __import__("threading").Lock()
        v12_4._active_workers = {}
        v12_4._active_tasks_by_id = {}
        v12_4._report_result = mock.MagicMock()
        v12_4.paseo_driver = None  # paseo_ready=false!
        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "cleanup_worktree") as mock_clean_wt_4:
            v12_4.execute_task(
                {
                    "task_id": "tk_no_drv",
                    "task_seq": 2,
                    "action": "kill_worker",
                    "swarm_id": "swm_4",
                    "member_name": "m4",
                    "params": {
                        "driver": "paseo",
                        "driver_session_id": "session-1",
                        "worktree_path": str(Path(self.tmp.name) / ".swarm" / "wt_m4"),
                        "branch_name": "swarm/swm_4/m4",
                        "repo_root": str(self.repo),
                    },
                }
            )
            rep_4 = v12_4._report_result.call_args.kwargs
            self.assertEqual(rep_4["status"], "failed")
            self.assertEqual(rep_4["driver_session_id"], "session-1")
            mock_clean_wt_4.assert_not_called()

        # ==================== #119 V13 回归测试 ====================
        # #119-4: 前缀相同但带连字符后缀的非目标 ID ("No such agent session-1-extra" / "unknown session: session-1-abc") 绝不能误认已删除！
        for prefix_collision_err in (
            "No such agent session-1-extra",
            "unknown session: session-1-abc",
            "Session session-1_2 not found",
        ):
            with mock.patch.object(
                matrix_swarmd.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["/usr/bin/paseo", "delete", "session-1"], 1, stdout="", stderr=prefix_collision_err),
            ):
                with self.assertRaises(RuntimeError):
                    real_drv_v12.delete("session-1")

        # #119-1: Codex A 完成后切 Claude B，B 首启在途时 stop -> stop(B) 与 stop(A) 均执行，但恢复句柄必须上报 B（若 B 无句柄则留空，绝不上报 A）！
        v13_1 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v13_1.client = mock.MagicMock()
        v13_1.client.node_id = "dev-laptop"
        v13_1.client.hub_url = "http://v13-1"
        v13_1.client.read_board.return_value = {"head": 2, "messages": [{"seq": 2, "author": "c", "mentions": ["msw"], "body": "@msw go"}]}
        v13_1._cleanup_state_path = Path(self.tmp.name) / "v13-1-ledger.json"
        v13_1._lock = __import__("threading").Lock()
        v13_1._active_workers = {}
        v13_1._active_tasks_by_id = {}
        v13_1._report_result = mock.MagicMock()
        v13_1.paseo_driver = mock.MagicMock()
        v13_1.paseo_driver.inspect.return_value = {"Id": "sid-A", "Cwd": str(self.repo), "Status": "idle", "UpdatedAt": "2026-12-23T10:00:00Z"}
        v13_1.paseo_driver.wait_until_idle.return_value = "idle"
        v13_1.paseo_driver.fetch_log_tail.return_value = []
        sw_st = {"st": "working", "act": "t_codex_1", "ep": 1}
        v13_1.client.get_swarm.side_effect = lambda *_a, **_kw: {
            "members": [{"name": "msw", "state": sw_st["st"], "active_task_id": sw_st["act"], "task_epoch": sw_st["ep"]}]
        }
        v13_1.client.report_task_progress.side_effect = lambda tid, **_kw: (
            {"ok": True} if tid == sw_st["act"] else (_ for _ in ()).throw(matrix_swarm.SwarmApiError(409, "SUPERSEDED"))
        )
        b_sp_in = __import__("threading").Event()
        b_sp_go = __import__("threading").Event()

        def _v13_spawn(_sid, p_d, *_a, **_kw):
            if "codex" in str(p_d.get("provider_model") or ""):
                return {"driver_session_id": "sid-codex-A", "worktree_path": str(self.repo)}
            b_sp_in.set()
            b_sp_go.wait(timeout=5.0)
            return {"driver_session_id": "sid-claude-B", "worktree_path": str(self.repo)}

        v13_1.paseo_driver.spawn.side_effect = _v13_spawn
        v13_1.execute_task(
            {
                "task_id": "t_codex_1",
                "task_seq": 1,
                "action": "spawn_worker",
                "swarm_id": "swm_v13_1",
                "member_name": "msw",
                "params": {**base_p1_params, "provider_model": "codex/gpt-6.3-astra@max"},
            }
        )
        sw_st.update({"st": "working", "act": "t_claude_2", "ep": 2})
        th_b_sw = __import__("threading").Thread(
            target=v13_1.execute_task,
            args=(
                {
                    "task_id": "t_claude_2",
                    "task_seq": 2,
                    "action": "switch_model",
                    "swarm_id": "swm_v13_1",
                    "member_name": "msw",
                    "params": {**base_p1_params, "provider_model": "claude/claude-opus-5-5@max", "driver_session_id": None, "since_seq": 1},
                },
            ),
        )
        th_b_sw.start()
        self.assertTrue(b_sp_in.wait(timeout=3.0))
        sw_st.update({"st": "stopped", "act": "t_stop_3", "ep": 3})
        th_stop_sw = __import__("threading").Thread(
            target=v13_1.execute_task,
            args=(
                {
                    "task_id": "t_stop_3",
                    "task_seq": 3,
                    "action": "stop_worker",
                    "swarm_id": "swm_v13_1",
                    "member_name": "msw",
                    "params": {
                        "driver": "paseo",
                        "driver_session_id": None,
                        "current_provider_model": "claude/claude-opus-5-5@max",
                        "min_resumable_seq": 2,
                    },
                },
            ),
        )
        th_stop_sw.start()
        __import__("time").sleep(0.03)
        b_sp_go.set()
        th_b_sw.join(timeout=3.0)
        th_stop_sw.join(timeout=3.0)
        self.assertEqual({c.args[0] for c in v13_1.paseo_driver.stop.call_args_list}, {"sid-codex-A", "sid-claude-B"})
        stop_sw_rep = [c.kwargs for c in v13_1._report_result.call_args_list if c.args and c.args[0] == "t_stop_3"][0]
        self.assertEqual(stop_sw_rep["status"], "succeeded")
        self.assertEqual(stop_sw_rep["driver_session_id"], "sid-claude-B")

        # ==================== #123 V14 回归测试 ====================
        # #123-2a: 已有 Paseo 句柄 old-codex，换无 Paseo 的 daemon 接 wake 降级到 CLI -> 绝不能将 old-codex 传给 codex exec resume！
        v14_fb = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v14_fb.client = mock.MagicMock()
        v14_fb.client.node_id = "dev-laptop"
        v14_fb.client.hub_url = "http://v14-fb"
        v14_fb.client.read_board.return_value = {"head": 2, "messages": [{"seq": 2, "author": "c", "mentions": ["mfb"], "body": "@mfb wake"}]}
        v14_fb.client.report_task_progress.return_value = {"ok": True}
        v14_fb.client.get_swarm.return_value = {"members": [{"name": "mfb", "state": "working", "active_task_id": "t_fb_wake"}]}
        v14_fb._cleanup_state_path = Path(self.tmp.name) / "v14-fb-ledger.json"
        v14_fb._lock = __import__("threading").Lock()
        v14_fb._active_workers = {}
        v14_fb._active_tasks_by_id = {}
        v14_fb._report_result = mock.MagicMock()
        v14_fb.paseo_driver = None  # 降级为 CLI！
        seen_cli_resume_sids: list = []

        def _fake_cli_run_turn(**kw):
            seen_cli_resume_sids.append(kw.get("session_id"))
            return {
                "returncode": 1,
                "family": "codex",
                "driver_session_id": None,
                "summary": "",
                "raw_output": "cli error",
                "quota_exhausted": False,
                "log_tail": ["cli error"],
            }

        with mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", side_effect=_fake_cli_run_turn):
            v14_fb.execute_task(
                {
                    "task_id": "t_fb_wake",
                    "task_seq": 2,
                    "action": "wake_worker",
                    "swarm_id": "swm_v14_fb",
                    "member_name": "mfb",
                    "params": {
                        **base_p1_params,
                        "driver": "paseo",
                        "driver_session_id": "old-codex",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "since_seq": 1,
                        "trigger_seq": 2,
                    },
                }
            )
        self.assertEqual(seen_cli_resume_sids, [None])
        fb_rep = v14_fb._report_result.call_args.kwargs
        self.assertEqual(fb_rep["status"], "failed")
        self.assertEqual(fb_rep["driver"], "cli")
        self.assertTrue(
            any(x.get("driver") == "paseo" and x.get("driver_session_id") == "old-codex" for x in fb_rep["data"]["pending_cleanup_targets"])
        )

        # #123-3: Popen 阻塞未退出（terminate 后 poll() 仍为 None，或 terminate 抛 OSError）-> 必保留登记、报 failed、暂缓清理工作树！
        for term_raises in (False, True):
            v14_p = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
            v14_p.client = mock.MagicMock()
            v14_p.client.node_id = "dev-laptop"
            v14_p.client.hub_url = f"http://v14-p-{term_raises}"
            v14_p.client.report_task_progress.return_value = {"ok": True}
            v14_p.client.get_swarm.return_value = {"members": [{"name": "mpop", "state": "killed", "active_task_id": "tk_pop_1"}]}
            v14_p._cleanup_state_path = Path(self.tmp.name) / f"v14-p-{term_raises}.json"
            v14_p._lock = __import__("threading").Lock()
            v14_p._active_workers = {}
            v14_p._active_tasks_by_id = {}
            v14_p._report_result = mock.MagicMock()
            v14_p.paseo_driver = None
            stub_popen = mock.MagicMock()
            stub_popen.poll.return_value = None
            if term_raises:
                stub_popen.terminate.side_effect = OSError("EPERM")
                stub_popen.kill.side_effect = OSError("EPERM")
            v14_p._register_cli_popen("swm_pop", "mpop", stub_popen, task_id="t_cli_run")
            with mock.patch.object(matrix_swarmd.GitWorktreeManager, "cleanup_worktree") as mock_wt_pop:
                v14_p.execute_task(
                    {
                        "task_id": "tk_pop_1",
                        "task_seq": 2,
                        "action": "kill_worker",
                        "swarm_id": "swm_pop",
                        "member_name": "mpop",
                        "params": {
                            "driver": "cli",
                            "driver_session_id": "cli-live-1",
                            "worktree_path": str(Path(self.tmp.name) / ".swarm" / "wt_pop"),
                            "branch_name": "swarm/swm_pop/mpop",
                            "repo_root": str(self.repo),
                            "_cli_exit_wait_timeout_sec": 0.1,
                        },
                    }
                )
                pop_rep = v14_p._report_result.call_args.kwargs
                self.assertEqual(pop_rep["status"], "failed")
                self.assertEqual(pop_rep["data"]["cleaned_cli_session_ids"], [])
                self.assertEqual(pop_rep["data"]["cleaned_worktree_keys"], [])
                mock_wt_pop.assert_not_called()
                # 未退出进程仍保留在登记表中；进程真正退出后重试 kill 方才清理工作树并 succeeded！
                stub_popen.poll.return_value = -15
                stub_popen.terminate.side_effect = None
                stub_popen.kill.side_effect = None
                v14_p.client.get_swarm.return_value = {"members": [{"name": "mpop", "state": "killed", "active_task_id": "tk_pop_2"}]}
                v14_p.execute_task(
                    {
                        "task_id": "tk_pop_2",
                        "task_seq": 3,
                        "action": "kill_worker",
                        "swarm_id": "swm_pop",
                        "member_name": "mpop",
                        "params": {
                            "driver": "cli",
                            "driver_session_id": "cli-live-1",
                            "worktree_path": str(Path(self.tmp.name) / ".swarm" / "wt_pop"),
                            "branch_name": "swarm/swm_pop/mpop",
                            "repo_root": str(self.repo),
                            "_cli_exit_wait_timeout_sec": 0.1,
                        },
                    }
                )
                self.assertEqual(v14_p._report_result.call_args.kwargs["status"], "succeeded")
                mock_wt_pop.assert_called_once()

        # #123-4: git worktree remove 与 branch -D 均退出 1 且目录仍存在 -> kill 必报 failed 且不写入 cleaned_worktree_keys！
        wt_fail_dir = Path(self.tmp.name) / ".swarm" / "wt_fail_123"
        wt_fail_dir.mkdir(parents=True, exist_ok=True)
        v14_wt = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v14_wt.client = mock.MagicMock()
        v14_wt.client.node_id = "dev-laptop"
        v14_wt.client.hub_url = "http://v14-wt"
        v14_wt.client.report_task_progress.return_value = {"ok": True}
        v14_wt.client.get_swarm.return_value = {"members": [{"name": "mwt", "state": "killed", "active_task_id": "tk_wt_1"}]}
        v14_wt._cleanup_state_path = Path(self.tmp.name) / "v14-wt.json"
        v14_wt._lock = __import__("threading").Lock()
        v14_wt._active_workers = {}
        v14_wt._active_tasks_by_id = {}
        v14_wt._report_result = mock.MagicMock()
        v14_wt.paseo_driver = None
        with mock.patch.object(
            matrix_swarmd.GitWorktreeManager,
            "_run_git",
            return_value=subprocess.CompletedProcess(["git"], 1, stdout="", stderr="locked"),
        ), mock.patch.object(matrix_swarmd.shutil, "rmtree", lambda *_a, **_kw: None):
            v14_wt.execute_task(
                {
                    "task_id": "tk_wt_1",
                    "task_seq": 2,
                    "action": "kill_worker",
                    "swarm_id": "swm_wt_fail",
                    "member_name": "mwt",
                    "params": {
                        "driver": "cli",
                        "driver_session_id": "cli-wt-1",
                        "worktree_path": str(wt_fail_dir),
                        "branch_name": "swarm/swm_wt_fail/mwt",
                        "repo_root": str(self.repo),
                    },
                }
            )
        wt_rep = v14_wt._report_result.call_args.kwargs
        self.assertEqual(wt_rep["status"], "failed")
        self.assertEqual(wt_rep["data"]["cleaned_worktree_keys"], [])
        self.assertEqual(wt_rep["data"]["cleaned_cli_session_ids"], [])

        # ==================== #127 V15 回归测试 ====================
        # #127-1: CLI wake communicate 超时且 kill 抛 OSError，poll() 仍为 None -> 两个 finally 均不得清空进程登记，随后 kill 必须阻断清理并报 failed！
        v15_cli = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v15_cli.client = mock.MagicMock()
        v15_cli.client.node_id = "dev-laptop"
        v15_cli.client.hub_url = "http://v15-cli-to"
        v15_cli.client.read_board.return_value = {"head": 2, "messages": [{"seq": 2, "author": "c", "mentions": ["m_cto"], "body": "@m_cto wake"}]}
        v15_cli.client.report_task_progress.return_value = {"ok": True}
        v15_cli._cleanup_state_path = Path(self.tmp.name) / "v15-cli-to.json"
        v15_cli._lock = __import__("threading").Lock()
        v15_cli._active_workers = {}
        v15_cli._active_tasks_by_id = {}
        v15_cli._report_result = mock.MagicMock()
        v15_cli.paseo_driver = None
        cto_st = {"st": "working", "act": "t_cto_wake"}
        v15_cli.client.get_swarm.side_effect = lambda *_a, **_kw: {
            "members": [{"name": "m_cto", "state": cto_st["st"], "active_task_id": cto_st["act"]}]
        }
        wt_cto_str, br_cto_str, _bc_cto = matrix_swarmd.GitWorktreeManager.ensure_worktree(
            str(self.repo),
            swarm_id="swm_cto",
            member_name="m_cto",
            branch_name="swarm/swm_cto/m_cto",
            base_ref="HEAD",
        )
        wt_cto = Path(wt_cto_str)
        orig_popen_cls = subprocess.Popen
        stuck_popen = mock.MagicMock()
        stuck_popen.poll.return_value = None
        stuck_popen.communicate.side_effect = subprocess.TimeoutExpired(["codex"], 5.0)
        stuck_popen.terminate.side_effect = OSError("EPERM")
        stuck_popen.kill.side_effect = OSError("EPERM")

        def _selective_popen(cmd, *a, **kw):
            if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
                return orig_popen_cls(cmd, *a, **kw)
            return stuck_popen

        with mock.patch.object(matrix_swarmd.subprocess, "Popen", side_effect=_selective_popen):
            v15_cli.execute_task(
                {
                    "task_id": "t_cto_wake",
                    "task_seq": 1,
                    "action": "wake_worker",
                    "swarm_id": "swm_cto",
                    "member_name": "m_cto",
                    "params": {
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["src/app.py"],
                        "repo_root": str(self.repo),
                        "worktree_path": str(wt_cto),
                        "branch_name": br_cto_str,
                        "driver": "cli",
                        "driver_session_id": "cli-to-sid",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "since_seq": 1,
                        "trigger_seq": 2,
                    },
                }
            )
        # 两个 finally 走完后，存活进程必须仍在 _member_cli_procs 中！
        self.assertEqual(len(v15_cli._member_cli_procs.get(("swm_cto", "m_cto"), [])), 1)
        cto_st.update({"st": "killed", "act": "t_cto_kill"})
        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "cleanup_worktree") as mock_wt_cto:
            v15_cli.execute_task(
                {
                    "task_id": "t_cto_kill",
                    "task_seq": 2,
                    "action": "kill_worker",
                    "swarm_id": "swm_cto",
                    "member_name": "m_cto",
                    "params": {
                        "driver": "cli",
                        "driver_session_id": "cli-to-sid",
                        "worktree_path": str(wt_cto),
                        "branch_name": "swarm/swm_cto/m_cto",
                        "repo_root": str(self.repo),
                        "_cli_exit_wait_timeout_sec": 0.1,
                    },
                }
            )
            mock_wt_cto.assert_not_called()
            k_cto_rep = [c.kwargs for c in v15_cli._report_result.call_args_list if c.args and c.args[0] == "t_cto_kill"][0]
            self.assertEqual(k_cto_rep["status"], "failed")
            self.assertEqual(k_cto_rep["data"]["cleaned_cli_session_ids"], [])
            self.assertEqual(k_cto_rep["data"]["cleaned_worktree_keys"], [])

        # #127-2 (本地无 ID 账本跨实例读回 + 已删 Paseo 会话不重删、缺 Paseo 时仍可清理工作树):
        no_id_ledger = Path(self.tmp.name) / "v15-noid-ledger.json"
        d_w1 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        d_w1.client = mock.MagicMock()
        d_w1._cleanup_state_path = no_id_ledger
        d_w1._lock = __import__("threading").Lock()
        d_w1._add_persisted_pending_target(
            "swm_noid",
            "mn",
            {"driver": "cli", "driver_session_id": "", "worktree_path": str(wt_cto), "branch_name": "swarm/swm_noid/mn", "repo_root": str(self.repo)},
        )
        d_w2 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        d_w2.client = mock.MagicMock()
        d_w2.client.node_id = "dev-laptop"
        d_w2.client.report_task_progress.return_value = {"ok": True}
        d_w2.client.get_swarm.return_value = {"members": [{"name": "mn", "state": "killed", "active_task_id": "tk_noid"}]}
        d_w2._cleanup_state_path = no_id_ledger
        d_w2._lock = __import__("threading").Lock()
        d_w2._active_workers = {}
        d_w2._active_tasks_by_id = {}
        d_w2._report_result = mock.MagicMock()
        d_w2.paseo_driver = None  # 缺 Paseo 时无 ID 工作树目标仍必须正常执行 Git 清理！
        read_back_items = d_w2._get_persisted_pending_list("swm_noid", "mn")
        self.assertEqual(len(read_back_items), 1)
        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "cleanup_worktree") as mock_wt_noid:
            d_w2.execute_task(
                {"task_id": "tk_noid", "task_seq": 2, "action": "kill_worker", "swarm_id": "swm_noid", "member_name": "mn", "params": {"driver": "cli", "driver_session_id": None, "repo_root": str(self.repo)}}
            )
            mock_wt_noid.assert_called_once()
            self.assertEqual(d_w2._report_result.call_args.kwargs["status"], "succeeded")

        # #127-3: 主仓不可用时带 swarm/ 分支必须报失败；worktree remove 返回 128 locked 时严禁调 rmtree 或仓库级 worktree prune！
        with self.assertRaises(matrix_swarmd.SafeWorkerError):
            matrix_swarmd.GitWorktreeManager.cleanup_worktree(
                "/nonexistent/offline/repo",
                worktree_path="/nonexistent/offline/repo/.swarm/wt_1",
                branch_name="swarm/swm_off/m1",
                strict=True,
            )
        locked_wt_dir = Path(self.tmp.name) / ".swarm" / "wt_locked_128"
        locked_wt_dir.mkdir(parents=True, exist_ok=True)
        git_subcmds_seen: list = []

        def _locked_git_runner(_repo, *args, **_kw):
            git_subcmds_seen.append(args)
            if args[:2] == ("worktree", "remove"):
                return subprocess.CompletedProcess(["git", *args], 128, stdout="", stderr="fatal: cannot remove a locked working tree")
            return subprocess.CompletedProcess(["git", *args], 0, stdout="", stderr="")

        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_locked_git_runner), \
             mock.patch.object(matrix_swarmd.shutil, "rmtree") as mock_rmtree_locked:
            with self.assertRaises(matrix_swarmd.SafeWorkerError):
                matrix_swarmd.GitWorktreeManager.cleanup_worktree(
                    str(self.repo),
                    worktree_path=str(locked_wt_dir),
                    branch_name=None,
                    strict=True,
                )
            mock_rmtree_locked.assert_not_called()
            self.assertTrue(locked_wt_dir.exists())
            self.assertFalse(any(a[:2] == ("worktree", "prune") for a in git_subcmds_seen))

        # ==================== #131 V16 回归测试 ====================
        # #131-1: 迟到首启自行 delete 成功后调用 cleanup_worktree 遇 128 locked -> 严禁调 rmtree 或标已清，单独持久化无 ID 工作树并在失败回执携带路径！
        v16_late = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v16_late.client = mock.MagicMock()
        v16_late.client.node_id = "dev-laptop"
        v16_late.client.hub_url = "http://v16-late"
        v16_late.client.read_board.return_value = {"head": 1, "messages": []}
        v16_late._cleanup_state_path = Path(self.tmp.name) / "v16-late-ledger.json"
        v16_late._lock = __import__("threading").Lock()
        v16_late._active_workers = {}
        v16_late._active_tasks_by_id = {}
        v16_late._report_result = mock.MagicMock()
        v16_late.paseo_driver = mock.MagicMock()
        wt_late_str, br_late_str, _bc_late = matrix_swarmd.GitWorktreeManager.ensure_worktree(
            str(self.repo),
            swarm_id="swm_v16_late",
            member_name="m_late",
            branch_name="swarm/swm_v16_late/m_late",
            base_ref="HEAD",
        )
        late_killed = {"flag": False}
        v16_late.client.get_swarm.side_effect = lambda *_a, **_kw: {
            "members": [{"name": "m_late", "state": "killed" if late_killed["flag"] else "working", "active_task_id": None if late_killed["flag"] else "tsp_v16_late"}]
        }

        def _v16_late_prog(tid, **_kw):
            if late_killed["flag"]:
                raise matrix_swarm.SwarmApiError(409, "SUPERSEDED_BY_HUB_KILL")
            return {"ok": True}

        def _v16_late_spawn(*_a, **_kw):
            late_killed["flag"] = True  # Hub 在 daemon 领取 kill 前已将席位标为 killed
            return {"driver_session_id": "sid_late_128", "worktree_path": wt_late_str}

        v16_late.client.report_task_progress.side_effect = _v16_late_prog
        v16_late.paseo_driver.spawn.side_effect = _v16_late_spawn
        orig_run_git = matrix_swarmd.GitWorktreeManager._run_git

        def _late_git_128(r_root, *g_args, **g_kw):
            if g_args[:2] == ("worktree", "remove"):
                return subprocess.CompletedProcess(["git", *g_args], 128, stdout="", stderr="fatal: cannot remove a locked working tree")
            return orig_run_git(r_root, *g_args, **g_kw)

        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_late_git_128), \
             mock.patch.object(matrix_swarmd.shutil, "rmtree") as mock_late_rmtree:
            v16_late.execute_task(
                {
                    "task_id": "tsp_v16_late",
                    "task_seq": 1,
                    "action": "spawn_worker",
                    "swarm_id": "swm_v16_late",
                    "member_name": "m_late",
                    "params": {
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["src/app.py"],
                        "repo_root": str(self.repo),
                        "branch_name": br_late_str,
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "go",
                    },
                }
            )
            mock_late_rmtree.assert_not_called()
        v16_late.paseo_driver.delete.assert_called_once_with("sid_late_128")
        late_rep = v16_late._report_result.call_args.kwargs
        self.assertEqual(late_rep["status"], "failed")
        self.assertEqual(late_rep["worktree_path"], wt_late_str)
        self.assertEqual(late_rep["data"]["deleted_session_ids"], ["sid_late_128"])
        self.assertEqual(len(v16_late._get_persisted_pending_list("swm_v16_late", "m_late")), 1)
        self.assertEqual(v16_late._get_persisted_pending_list("swm_v16_late", "m_late")[0]["driver_session_id"], "")
        self.assertEqual(v16_late._get_persisted_pending_list("swm_v16_late", "m_late")[0]["worktree_path"], wt_late_str)

        # #131-2: 空根 researcher 首启 CLI，communicate 超时且 terminate/kill 抛 OSError、poll() 仍为 None -> 严禁在异常出口 rmtree 新建 scratch！
        isolated_sc_v16 = Path(self.tmp.name) / "v16-scratch-root"
        v16_sc = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v16_sc.client = mock.MagicMock()
        v16_sc.client.node_id = "dev-laptop"
        v16_sc.client.hub_url = "http://v16-sc"
        v16_sc.client.read_board.return_value = {"head": 1, "messages": []}
        v16_sc.client.report_task_progress.return_value = {"ok": True}
        v16_sc.client.get_swarm.return_value = {"members": [{"name": "r_sc", "state": "working", "active_task_id": "t_sc_1"}]}
        v16_sc._cleanup_state_path = Path(self.tmp.name) / "v16-sc-ledger.json"
        v16_sc._lock = __import__("threading").Lock()
        v16_sc._active_workers = {}
        v16_sc._active_tasks_by_id = {}
        v16_sc._report_result = mock.MagicMock()
        v16_sc.paseo_driver = None
        sc_popen = mock.MagicMock()
        sc_popen.poll.return_value = None
        sc_popen.communicate.side_effect = subprocess.TimeoutExpired(["codex"], 5.0)
        sc_popen.terminate.side_effect = OSError("EPERM")
        sc_popen.kill.side_effect = OSError("EPERM")
        with mock.patch("matrix_swarmd.get_scratch_root", return_value=isolated_sc_v16), \
             mock.patch.object(matrix_swarmd.subprocess, "Popen", side_effect=lambda cmd, *a, **kw: orig_popen_cls(cmd, *a, **kw) if cmd[0] == "git" else sc_popen), \
             mock.patch.object(matrix_swarmd.shutil, "rmtree") as mock_sc_rmtree:
            v16_sc.execute_task(
                {
                    "task_id": "t_sc_1",
                    "task_seq": 1,
                    "action": "spawn_worker",
                    "swarm_id": "swm_v16_sc",
                    "member_name": "r_sc",
                    "params": {
                        "role": "researcher",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": "",
                        "driver": "paseo",  # 同时覆盖边界 ①：请求 Paseo 降级 CLI 无旧 ID 预登记！
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "research",
                    },
                }
            )
            mock_sc_rmtree.assert_not_called()
        sc_pending = v16_sc._get_persisted_pending_list("swm_v16_sc", "r_sc")
        self.assertEqual(len(sc_pending), 1)
        self.assertTrue(Path(sc_pending[0]["worktree_path"]).exists())

        # #131 边界 ②: 同一工作树路径先后绑定两个不同 swarm/* 分支 A、B -> 目录清理 1 次，但 A、B 两个分支必须分别核验删除！
        br_multi_a = "swarm/swm_v16_br/branch_a"
        br_multi_b = "swarm/swm_v16_br/branch_b"
        subprocess.run(["git", "-C", str(self.repo), "branch", br_multi_a], check=True)
        wt_mb_str, _br_mb, _bc_mb = matrix_swarmd.GitWorktreeManager.ensure_worktree(
            str(self.repo),
            swarm_id="swm_v16_br",
            member_name="mbr",
            branch_name=br_multi_b,
            base_ref="HEAD",
        )
        v16_br = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v16_br.client = mock.MagicMock()
        v16_br.client.node_id = "dev-laptop"
        v16_br.client.hub_url = "http://v16-br"
        v16_br.client.report_task_progress.return_value = {"ok": True}
        v16_br.client.get_swarm.return_value = {"members": [{"name": "mbr", "state": "killed", "active_task_id": "tk_mbr"}]}
        v16_br._cleanup_state_path = Path(self.tmp.name) / "v16-br-ledger.json"
        v16_br._lock = __import__("threading").Lock()
        v16_br._active_workers = {}
        v16_br._active_tasks_by_id = {}
        v16_br._report_result = mock.MagicMock()
        v16_br.paseo_driver = None
        v16_br.execute_task(
            {
                "task_id": "tk_mbr",
                "task_seq": 3,
                "action": "kill_worker",
                "swarm_id": "swm_v16_br",
                "member_name": "mbr",
                "params": {
                    "driver": "cli",
                    "driver_session_id": None,
                    "repo_root": str(self.repo),
                    "pending_cleanup_targets": [
                        {"driver": "cli", "driver_session_id": "", "worktree_path": wt_mb_str, "branch_name": br_multi_a, "repo_root": str(self.repo)},
                        {"driver": "cli", "driver_session_id": "", "worktree_path": wt_mb_str, "branch_name": br_multi_b, "repo_root": str(self.repo)},
                    ],
                },
            }
        )
        self.assertEqual(v16_br._report_result.call_args.kwargs["status"], "succeeded")
        self.assertFalse(Path(wt_mb_str).exists())
        self.assertNotEqual(subprocess.run(["git", "-C", str(self.repo), "show-ref", "--verify", f"refs/heads/{br_multi_a}"], capture_output=True).returncode, 0)
        self.assertNotEqual(subprocess.run(["git", "-C", str(self.repo), "show-ref", "--verify", f"refs/heads/{br_multi_b}"], capture_output=True).returncode, 0)

        # ==================== #135 V17 回归测试 ====================
        # #135-1 方向一：同路径历史分支 A、B，worktree remove 返回 128 locked、B 仍被检出失败，旧分支 A 删除成功 ->
        # 绝不能写带路径的 cleaned_worktree_keys！换新实例解锁后重试 kill 必须再次调用 worktree remove 删除目录并删 B！
        wt_p1_dir = Path(self.tmp.name) / ".swarm" / "wt_v17_p1"
        wt_p1_dir.mkdir(parents=True, exist_ok=True)
        ledger_p1 = Path(self.tmp.name) / "v17-p1-ledger.json"
        v17_p1 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v17_p1.client = mock.MagicMock()
        v17_p1.client.node_id = "dev-laptop"
        v17_p1.client.hub_url = "http://v17-p1"
        v17_p1.client.report_task_progress.return_value = {"ok": True}
        v17_p1.client.get_swarm.return_value = {"members": [{"name": "mp1", "state": "killed", "active_task_id": "tk_p1_1"}]}
        v17_p1._cleanup_state_path = ledger_p1
        v17_p1._lock = __import__("threading").Lock()
        v17_p1._active_workers = {}
        v17_p1._active_tasks_by_id = {}
        v17_p1._report_result = mock.MagicMock()
        v17_p1.paseo_driver = None
        p1_unlocked = {"flag": False}
        wt_remove_calls: list = []
        br_del_calls: list = []

        def _p1_git_runner(r_path, *g_args, **_g_kw):
            if g_args[:2] == ("worktree", "remove"):
                wt_remove_calls.append((r_path, g_args[-1]))
                if not p1_unlocked["flag"]:
                    return subprocess.CompletedProcess(["git", *g_args], 128, stdout="", stderr="fatal: cannot remove a locked working tree")
                shutil.rmtree(g_args[-1], ignore_errors=True)
                return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")
            if g_args[:2] == ("branch", "-D"):
                br_del_calls.append((r_path, g_args[2]))
                if g_args[2].endswith("/B") and not p1_unlocked["flag"]:
                    return subprocess.CompletedProcess(["git", *g_args], 1, stdout="", stderr="error: Cannot delete branch checked out")
                return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")
            return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_p1_git_runner):
            v17_p1.execute_task(
                {
                    "task_id": "tk_p1_1",
                    "task_seq": 2,
                    "action": "kill_worker",
                    "swarm_id": "swm_v17_p1",
                    "member_name": "mp1",
                    "params": {
                        "driver": "cli",
                        "driver_session_id": None,
                        "repo_root": str(self.repo),
                        "cleaned_worktree_keys": [],
                        "cleaned_repo_branches": [],
                        "pending_cleanup_targets": [
                            {"driver": "cli", "driver_session_id": "", "worktree_path": str(wt_p1_dir), "branch_name": "swarm/s17/A", "repo_root": str(self.repo)},
                            {"driver": "cli", "driver_session_id": "", "worktree_path": str(wt_p1_dir), "branch_name": "swarm/s17/B", "repo_root": str(self.repo)},
                        ],
                    },
                }
            )
            rep_p1_1 = v17_p1._report_result.call_args.kwargs
            self.assertEqual(rep_p1_1["status"], "failed")
            self.assertEqual(rep_p1_1["data"]["cleaned_worktree_keys"], [])
            self.assertEqual(rep_p1_1["data"]["cleaned_repo_branches"], [f"{self.repo}|swarm/s17/A"])
            self.assertTrue(wt_p1_dir.exists())

            # 换全新 daemon 实例 + 解锁 -> 必须调用 worktree remove 删目录并删 B（且不再重删 A）！
            p1_unlocked["flag"] = True
            v17_p1_next = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
            v17_p1_next.client = mock.MagicMock()
            v17_p1_next.client.node_id = "dev-laptop"
            v17_p1_next.client.report_task_progress.return_value = {"ok": True}
            v17_p1_next.client.get_swarm.return_value = {"members": [{"name": "mp1", "state": "killed", "active_task_id": "tk_p1_2"}]}
            v17_p1_next._cleanup_state_path = Path(self.tmp.name) / "v17-p1-empty.json"
            v17_p1_next._lock = __import__("threading").Lock()
            v17_p1_next._active_workers = {}
            v17_p1_next._active_tasks_by_id = {}
            v17_p1_next._report_result = mock.MagicMock()
            v17_p1_next.paseo_driver = None
            v17_p1_next.execute_task(
                {
                    "task_id": "tk_p1_2",
                    "task_seq": 3,
                    "action": "kill_worker",
                    "swarm_id": "swm_v17_p1",
                    "member_name": "mp1",
                    "params": {
                        "driver": "cli",
                        "driver_session_id": None,
                        "repo_root": str(self.repo),
                        "cleaned_worktree_keys": rep_p1_1["data"]["cleaned_worktree_keys"],
                        "cleaned_repo_branches": rep_p1_1["data"]["cleaned_repo_branches"],
                        "pending_cleanup_targets": rep_p1_1["data"]["pending_cleanup_targets"],
                    },
                }
            )
            self.assertEqual(v17_p1_next._report_result.call_args.kwargs["status"], "succeeded")
            self.assertEqual(len(wt_remove_calls), 2)
            self.assertFalse(wt_p1_dir.exists())
            self.assertEqual([b for (_r, b) in br_del_calls], ["swarm/s17/A", "swarm/s17/B", "swarm/s17/B"])

        # #135-1 方向二：目录清理成功但分支删除失败 -> 记录目录已清键，重试仅重试分支（worktree remove 不重复调用）！
        wt_p2_dir = Path(self.tmp.name) / ".swarm" / "wt_v17_p2"
        wt_p2_dir.mkdir(parents=True, exist_ok=True)
        p2_br_ok = {"flag": False}
        p2_wt_calls: list = []

        def _p2_git_runner(r_path, *g_args, **_g_kw):
            if g_args[:2] == ("worktree", "remove"):
                p2_wt_calls.append(g_args[-1])
                shutil.rmtree(g_args[-1], ignore_errors=True)
                return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")
            if g_args[:2] == ("branch", "-D"):
                return subprocess.CompletedProcess(["git", *g_args], 0 if p2_br_ok["flag"] else 1, stdout="", stderr="" if p2_br_ok["flag"] else "ref lock")
            return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_p2_git_runner):
            v17_d2 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
            v17_d2.client = mock.MagicMock()
            v17_d2.client.node_id = "dev-laptop"
            v17_d2.client.report_task_progress.return_value = {"ok": True}
            v17_d2.client.get_swarm.return_value = {"members": [{"name": "mp2", "state": "killed", "active_task_id": "tk_p2_1"}]}
            v17_d2._cleanup_state_path = Path(self.tmp.name) / "v17-p2.json"
            v17_d2._lock = __import__("threading").Lock()
            v17_d2._active_workers = {}
            v17_d2._active_tasks_by_id = {}
            v17_d2._report_result = mock.MagicMock()
            v17_d2.paseo_driver = None
            v17_d2.execute_task(
                {
                    "task_id": "tk_p2_1",
                    "task_seq": 2,
                    "action": "kill_worker",
                    "swarm_id": "swm_v17_p2",
                    "member_name": "mp2",
                    "params": {
                        "driver": "cli",
                        "driver_session_id": None,
                        "repo_root": str(self.repo),
                        "cleaned_worktree_keys": [],
                        "cleaned_repo_branches": [],
                        "pending_cleanup_targets": [
                            {"driver": "cli", "driver_session_id": "", "worktree_path": str(wt_p2_dir), "branch_name": "swarm/s17/only_br", "repo_root": str(self.repo)}
                        ],
                    },
                }
            )
            rep_d2_1 = v17_d2._report_result.call_args.kwargs
            self.assertEqual(rep_d2_1["status"], "failed")
            self.assertEqual(rep_d2_1["data"]["cleaned_worktree_keys"], [str(wt_p2_dir)])
            self.assertEqual(rep_d2_1["data"]["cleaned_repo_branches"], [])
            p2_br_ok["flag"] = True
            v17_d2.client.get_swarm.return_value = {"members": [{"name": "mp2", "state": "killed", "active_task_id": "tk_p2_2"}]}
            v17_d2.execute_task(
                {
                    "task_id": "tk_p2_2",
                    "task_seq": 3,
                    "action": "kill_worker",
                    "swarm_id": "swm_v17_p2",
                    "member_name": "mp2",
                    "params": {
                        "driver": "cli",
                        "driver_session_id": None,
                        "repo_root": str(self.repo),
                        "cleaned_worktree_keys": rep_d2_1["data"]["cleaned_worktree_keys"],
                        "cleaned_repo_branches": rep_d2_1["data"]["cleaned_repo_branches"],
                        "pending_cleanup_targets": rep_d2_1["data"]["pending_cleanup_targets"],
                    },
                }
            )
            self.assertEqual(v17_d2._report_result.call_args.kwargs["status"], "succeeded")
            self.assertEqual(len(p2_wt_calls), 1)

        # #135-2: 历史同路径异仓异分支 (R1, W, br1) + (R2, W, br2) -> R2 的分支必须向 R2 发起 branch -D（绝不能发往 R1）！
        repo_r2 = Path(self.tmp.name) / "repo_r2"
        repo_r2.mkdir(parents=True, exist_ok=True)
        seen_repo_br_deletes: list = []

        def _xrepo_git_runner(r_path, *g_args, **_g_kw):
            if g_args[:2] == ("branch", "-D"):
                seen_repo_br_deletes.append((str(r_path), g_args[2]))
            return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_xrepo_git_runner):
            v17_xr = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
            v17_xr.client = mock.MagicMock()
            v17_xr.client.node_id = "dev-laptop"
            v17_xr.client.report_task_progress.return_value = {"ok": True}
            v17_xr.client.get_swarm.return_value = {"members": [{"name": "mxr", "state": "killed", "active_task_id": "tk_xr"}]}
            v17_xr._cleanup_state_path = Path(self.tmp.name) / "v17-xr.json"
            v17_xr._lock = __import__("threading").Lock()
            v17_xr._active_workers = {}
            v17_xr._active_tasks_by_id = {}
            v17_xr._report_result = mock.MagicMock()
            v17_xr.paseo_driver = None
            shared_wt_xr = str(Path(self.tmp.name) / ".swarm" / "wt_xr_shared")
            v17_xr.execute_task(
                {
                    "task_id": "tk_xr",
                    "task_seq": 2,
                    "action": "kill_worker",
                    "swarm_id": "swm_xr",
                    "member_name": "mxr",
                    "params": {
                        "driver": "cli",
                        "driver_session_id": None,
                        "repo_root": str(self.repo),
                        "cleaned_worktree_keys": [],
                        "cleaned_repo_branches": [],
                        "pending_cleanup_targets": [
                            {"driver": "cli", "driver_session_id": "", "worktree_path": shared_wt_xr, "branch_name": "swarm/xr/br_r1", "repo_root": str(self.repo)},
                            {"driver": "cli", "driver_session_id": "", "worktree_path": shared_wt_xr, "branch_name": "swarm/xr/br_r2", "repo_root": str(repo_r2)},
                        ],
                    },
                }
            )
            self.assertEqual(v17_xr._report_result.call_args.kwargs["status"], "succeeded")
            self.assertEqual(len(seen_repo_br_deletes), 2)
            self.assertEqual(set(seen_repo_br_deletes), {(str(self.repo), "swarm/xr/br_r1"), (str(repo_r2), "swarm/xr/br_r2")})

        # ==================== #139 V18 回归测试 ====================
        # #139-1 (SDK 侧目录归属冲突核实 & 防异仓误 rmtree):
        # a) 直接向未登记该路径的 R1 传 R2 的锁定工作树 -> 严禁调用 rmtree，必须抛 SafeWorkerError！
        wt_r2_locked = Path(self.tmp.name) / ".swarm" / "wt_v18_r2_locked"
        wt_r2_locked.mkdir(parents=True, exist_ok=True)

        def _conflict_git_runner(r_path, *g_args, **_g_kw):
            rp_s = str(r_path)
            if g_args[:2] == ("worktree", "remove"):
                if rp_s == str(self.repo):
                    return subprocess.CompletedProcess(["git", *g_args], 128, stdout="", stderr=f"fatal: '{g_args[-1]}' is not a working tree")
                return subprocess.CompletedProcess(["git", *g_args], 128, stdout="", stderr="fatal: cannot remove a locked working tree")
            if g_args[:3] == ("worktree", "list", "--porcelain"):
                if rp_s == str(self.repo):
                    return subprocess.CompletedProcess(["git", *g_args], 0, stdout=f"worktree {self.repo}\n", stderr="")
                if rp_s == str(repo_r2) or rp_s == str(wt_r2_locked):
                    return subprocess.CompletedProcess(
                        ["git", *g_args],
                        0,
                        stdout=f"worktree {repo_r2}\n\nworktree {wt_r2_locked}\nlocked\n",
                        stderr="",
                    )
            return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_conflict_git_runner), \
             mock.patch.object(matrix_swarmd.shutil, "rmtree") as mock_v18_rmtree:
            with self.assertRaises(matrix_swarmd.SafeWorkerError):
                matrix_swarmd.GitWorktreeManager.cleanup_worktree(
                    str(self.repo),
                    worktree_path=str(wt_r2_locked),
                    branch_name=None,
                    strict=True,
                )
            mock_v18_rmtree.assert_not_called()
            self.assertTrue(wt_r2_locked.exists())

            # b) 多候选仓库 [R1, R2] 指向同一锁定目录 wt_r2_locked 时，先核实实际登记在 R2（向 R2 调 worktree remove，0 次 rmtree）！
            wt_rm_repos_seen: list = []

            def _conflict_route_runner(r_path, *g_args, **_g_kw):
                if g_args[:2] == ("worktree", "remove"):
                    wt_rm_repos_seen.append(str(r_path))
                return _conflict_git_runner(r_path, *g_args, **_g_kw)

            with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_conflict_route_runner):
                v18_cf = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
                v18_cf.client = mock.MagicMock()
                v18_cf.client.node_id = "dev-laptop"
                v18_cf.client.report_task_progress.return_value = {"ok": True}
                v18_cf.client.get_swarm.return_value = {"members": [{"name": "mcf", "state": "killed", "active_task_id": "tk_cf"}]}
                v18_cf._cleanup_state_path = Path(self.tmp.name) / "v18-cf.json"
                v18_cf._lock = __import__("threading").Lock()
                v18_cf._active_workers = {}
                v18_cf._active_tasks_by_id = {}
                v18_cf._report_result = mock.MagicMock()
                v18_cf.paseo_driver = None
                v18_cf.execute_task(
                    {
                        "task_id": "tk_cf",
                        "task_seq": 2,
                        "action": "kill_worker",
                        "swarm_id": "swm_v18_cf",
                        "member_name": "mcf",
                        "params": {
                            "driver": "cli",
                            "driver_session_id": None,
                            "repo_root": str(self.repo),
                            "cleaned_worktree_keys": [],
                            "cleaned_repo_branches": [],
                            "pending_cleanup_targets": [
                                {"driver": "cli", "driver_session_id": "", "worktree_path": str(wt_r2_locked), "branch_name": None, "repo_root": str(self.repo)},
                                {"driver": "cli", "driver_session_id": "", "worktree_path": str(wt_r2_locked), "branch_name": None, "repo_root": str(repo_r2)},
                            ],
                        },
                    }
                )
                mock_v18_rmtree.assert_not_called()
                self.assertEqual(wt_rm_repos_seen, [str(repo_r2)])
                rep_cf = v18_cf._report_result.call_args.kwargs
                self.assertEqual(rep_cf["status"], "failed")
                # 异仓失败目标绝不能写入回执顶层 worktree_path！
                self.assertIsNone(rep_cf["worktree_path"])
                self.assertEqual(rep_cf["data"]["pending_cleanup_targets"][0]["repo_root"], str(repo_r2))

        # #139-2: worktree remove 成功且目录消失后，branch -D 抛 TimeoutExpired 或非零后 show-ref 抛 OSError（含 kill_worker 与迟到首启） ->
        # 必须保留 cleaned_worktree_keys=[纯路径]，换新实例重试时 worktree remove 调用 0 次！
        for exc_mode in ("timeout_on_branch", "oserror_on_show_ref"):
            wt_bexc = Path(self.tmp.name) / ".swarm" / f"wt_v18_{exc_mode}"
            wt_bexc.mkdir(parents=True, exist_ok=True)
            bexc_wt_calls: list = []
            bexc_br_ok = {"flag": False}

            def _bexc_git_runner(r_path, *g_args, **_g_kw):
                if g_args[:2] == ("worktree", "remove"):
                    bexc_wt_calls.append(g_args[-1])
                    shutil.rmtree(g_args[-1], ignore_errors=True)
                    return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")
                if g_args[:2] == ("branch", "-D"):
                    if not bexc_br_ok["flag"]:
                        if exc_mode == "timeout_on_branch":
                            raise subprocess.TimeoutExpired(["git", *g_args], 5.0)
                        return subprocess.CompletedProcess(["git", *g_args], 1, stdout="", stderr="error: branch not found")
                    return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")
                if g_args[:2] == ("show-ref", "--verify") and not bexc_br_ok["flag"] and exc_mode == "oserror_on_show_ref":
                    raise OSError("simulated show-ref I/O error")
                return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

            with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_bexc_git_runner):
                d_b1 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
                d_b1.client = mock.MagicMock()
                d_b1.client.node_id = "dev-laptop"
                d_b1.client.report_task_progress.return_value = {"ok": True}
                d_b1.client.get_swarm.return_value = {"members": [{"name": "mb", "state": "killed", "active_task_id": "tk_b1"}]}
                d_b1._cleanup_state_path = Path(self.tmp.name) / f"v18-{exc_mode}.json"
                d_b1._lock = __import__("threading").Lock()
                d_b1._active_workers = {}
                d_b1._active_tasks_by_id = {}
                d_b1._report_result = mock.MagicMock()
                d_b1.paseo_driver = None
                d_b1.execute_task(
                    {
                        "task_id": "tk_b1",
                        "task_seq": 2,
                        "action": "kill_worker",
                        "swarm_id": f"swm_{exc_mode}",
                        "member_name": "mb",
                        "params": {
                            "driver": "cli",
                            "driver_session_id": None,
                            "repo_root": str(self.repo),
                            "cleaned_worktree_keys": [],
                            "cleaned_repo_branches": [],
                            "pending_cleanup_targets": [
                                {"driver": "cli", "driver_session_id": "", "worktree_path": str(wt_bexc), "branch_name": "swarm/bexc/br1", "repo_root": str(self.repo)}
                            ],
                        },
                    }
                )
                rep_b1 = d_b1._report_result.call_args.kwargs
                self.assertEqual(rep_b1["status"], "failed")
                self.assertEqual(rep_b1["data"]["cleaned_worktree_keys"], [str(wt_bexc)])
                self.assertIsNone(rep_b1["data"]["pending_cleanup_targets"][0]["worktree_path"])
                self.assertEqual(rep_b1["data"]["pending_cleanup_targets"][0]["branch_name"], "swarm/bexc/br1")
                self.assertEqual(len(bexc_wt_calls), 1)

                # 换新实例恢复分支删除后重试：worktree remove 必须为 0 次额外调用！
                bexc_br_ok["flag"] = True
                d_b2 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
                d_b2.client = mock.MagicMock()
                d_b2.client.node_id = "dev-laptop"
                d_b2.client.report_task_progress.return_value = {"ok": True}
                d_b2.client.get_swarm.return_value = {"members": [{"name": "mb", "state": "killed", "active_task_id": "tk_b2"}]}
                d_b2._cleanup_state_path = Path(self.tmp.name) / f"v18-{exc_mode}.json"
                d_b2._lock = __import__("threading").Lock()
                d_b2._active_workers = {}
                d_b2._active_tasks_by_id = {}
                d_b2._report_result = mock.MagicMock()
                d_b2.paseo_driver = None
                d_b2.execute_task(
                    {
                        "task_id": "tk_b2",
                        "task_seq": 3,
                        "action": "kill_worker",
                        "swarm_id": f"swm_{exc_mode}",
                        "member_name": "mb",
                        "params": {
                            "driver": "cli",
                            "driver_session_id": None,
                            "repo_root": str(self.repo),
                            "cleaned_worktree_keys": rep_b1["data"]["cleaned_worktree_keys"],
                            "cleaned_repo_branches": rep_b1["data"]["cleaned_repo_branches"],
                            "pending_cleanup_targets": rep_b1["data"]["pending_cleanup_targets"],
                        },
                    }
                )
                self.assertEqual(d_b2._report_result.call_args.kwargs["status"], "succeeded")
                self.assertEqual(len(bexc_wt_calls), 1)

        # #139-2 迟到首启版：worktree remove 成功但 branch -D 抛 TimeoutExpired -> 保留 cleaned_worktree_keys=[纯路径] 且待清项 worktree_path 为 None！
        wt_late_to, br_late_to, _ = matrix_swarmd.GitWorktreeManager.ensure_worktree(
            str(self.repo),
            swarm_id="swm_v18_late_to",
            member_name="mlto",
            branch_name="swarm/swm_v18_late_to/mlto",
            base_ref="HEAD",
        )
        v18_lto = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        v18_lto.client = mock.MagicMock()
        v18_lto.client.node_id = "dev-laptop"
        v18_lto.client.hub_url = "http://v18-lto"
        v18_lto.client.read_board.return_value = {"head": 1, "messages": []}
        v18_lto._cleanup_state_path = Path(self.tmp.name) / "v18-lto.json"
        v18_lto._lock = __import__("threading").Lock()
        v18_lto._active_workers = {}
        v18_lto._active_tasks_by_id = {}
        v18_lto._report_result = mock.MagicMock()
        v18_lto.paseo_driver = mock.MagicMock()
        lto_killed = {"flag": False}
        v18_lto.client.get_swarm.side_effect = lambda *_a, **_kw: {
            "members": [{"name": "mlto", "state": "killed" if lto_killed["flag"] else "working", "active_task_id": None if lto_killed["flag"] else "tsp_lto"}]
        }
        v18_lto.client.report_task_progress.side_effect = lambda tid, **_kw: (_ for _ in ()).throw(matrix_swarm.SwarmApiError(409, "KILLED")) if lto_killed["flag"] else {"ok": True}

        def _lto_spawn(*_a, **_kw):
            lto_killed["flag"] = True
            return {"driver_session_id": "sid_lto_1", "worktree_path": wt_late_to}

        v18_lto.paseo_driver.spawn.side_effect = _lto_spawn

        def _lto_git(r_root, *g_args, **g_kw):
            if g_args[:2] == ("branch", "-D"):
                raise subprocess.TimeoutExpired(["git", *g_args], 5.0)
            return orig_run_git(r_root, *g_args, **g_kw)

        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_lto_git):
            v18_lto.execute_task(
                {
                    "task_id": "tsp_lto",
                    "task_seq": 1,
                    "action": "spawn_worker",
                    "swarm_id": "swm_v18_late_to",
                    "member_name": "mlto",
                    "params": {
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["src/a.py"],
                        "repo_root": str(self.repo),
                        "branch_name": br_late_to,
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "go",
                    },
                }
            )
        rep_lto = v18_lto._report_result.call_args.kwargs
        self.assertEqual(rep_lto["status"], "failed")
        self.assertEqual(rep_lto["data"]["cleaned_worktree_keys"], [wt_late_to])
        self.assertIsNone(rep_lto["worktree_path"])
        self.assertEqual(rep_lto["branch_name"], br_late_to)
        self.assertIsNone(v18_lto._get_persisted_pending_list("swm_v18_late_to", "mlto")[0]["worktree_path"])
        self.assertEqual(v18_lto._get_persisted_pending_list("swm_v18_late_to", "mlto")[0]["branch_name"], br_late_to)

        # ==================== #145 V19 回归测试 ====================
        # #145-1: 同主仓物理子目录下的未登记孤儿受管目录中仍有 uncommitted.txt（非空）且 worktree remove 返回 128 ->
        # 严禁调用 rmtree，只能尝试原子 rmdir（因非空失败），kill 必报 failed 并保留待清路径！清空文件后重试则原子 rmdir 成功！
        non_empty_orphan = Path(self.repo) / ".swarm" / "wt_v19_uncommitted"
        non_empty_orphan.mkdir(parents=True, exist_ok=True)
        uncommitted_f = non_empty_orphan / "uncommitted.txt"
        uncommitted_f.write_text("precious draft", encoding="utf-8")

        def _orphan_git_runner(r_path, *g_args, **_g_kw):
            if g_args[:2] == ("worktree", "remove"):
                return subprocess.CompletedProcess(["git", *g_args], 128, stdout="", stderr="fatal: not a working tree")
            if g_args[:3] == ("worktree", "list", "--porcelain"):
                return subprocess.CompletedProcess(["git", *g_args], 0, stdout=f"worktree {self.repo}\n", stderr="")
            return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_orphan_git_runner), \
             mock.patch.object(matrix_swarmd.shutil, "rmtree") as mock_v19_rmtree:
            d_ne1 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
            d_ne1.client = mock.MagicMock()
            d_ne1.client.node_id = "dev-laptop"
            d_ne1.client.report_task_progress.return_value = {"ok": True}
            d_ne1.client.get_swarm.return_value = {"members": [{"name": "mne", "state": "killed", "active_task_id": "tk_ne1"}]}
            d_ne1._cleanup_state_path = Path(self.tmp.name) / "v19-ne.json"
            d_ne1._lock = __import__("threading").Lock()
            d_ne1._active_workers = {}
            d_ne1._active_tasks_by_id = {}
            d_ne1._report_result = mock.MagicMock()
            d_ne1.paseo_driver = None
            d_ne1.execute_task(
                {
                    "task_id": "tk_ne1",
                    "task_seq": 2,
                    "action": "kill_worker",
                    "swarm_id": "swm_v19_ne",
                    "member_name": "mne",
                    "params": {
                        "driver": "cli",
                        "driver_session_id": None,
                        "repo_root": str(self.repo),
                        "cleaned_worktree_keys": [],
                        "cleaned_repo_branches": [],
                        "pending_cleanup_targets": [
                            {"driver": "cli", "driver_session_id": "", "worktree_path": str(non_empty_orphan), "branch_name": None, "repo_root": str(self.repo)}
                        ],
                    },
                }
            )
            mock_v19_rmtree.assert_not_called()
            self.assertTrue(uncommitted_f.exists())
            rep_ne1 = d_ne1._report_result.call_args.kwargs
            self.assertEqual(rep_ne1["status"], "failed")
            self.assertEqual(rep_ne1["data"]["cleaned_worktree_keys"], [])
            self.assertEqual(rep_ne1["data"]["pending_cleanup_targets"][0]["worktree_path"], str(non_empty_orphan))

            # 用户手动移走未提交文件使目录变空后重试：仍 0 次 rmtree，通过原子 rmdir 干净删除并报 succeeded！
            uncommitted_f.unlink()
            d_ne1.client.get_swarm.return_value = {"members": [{"name": "mne", "state": "killed", "active_task_id": "tk_ne2"}]}
            d_ne1.execute_task(
                {
                    "task_id": "tk_ne2",
                    "task_seq": 3,
                    "action": "kill_worker",
                    "swarm_id": "swm_v19_ne",
                    "member_name": "mne",
                    "params": {
                        "driver": "cli",
                        "driver_session_id": None,
                        "repo_root": str(self.repo),
                        "cleaned_worktree_keys": rep_ne1["data"]["cleaned_worktree_keys"],
                        "cleaned_repo_branches": rep_ne1["data"]["cleaned_repo_branches"],
                        "pending_cleanup_targets": rep_ne1["data"]["pending_cleanup_targets"],
                    },
                }
            )
            mock_v19_rmtree.assert_not_called()
            self.assertFalse(non_empty_orphan.exists())
            self.assertEqual(d_ne1._report_result.call_args.kwargs["status"], "succeeded")

        # #145-2 (SDK 侧): R1 当前无句柄，待清列表有同驱动同模型代际有效的 R2 旧句柄 -> stop_worker 停用 R2 会话但绝不将其选为恢复对象！
        d_st_xr = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        d_st_xr.client = mock.MagicMock()
        d_st_xr.client.node_id = "dev-laptop"
        d_st_xr.client.report_task_progress.return_value = {"ok": True}
        d_st_xr.client.get_swarm.return_value = {"members": [{"name": "mst", "state": "stopped", "active_task_id": "tk_st_xr"}]}
        d_st_xr._cleanup_state_path = Path(self.tmp.name) / "v19-st-xr.json"
        d_st_xr._lock = __import__("threading").Lock()
        d_st_xr._active_workers = {}
        d_st_xr._active_tasks_by_id = {}
        d_st_xr._report_result = mock.MagicMock()
        d_st_xr.paseo_driver = mock.MagicMock()
        d_st_xr.execute_task(
            {
                "task_id": "tk_st_xr",
                "task_seq": 3,
                "action": "stop_worker",
                "swarm_id": "swm_v19_st_xr",
                "member_name": "mst",
                "params": {
                    "driver": "paseo",
                    "driver_session_id": None,
                    "repo_root": str(self.repo),
                    "current_provider_model": "codex/gpt-6.3-astra@max",
                    "current_model_family": "codex",
                    "min_resumable_seq": 1,
                    "pending_cleanup_targets": [
                        {
                            "driver": "paseo",
                            "driver_session_id": "sid_r2_old",
                            "worktree_path": str(repo_r2 / ".swarm" / "wt_r2"),
                            "branch_name": "swarm/s/r2_old",
                            "repo_root": str(repo_r2),
                            "task_seq": 2,
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "model_family": "codex",
                        }
                    ],
                },
            }
        )
        d_st_xr.paseo_driver.stop.assert_called_once_with("sid_r2_old")
        rep_st_xr = d_st_xr._report_result.call_args.kwargs
        self.assertEqual(rep_st_xr["status"], "succeeded")
        self.assertIsNone(rep_st_xr["driver_session_id"])
        self.assertIsNone(rep_st_xr["worktree_path"])
        self.assertIsNone(rep_st_xr["branch_name"])
        self.assertEqual(rep_st_xr["data"]["pending_cleanup_targets"][0]["repo_root"], str(repo_r2))

        # ==================== #158 V22 回归测试 ====================
        # #158-1: 本地账本 _pending_item_dedup_key 按含规范化仓键保存/读回（同一 Paseo ID 依次登记 R1 无分支、R2/old，正反序仅靠本地账本换实例均完整恢复两仓！）
        for order_nm, pairs_v22 in (
            (
                "r1_then_r2",
                [
                    {"driver": "paseo", "driver_session_id": "sid_ledger_2repo", "worktree_path": None, "branch_name": None, "repo_root": str(self.repo)},
                    {"driver": "paseo", "driver_session_id": "sid_ledger_2repo", "worktree_path": None, "branch_name": "swarm/v22/old", "repo_root": str(repo_r2)},
                ],
            ),
            (
                "r2_then_r1",
                [
                    {"driver": "paseo", "driver_session_id": "sid_ledger_2repo", "worktree_path": None, "branch_name": "swarm/v22/old", "repo_root": str(repo_r2)},
                    {"driver": "paseo", "driver_session_id": "sid_ledger_2repo", "worktree_path": None, "branch_name": None, "repo_root": str(self.repo)},
                ],
            ),
        ):
            ledger_v22 = Path(self.tmp.name) / f"v22-ledger-{order_nm}.json"
            d_w_save = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
            d_w_save.client = mock.MagicMock()
            d_w_save._cleanup_state_path = ledger_v22
            d_w_save._lock = __import__("threading").Lock()
            for rec_p in pairs_v22:
                d_w_save._add_persisted_pending_target(f"swm_v22_{order_nm}", "mlg", rec_p)

            # 全新 daemon 实例仅靠本地账本文件（Hub params 无 pending_cleanup_targets）执行 kill -> 必须对 R2 执行 branch -D old！
            d_w_load = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
            d_w_load.client = mock.MagicMock()
            d_w_load.client.node_id = "dev-laptop"
            d_w_load.client.report_task_progress.return_value = {"ok": True}
            d_w_load.client.get_swarm.return_value = {"members": [{"name": "mlg", "state": "killed", "active_task_id": f"tk_lg_{order_nm}"}]}
            d_w_load._cleanup_state_path = ledger_v22
            d_w_load._lock = __import__("threading").Lock()
            d_w_load._active_workers = {}
            d_w_load._active_tasks_by_id = {}
            d_w_load._report_result = mock.MagicMock()
            d_w_load.paseo_driver = mock.MagicMock()
            loaded_items = d_w_load._get_persisted_pending_list(f"swm_v22_{order_nm}", "mlg")
            self.assertEqual(len(loaded_items), 2)
            lg_br_calls: list = []

            def _git_lg(r_path, *g_args, **_kw):
                if g_args[:2] == ("branch", "-D"):
                    lg_br_calls.append((str(r_path), g_args[2]))
                return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

            with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_git_lg):
                d_w_load.execute_task(
                    {
                        "task_id": f"tk_lg_{order_nm}",
                        "task_seq": 2,
                        "action": "kill_worker",
                        "swarm_id": f"swm_v22_{order_nm}",
                        "member_name": "mlg",
                        "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)},
                    }
                )
            self.assertEqual(d_w_load._report_result.call_args.kwargs["status"], "succeeded")
            d_w_load.paseo_driver.delete.assert_called_once_with("sid_ledger_2repo")
            self.assertEqual(lg_br_calls, [(str(repo_r2), "swarm/v22/old")])

        # #158-2: 现存受管目录在两仓外、无 .git，且两个 worktree list 均超时 -> 严禁猜最后一仓发起 worktree remove（0 次 remove，保留原始两仓候选报 failed）！
        ext_wt_to = Path(self.tmp.name) / ".swarm" / "wt_v22_both_timeout"
        ext_wt_to.mkdir(parents=True, exist_ok=True)
        to_remove_calls: list = []

        def _both_to_git(r_path, *g_args, **_kw):
            if g_args[:3] == ("worktree", "list", "--porcelain"):
                raise subprocess.TimeoutExpired(["git", *g_args], 5.0)
            if g_args[:2] == ("worktree", "remove"):
                to_remove_calls.append((str(r_path), g_args[-1]))
            return subprocess.CompletedProcess(["git", *g_args], 0, stdout="", stderr="")

        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_both_to_git):
            d_to = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
            d_to.client = mock.MagicMock()
            d_to.client.node_id = "dev-laptop"
            d_to.client.report_task_progress.return_value = {"ok": True}
            d_to.client.get_swarm.return_value = {"members": [{"name": "mto", "state": "killed", "active_task_id": "tk_to"}]}
            d_to._cleanup_state_path = Path(self.tmp.name) / "v22-to.json"
            d_to._lock = __import__("threading").Lock()
            d_to._active_workers = {}
            d_to._active_tasks_by_id = {}
            d_to._report_result = mock.MagicMock()
            d_to.paseo_driver = None
            d_to.execute_task(
                {
                    "task_id": "tk_to",
                    "task_seq": 2,
                    "action": "kill_worker",
                    "swarm_id": "swm_v22_to",
                    "member_name": "mto",
                    "params": {
                        "driver": "cli",
                        "driver_session_id": None,
                        "repo_root": str(self.repo),
                        "cleaned_worktree_keys": [],
                        "cleaned_repo_branches": [],
                        "pending_cleanup_targets": [
                            {"driver": "cli", "driver_session_id": "", "worktree_path": str(ext_wt_to), "branch_name": None, "repo_root": str(self.repo)},
                            {"driver": "cli", "driver_session_id": "", "worktree_path": str(ext_wt_to), "branch_name": None, "repo_root": str(repo_r2)},
                        ],
                    },
                }
            )
            self.assertEqual(to_remove_calls, [])
            rep_to = d_to._report_result.call_args.kwargs
            self.assertEqual(rep_to["status"], "failed")
            kept_repos_to = {pt["repo_root"] for pt in rep_to["data"]["pending_cleanup_targets"]}
            self.assertEqual(kept_repos_to, {str(self.repo), str(repo_r2)})

        # ==================== #162 V23 回归测试 ====================
        # #162-2: _add_persisted_pending_target 逐条登记严格按 _pending_item_dedup_key 匹配：
        # a) 先登记 R2/old，再登记仅含 driver+sid+repo_root=None -> 重启后两记录独立保留，kill 仅在 R2 删 old（R1 为 0）！
        lg_a = Path(self.tmp.name) / "v23-add-none.json"
        d_a_save = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        d_a_save.client = mock.MagicMock()
        d_a_save._cleanup_state_path = lg_a
        d_a_save._lock = __import__("threading").Lock()
        d_a_save._add_persisted_pending_target("swm_v23_a", "ma", {"driver": "paseo", "driver_session_id": "s_add_1", "repo_root": str(repo_r2), "branch_name": "swarm/v23/old"})
        d_a_save._add_persisted_pending_target("swm_v23_a", "ma", {"driver": "paseo", "driver_session_id": "s_add_1", "repo_root": None})
        d_a_load = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        d_a_load.client = mock.MagicMock()
        d_a_load.client.node_id = "dev-laptop"
        d_a_load.client.report_task_progress.return_value = {"ok": True}
        d_a_load.client.get_swarm.return_value = {"members": [{"name": "ma", "state": "killed", "active_task_id": "tk_a"}]}
        d_a_load._cleanup_state_path = lg_a
        d_a_load._lock = __import__("threading").Lock()
        d_a_load._active_workers = {}
        d_a_load._active_tasks_by_id = {}
        d_a_load._report_result = mock.MagicMock()
        d_a_load.paseo_driver = mock.MagicMock()
        self.assertEqual(len(d_a_load._get_persisted_pending_list("swm_v23_a", "ma")), 2)
        br_a_calls: list = []
        with mock.patch.object(
            matrix_swarmd.GitWorktreeManager,
            "_run_git",
            side_effect=lambda rp, *ga, **_kw: (br_a_calls.append((str(rp), ga[2])) or subprocess.CompletedProcess(["git", *ga], 0, stdout="", stderr=""))
            if ga[:2] == ("branch", "-D")
            else subprocess.CompletedProcess(["git", *ga], 0, stdout="", stderr=""),
        ):
            d_a_load.execute_task({"task_id": "tk_a", "task_seq": 2, "action": "kill_worker", "swarm_id": "swm_v23_a", "member_name": "ma", "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)}})
        self.assertEqual(br_a_calls, [(str(repo_r2), "swarm/v23/old")])

        # b) 先登记 R2/old，再登记缺 repo_root 且带 audit -> 重启后 kill 分别向 R2 删 old、向默认仓 R1 删 audit（绝不向 R2 删 audit）！
        lg_b = Path(self.tmp.name) / "v23-add-impl-audit.json"
        d_b_save = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        d_b_save.client = mock.MagicMock()
        d_b_save._cleanup_state_path = lg_b
        d_b_save._lock = __import__("threading").Lock()
        d_b_save._add_persisted_pending_target("swm_v23_b", "mb", {"driver": "paseo", "driver_session_id": "s_add_2", "repo_root": str(repo_r2), "branch_name": "swarm/v23/old"})
        d_b_save._add_persisted_pending_target("swm_v23_b", "mb", {"driver": "paseo", "driver_session_id": "s_add_2", "branch_name": "swarm/v23/audit"})
        d_b_load = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        d_b_load.client = mock.MagicMock()
        d_b_load.client.node_id = "dev-laptop"
        d_b_load.client.report_task_progress.return_value = {"ok": True}
        d_b_load.client.get_swarm.return_value = {"members": [{"name": "mb", "state": "killed", "active_task_id": "tk_b"}]}
        d_b_load._cleanup_state_path = lg_b
        d_b_load._lock = __import__("threading").Lock()
        d_b_load._active_workers = {}
        d_b_load._active_tasks_by_id = {}
        d_b_load._report_result = mock.MagicMock()
        d_b_load.paseo_driver = mock.MagicMock()
        br_b_calls: list = []
        with mock.patch.object(
            matrix_swarmd.GitWorktreeManager,
            "_run_git",
            side_effect=lambda rp, *ga, **_kw: (br_b_calls.append((str(rp), ga[2])) or subprocess.CompletedProcess(["git", *ga], 0, stdout="", stderr=""))
            if ga[:2] == ("branch", "-D")
            else subprocess.CompletedProcess(["git", *ga], 0, stdout="", stderr=""),
        ):
            d_b_load.execute_task({"task_id": "tk_b", "task_seq": 2, "action": "kill_worker", "swarm_id": "swm_v23_b", "member_name": "mb", "params": {"driver": "paseo", "driver_session_id": None, "repo_root": str(self.repo)}})
        self.assertEqual(set(br_b_calls), {(str(repo_r2), "swarm/v23/old"), (str(self.repo), "swarm/v23/audit")})
        self.assertEqual(len(br_b_calls), 2)

        # c) 显式空根 ""、缺字段、cwd_invalid 分别经 _add 逐条登记（有 ID 与无 ID 两组），读回均为 3 条！
        lg_c = Path(self.tmp.name) / "v23-add-3slots.json"
        d_c_3 = matrix_swarmd.MatrixSwarmDaemon.__new__(matrix_swarmd.MatrixSwarmDaemon)
        d_c_3.client = mock.MagicMock()
        d_c_3._cleanup_state_path = lg_c
        d_c_3._lock = __import__("threading").Lock()
        for it_with_id in (
            {"driver": "cli", "driver_session_id": "sid3", "repo_root": "", "worktree_path": "/tmp/sc1"},
            {"driver": "cli", "driver_session_id": "sid3", "worktree_path": "/tmp/sc1"},
            {"driver": "cli", "driver_session_id": "sid3", "cwd_invalid": True, "worktree_path": "/tmp/sc1"},
        ):
            d_c_3._add_persisted_pending_target("swm_v23_3id", "m3", it_with_id)
        for it_no_id in (
            {"driver": "cli", "driver_session_id": "", "repo_root": "", "branch_name": "swarm/v23/b3"},
            {"driver": "cli", "driver_session_id": "", "branch_name": "swarm/v23/b3"},
            {"driver": "cli", "driver_session_id": "", "cwd_invalid": True, "branch_name": "swarm/v23/b3"},
        ):
            d_c_3._add_persisted_pending_target("swm_v23_3noid", "m3", it_no_id)
        self.assertEqual(len(d_c_3._get_persisted_pending_list("swm_v23_3id", "m3")), 3)
        self.assertEqual(len(d_c_3._get_persisted_pending_list("swm_v23_3noid", "m3")), 3)


if __name__ == "__main__":
    unittest.main()
