"""Paseo 本地代理三层注入、AGENT_CREATE_FAILED 短退避重试/CLI 降级与按档位活跃续命超时回归测试。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SDK_DIR = REPO_ROOT / "matrix_swarm" / "sdk"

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


class TestPaseoProxyRetryFallbackAndAdaptiveTimeouts(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_live_loopback_proxy_injection_and_dead_port_cleanup(self) -> None:
        fake_home = self.base / "home_proxy"
        fake_home.mkdir(parents=True)
        (fake_home / ".codex").mkdir(parents=True)
        (fake_home / ".codex" / "auth.json").write_text('{"OPENAI_API_KEY":"sk-test"}', encoding="utf-8")

        paseo_cfg = fake_home / ".local" / "share" / "MatrixAIHub" / "paseo" / "home" / "config.json"
        paseo_cfg.parent.mkdir(parents=True)
        paseo_cfg.write_text(json.dumps({"daemon": {"listen": "/tmp/p.sock"}}), encoding="utf-8")

        paseo_unit = fake_home / ".config" / "systemd" / "user" / "matrix-paseo.service"
        paseo_unit.parent.mkdir(parents=True)
        paseo_unit.write_text("[Service]\nExecStart=/bin/true\n", encoding="utf-8")

        from matrix_swarm import mcp_wire as setup_mod

        repo_dir = self.base / "repo_p"
        repo_dir.mkdir()
        _git(repo_dir, "init")

        # 启动真实本机回环监听模拟活跃本地代理
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]
        proxy_url = f"http://127.0.0.1:{port}"
        (fake_home / ".bashrc").write_text(f'export HTTP_PROXY="{proxy_url}"\n', encoding="utf-8")

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy")
        }
        try:
            with mock.patch("pathlib.Path.home", return_value=fake_home), \
                 mock.patch.dict(os.environ, clean_env, clear=True):
                res_env, has_live, had_dead = matrix_swarm.resolve_live_proxy_env(
                    {"MATRIX_HUB_URL": "https://hub.team.internal:8443"}
                )
                self.assertTrue(has_live)
                self.assertFalse(had_dead)
                self.assertEqual(res_env["HTTP_PROXY"], proxy_url)
                self.assertEqual(res_env["HTTPS_PROXY"], proxy_url)
                self.assertIn("hub.team.internal", res_env["NO_PROXY"])
                self.assertNotIn("swarm.example.com", res_env["NO_PROXY"])

                rep = setup_mod.configure_node_mcp(
                    python_exe=sys.executable,
                    swarm_script=SDK_DIR / "matrix_swarm.py",
                    skill_src=REPO_ROOT / "matrix_swarm" / "skills" / "matrix-swarm" / "SKILL.md",
                )
                self.assertTrue(rep.get("paseo_proxy_configured"))

                cfg_data = json.loads(paseo_cfg.read_text(encoding="utf-8"))
                provs = cfg_data["agents"]["providers"]
                for pname in ("antigravity", "claude", "codex"):
                    self.assertEqual(provs[pname]["env"]["HTTP_PROXY"], proxy_url)
                    self.assertEqual(provs[pname]["env"]["HTTPS_PROXY"], proxy_url)
                self.assertEqual(provs["antigravity"]["env"]["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"], "1")

                if sys.platform.startswith("linux"):
                    dropin = fake_home / ".config" / "systemd" / "user" / "matrix-paseo.service.d" / "10-matrix-proxy.conf"
                    self.assertTrue(dropin.is_file())
                    dropin_txt = dropin.read_text(encoding="utf-8")
                    self.assertIn(f'Environment="HTTP_PROXY={proxy_url}"', dropin_txt)
                    self.assertIn(f'Environment="HTTPS_PROXY={proxy_url}"', dropin_txt)

                drv = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", {})
                agy_cmd = drv.build_spawn_cmd(
                    "swm_p1",
                    {
                        "member_name": "spec-auditor",
                        "role": "verifier",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "repo_root": str(repo_dir),
                        "workspace_mode": "inherit",
                    },
                    "Audit spec",
                )
                self.assertIn("AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1", agy_cmd)
                self.assertIn(f"HTTP_PROXY={proxy_url}", agy_cmd)
                self.assertIn(f"HTTPS_PROXY={proxy_url}", agy_cmd)
        finally:
            srv.close()

        # 代理端口关闭后：自动识别死端口，Paseo spawn 显式置空覆盖旧环境，setup-swarm-node 清理失效配置
        with mock.patch("pathlib.Path.home", return_value=fake_home), \
             mock.patch.dict(os.environ, clean_env, clear=True):
            res_dead, has_live2, had_dead2 = matrix_swarm.resolve_live_proxy_env({"HTTP_PROXY": proxy_url})
            self.assertFalse(has_live2)
            self.assertTrue(had_dead2)
            self.assertNotIn("HTTP_PROXY", res_dead)

            drv_stale = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", {"HTTP_PROXY": proxy_url})
            cmd_offline = drv_stale.build_spawn_cmd(
                "swm_p1",
                {
                    "member_name": "spec-auditor",
                    "role": "verifier",
                    "provider_model": "antigravity/gemini-4-neon-xhigh",
                    "repo_root": str(repo_dir),
                    "workspace_mode": "inherit",
                },
                "Audit spec",
            )
            self.assertIn("HTTP_PROXY=", cmd_offline)
            self.assertIn("HTTPS_PROXY=", cmd_offline)

            rep2 = setup_mod.configure_node_mcp(
                python_exe=sys.executable,
                swarm_script=SDK_DIR / "matrix_swarm.py",
                skill_src=REPO_ROOT / "scripts" / "skills" / "matrix-swarm" / "SKILL.md",
            )
            self.assertFalse(rep2.get("paseo_proxy_configured"))
            cfg_after = json.loads(paseo_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("HTTP_PROXY", cfg_after["agents"]["providers"]["antigravity"]["env"])
            if sys.platform.startswith("linux"):
                dropin = fake_home / ".config" / "systemd" / "user" / "matrix-paseo.service.d" / "10-matrix-proxy.conf"
                self.assertFalse(dropin.exists())

    def test_paseo_spawn_retries_acp_model_config_error_and_reuses_provisioned_worktree(self) -> None:
        repo = self.base / "wt_retry_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "README.md").write_text("init\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "init")

        paseo_wt_dir = self.base / "paseo_worktrees" / matrix_swarmd.compute_paseo_worktree_slug("swm_retry", "author1")
        paseo_wt_dir.parent.mkdir(parents=True)
        branch_name = "swarm/swm_retry/author1"
        seen_paseo_cmds: list[list[str]] = []
        orig_run = subprocess.run

        def _selective_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                seen_paseo_cmds.append(list(cmd))
                if len(seen_paseo_cmds) == 1:
                    # 模拟首轮 Paseo 已在 workspace_ready 创建好 Git Worktree，随后在 agent 阶段因 ACP model config 失败
                    _git(repo, "worktree", "add", "-b", branch_name, str(paseo_wt_dir), "HEAD")
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout="",
                        stderr="Error: AGENT_CREATE_FAILED: ACP session does not expose model configuration",
                    )
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"type": "single", "data": {"Id": "p_retry_ok_2", "Cwd": str(paseo_wt_dir)}}),
                    stderr="",
                )
            return orig_run(cmd, *args, **kwargs)

        drv = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", {})
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_selective_run):
            res = drv.spawn(
                "swm_retry",
                {
                    "member_name": "author1",
                    "role": "author",
                    "provider_model": "antigravity/gemini-4-neon-xhigh",
                    "repo_root": str(repo),
                    "workspace_mode": "worktree",
                    "branch_name": branch_name,
                    "_paseo_spawn_retry_backoff_sec": 0.01,
                },
                "Implement slice",
                resolved_cwd=str(repo),
            )

        self.assertEqual(res["driver_session_id"], "p_retry_ok_2")
        self.assertEqual(res["worktree_path"], str(paseo_wt_dir))
        self.assertEqual(len(seen_paseo_cmds), 2)
        self.assertIn("--new-workspace", seen_paseo_cmds[0])
        # 次轮重试必须直接复用首轮已建好的 worktree，不再重复传 --new-workspace / --new-branch 触发分支冲突
        self.assertNotIn("--new-workspace", seen_paseo_cmds[1])
        cwd_idx = seen_paseo_cmds[1].index("--cwd")
        self.assertEqual(seen_paseo_cmds[1][cwd_idx + 1], str(paseo_wt_dir))

        # 配额耗尽与认证错误严禁盲目重试
        quota_calls = []

        def _quota_run(cmd, *args, **kwargs):
            quota_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: 429 Too Many Requests - quota_exceeded")

        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_quota_run):
            with self.assertRaises(RuntimeError):
                drv.spawn(
                    "swm_q",
                    {
                        "member_name": "v1",
                        "role": "verifier",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "repo_root": str(repo),
                        "workspace_mode": "inherit",
                        "_paseo_spawn_retry_backoff_sec": 0.01,
                    },
                    "Check",
                    resolved_cwd=str(repo),
                )
        self.assertEqual(len(quota_calls), 1)

    def test_daemon_falls_back_to_cli_when_paseo_create_fails_and_cleans_orphan_worktree_on_kill(self) -> None:
        repo = self.base / "fb_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")

        # 1) Paseo 连续报 AGENT_CREATE_FAILED（且已预建 worktree）-> 自动平滑降级到 DirectCliWorkerDriver 完成本轮任务
        paseo_prov_wt = self.base / "paseo_fb_worktrees" / matrix_swarmd.compute_paseo_worktree_slug("swm_fb", "spec_author")
        paseo_prov_wt.parent.mkdir(parents=True)
        fb_branch = "swarm/swm_fb/spec_author"

        fake_client = mock.MagicMock()
        fake_client.node_id = "dev-laptop"
        fake_client.report_task_progress.return_value = {"ok": True}
        fake_client.read_board.return_value = {"head": 1, "messages": []}
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "spec_author", "state": "working", "active_task_id": "tsk_fb_1"}],
        }

        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/bin/paseo", {})):
            daemon = matrix_swarmd.MatrixSwarmDaemon(fake_client)
        daemon._cleanup_state_path = self.base / "cleanup_fb.json"
        daemon._report_result = mock.MagicMock()

        def _failing_paseo_spawn(*_a, **_kw):
            if not paseo_prov_wt.exists():
                _git(repo, "worktree", "add", "-b", fb_branch, str(paseo_prov_wt), "HEAD")
            raise RuntimeError("AGENT_CREATE_FAILED: ACP session does not expose model configuration")

        daemon.paseo_driver = mock.MagicMock()
        daemon.paseo_driver.spawn.side_effect = _failing_paseo_spawn

        cli_called_cwds: list[str] = []

        def _fake_cli_turn(**kwargs):
            cli_called_cwds.append(str(kwargs["cwd"]))
            (Path(kwargs["cwd"]) / "app.py").write_text("x = 2\n", encoding="utf-8")
            return {
                "returncode": 0,
                "family": "gemini",
                "driver_session_id": "agy_cli_fb_sess_1",
                "summary": "[done] completed via CLI fallback",
                "raw_output": "ok",
                "quota_exhausted": False,
                "log_tail": ["ok"],
            }

        with mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", side_effect=_fake_cli_turn):
            daemon.execute_task(
                {
                    "task_id": "tsk_fb_1",
                    "task_seq": 1,
                    "swarm_id": "swm_fb",
                    "member_name": "spec_author",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "spec_author",
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["app.py"],
                        "repo_root": str(repo),
                        "base_commit": base_sha,
                        "branch_name": fb_branch,
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "Update app.py",
                    },
                }
            )

        self.assertEqual(cli_called_cwds, [str(paseo_prov_wt)])
        rep_fb = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_fb["status"], "succeeded")
        self.assertEqual(rep_fb["driver"], "cli")
        self.assertEqual(rep_fb["driver_session_id"], "agy_cli_fb_sess_1")
        self.assertEqual(rep_fb["worktree_path"], str(paseo_prov_wt))

        # 2) 若 Paseo 创建失败且本机无可用 CLI（无法降级），预建的孤儿 Worktree 与分支必须被登记入待清账本并由后续 kill_worker 彻底回收
        orphan_wt = self.base / "paseo_orphan_worktrees" / matrix_swarmd.compute_paseo_worktree_slug("swm_fb", "orphan_author")
        orphan_wt.parent.mkdir(parents=True)
        orphan_br = "swarm/swm_fb/orphan_author"

        def _failing_orphan_spawn(*_a, **_kw):
            if not orphan_wt.exists():
                _git(repo, "worktree", "add", "-b", orphan_br, str(orphan_wt), "HEAD")
            raise RuntimeError("AGENT_CREATE_FAILED: ACP session does not expose model configuration")

        daemon.paseo_driver.spawn.side_effect = _failing_orphan_spawn
        daemon._report_result.reset_mock()
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "orphan_author", "state": "working", "active_task_id": "tsk_orp_1"}],
        }
        with mock.patch("matrix_swarmd.find_cli_binary", return_value=None):
            daemon.execute_task(
                {
                    "task_id": "tsk_orp_1",
                    "task_seq": 1,
                    "swarm_id": "swm_fb",
                    "member_name": "orphan_author",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "orphan_author",
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["app.py"],
                        "repo_root": str(repo),
                        "base_commit": base_sha,
                        "branch_name": orphan_br,
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "Orphan test",
                    },
                }
            )
        rep_orp = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_orp["status"], "failed")
        self.assertTrue(orphan_wt.is_dir())
        self.assertTrue(
            any(
                pt.get("worktree_path") == str(orphan_wt) and pt.get("branch_name") == orphan_br
                for pt in (rep_orp.get("data", {}).get("pending_cleanup_targets") or [])
            )
        )

        # 执行 kill_worker 必须彻底移除该孤儿 Worktree 与分支
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo)},
            "members": [{"name": "orphan_author", "state": "killed", "active_task_id": "tsk_orp_kill"}],
        }
        daemon._report_result.reset_mock()
        daemon.execute_task(
            {
                "task_id": "tsk_orp_kill",
                "task_seq": 2,
                "swarm_id": "swm_fb",
                "member_name": "orphan_author",
                "action": "kill_worker",
                "params": {
                    "driver": "paseo",
                    "repo_root": str(repo),
                    "pending_cleanup_targets": rep_orp["data"]["pending_cleanup_targets"],
                },
            }
        )
        self.assertEqual(daemon._report_result.call_args.kwargs["status"], "succeeded")
        self.assertFalse(orphan_wt.exists())
        self.assertFalse(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), orphan_br))

    def test_tier_aware_timeouts_and_activity_driven_idle_extension(self) -> None:
        # 1. 验证按模型推理挡位、环境变量与任务参数的分层超时计算
        self.assertEqual(
            matrix_swarmd.resolve_worker_turn_timeouts("antigravity/gemini-4-neon-xhigh", base_env={}),
            (2700.0, 900.0),
        )
        self.assertEqual(
            matrix_swarmd.resolve_worker_turn_timeouts("codex/gpt-6.3-astra@max", base_env={}),
            (2700.0, 900.0),
        )
        self.assertEqual(
            matrix_swarmd.resolve_worker_turn_timeouts("antigravity/gemini-4-carbon-high", base_env={}),
            (1800.0, 900.0),
        )
        self.assertEqual(
            matrix_swarmd.resolve_worker_turn_timeouts("antigravity/gemini-4-carbon@medium", base_env={}),
            (1200.0, 600.0),
        )
        self.assertEqual(
            matrix_swarmd.resolve_worker_turn_timeouts(
                "antigravity/gemini-4-neon-xhigh",
                params={"timeout_sec": 3600, "idle_timeout_sec": 1200},
                base_env={},
            ),
            (3600.0, 1200.0),
        )
        self.assertEqual(
            matrix_swarmd.resolve_worker_turn_timeouts(
                "antigravity/gemini-4-neon-xhigh",
                base_env={"MATRIX_SWARM_TURN_TIMEOUT_SEC": "2100", "MATRIX_SWARM_TURN_IDLE_TIMEOUT_SEC": "450"},
            ),
            (2100.0, 450.0),
        )

        # 2. 真实子进程测试 A：复现 #169 agy --output-format json 全程缓冲 stdout，但持续向 brain/transcript.jsonl 落盘推进
        #    总运行 ~0.55s > 2x idle_timeout (0.24s)，因为持续有文件活动续命，绝不能被腰斩强杀！
        brain_dir = self.base / "agy_brain" / "conv_active"
        brain_dir.mkdir(parents=True)
        transcript_path = brain_dir / "transcript.jsonl"
        fake_agy_active = self.base / "fake_agy_active.py"
        fake_agy_active.write_text(
            f"#!/usr/bin/env python3\n"
            f"import json, pathlib, time\n"
            f"tp = pathlib.Path({str(transcript_path)!r})\n"
            f"for step in range(6):\n"
            f"    time.sleep(0.09)\n"
            f"    tp.write_text(f'step={{step}}\\n', encoding='utf-8')\n"
            f"print(json.dumps({{'session_id': 'agy_72_steps_ok', 'response': '[done] 72 steps audited'}}))\n",
            encoding="utf-8",
        )
        fake_agy_active.chmod(0o755)

        popens_seen = []
        popens_exited = []
        with mock.patch("matrix_swarmd.find_cli_binary", return_value=str(fake_agy_active)):
            res_ok = matrix_swarmd.DirectCliWorkerDriver.run_turn(
                swarm_id="swm_act_ok",
                member_name="spec-auditor-v2",
                provider_model="antigravity/gemini-4-neon-xhigh",
                cwd=str(self.base),
                prompt="Audit docx",
                role="verifier",
                timeout_sec=2.5,
                idle_timeout_sec=0.24,
                launch_lock=threading.Lock(),
                on_popen=lambda p: popens_seen.append(p),
                on_popen_exit=lambda p: popens_exited.append(p),
                activity_watch_paths=[str(brain_dir)],
                activity_poll_interval_sec=0.05,
            )
        self.assertEqual(res_ok["returncode"], 0)
        self.assertEqual(res_ok["driver_session_id"], "agy_72_steps_ok")
        self.assertEqual(res_ok["summary"], "[done] 72 steps audited")
        self.assertEqual(len(popens_seen), 1)
        self.assertEqual(len(popens_exited), 1)

        # 3. 真实子进程测试 B：无任何 stdout/stderr 且无任何文件活动更新的真正僵死子进程，必须在 idle_timeout_sec 到期时快速强杀，不等满长墙钟！
        idle_dir = self.base / "agy_brain_stalled"
        idle_dir.mkdir(parents=True)
        fake_agy_stalled = self.base / "fake_agy_stalled.py"
        fake_agy_stalled.write_text(
            "#!/usr/bin/env python3\nimport time\ntime.sleep(5.0)\n",
            encoding="utf-8",
        )
        fake_agy_stalled.chmod(0o755)

        stalled_exited = []
        t0 = time.monotonic()
        with mock.patch("matrix_swarmd.find_cli_binary", return_value=str(fake_agy_stalled)):
            with self.assertRaises(matrix_swarmd.SafeWorkerError) as err_ctx:
                matrix_swarmd.DirectCliWorkerDriver.run_turn(
                    swarm_id="swm_act_stall",
                    member_name="stalled-worker",
                    provider_model="antigravity/gemini-4-neon-xhigh",
                    cwd=str(idle_dir),
                    prompt="Hang",
                    role="verifier",
                    timeout_sec=4.0,
                    idle_timeout_sec=0.22,
                    launch_lock=threading.Lock(),
                    on_popen_exit=lambda p: stalled_exited.append(p),
                    activity_watch_paths=[str(idle_dir)],
                    activity_poll_interval_sec=0.05,
                )
        elapsed = time.monotonic() - t0
        self.assertIn("timed out", err_ctx.exception.safe_message)
        self.assertLess(elapsed, 1.5)
        self.assertEqual(len(stalled_exited), 1)

    def test_preexisting_human_worktree_never_adopted_or_deleted_and_query_never_prunes(self) -> None:
        """#185-1: 预置既有人工工作树/分支时，查询函数不执行 git worktree prune，重试与 CLI 降级均不进入旧目录，kill_worker 绝不误删。"""
        repo = self.base / "human_wt_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "main.py").write_text("v = 1\n", encoding="utf-8")
        _git(repo, "add", "main.py")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")

        # 1) 验证 find_registered_branch_worktree 即使遇到已删除目录也是 100% 纯只读（绝不调用 git worktree prune）
        gone_wt = self.base / "gone_wt_dir"
        _git(repo, "worktree", "add", "-b", "feat/gone-check", str(gone_wt), "HEAD")
        subprocess.run(["rm", "-rf", str(gone_wt)], check=True)
        git_cmds_seen: list[list[str]] = []
        orig_run_git = matrix_swarmd.GitWorktreeManager._run_git

        def _spy_run_git(cwd_arg: str, *g_args: str, **g_kw):
            git_cmds_seen.append(list(g_args))
            return orig_run_git(cwd_arg, *g_args, **g_kw)

        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_spy_run_git):
            found_gone = matrix_swarmd.GitWorktreeManager.find_registered_branch_worktree(str(repo), "feat/gone-check")
        self.assertIsNone(found_gone)
        self.assertFalse(any("prune" in c for c in git_cmds_seen), f"Unexpected prune in {git_cmds_seen}")
        _git(repo, "worktree", "prune")

        # 2) 预置人工工作树绑定目标分支：无论首轮报 WORKSPACE_CREATE_FAILED 还是报瞬态 ACP 错误，二次重试、CLI 降级与后续 kill 均不得触碰该人工工作树
        human_branch = "swarm/swm_h1/author_h"
        human_wt = self.base / "human_existing_wt"
        _git(repo, "worktree", "add", "-b", human_branch, str(human_wt), "HEAD")
        (human_wt / "human_uncommitted.txt").write_text("do not touch\n", encoding="utf-8")

        fake_client = mock.MagicMock()
        fake_client.node_id = "dev-laptop"
        fake_client.report_task_progress.return_value = {"ok": True}
        fake_client.read_board.return_value = {"head": 1, "messages": []}
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "author_h", "state": "working", "active_task_id": "tsk_h1"}],
        }

        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            daemon = matrix_swarmd.MatrixSwarmDaemon(fake_client)
        daemon._cleanup_state_path = self.base / "cleanup_h1.json"
        daemon._report_result = mock.MagicMock()

        paseo_cmds_a: list[list[str]] = []
        orig_sub_run = subprocess.run

        def _paseo_ws_conflict(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                paseo_cmds_a.append(list(cmd))
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="Error: WORKSPACE_CREATE_FAILED: branch already exists",
                )
            return orig_sub_run(cmd, *a, **kw)

        cli_spy = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_paseo_ws_conflict), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy):
            daemon.execute_task(
                {
                    "task_id": "tsk_h1",
                    "task_seq": 1,
                    "swarm_id": "swm_h1",
                    "member_name": "author_h",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "author_h",
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["main.py"],
                        "repo_root": str(repo),
                        "base_commit": base_sha,
                        "branch_name": human_branch,
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "Test conflict",
                        "_paseo_spawn_retry_backoff_sec": 0.01,
                    },
                }
            )
        self.assertEqual(len(paseo_cmds_a), 0)
        cli_spy.assert_not_called()
        rep_h1 = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_h1["status"], "failed")
        self.assertEqual(rep_h1.get("data", {}).get("pending_cleanup_targets") or [], [])

        # 再测 ACP 瞬态失败场景：二次 Paseo 重试不得把 --cwd 指向 human_wt，CLI 降级也不得触发
        paseo_cmds_b: list[list[str]] = []

        def _paseo_acp_fail_on_preexisting(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                paseo_cmds_b.append(list(cmd))
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="Error: AGENT_CREATE_FAILED: ACP session does not expose model configuration",
                )
            return orig_sub_run(cmd, *a, **kw)

        daemon._report_result.reset_mock()
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "author_h", "state": "working", "active_task_id": "tsk_h2"}],
        }
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_paseo_acp_fail_on_preexisting), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy):
            daemon.execute_task(
                {
                    "task_id": "tsk_h2",
                    "task_seq": 2,
                    "swarm_id": "swm_h1",
                    "member_name": "author_h",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "author_h",
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["main.py"],
                        "repo_root": str(repo),
                        "base_commit": base_sha,
                        "branch_name": human_branch,
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "Test acp fail with human wt",
                        "_paseo_spawn_retry_backoff_sec": 0.01,
                    },
                }
            )
        self.assertEqual(len(paseo_cmds_b), 0)
        cli_spy.assert_not_called()
        rep_h2 = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_h2["status"], "failed")
        self.assertEqual(rep_h2.get("data", {}).get("pending_cleanup_targets") or [], [])

        # 执行 kill_worker：人工工作树与人工分支必须完好无损
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo)},
            "members": [{"name": "author_h", "state": "killed", "active_task_id": "tsk_h_kill"}],
        }
        daemon.execute_task(
            {
                "task_id": "tsk_h_kill",
                "task_seq": 3,
                "swarm_id": "swm_h1",
                "member_name": "author_h",
                "action": "kill_worker",
                "params": {"driver": "paseo", "repo_root": str(repo)},
            }
        )
        self.assertTrue(human_wt.is_dir())
        self.assertTrue((human_wt / "human_uncommitted.txt").is_file())
        self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), human_branch))

    def test_spawn_inspect_timeout_and_unknown_outcome_never_duplicate_sessions_or_fallback_cli(self) -> None:
        """#185-2: run 返回 ID 但缺 cwd 且 inspect 超时时仅创建 1 个会话且登记账本、不跑 CLI；run 超时或 REQUEST_OUTCOME_UNKNOWN 先 ls 对账，未确认结果绝不走 2+1。"""
        repo = self.base / "dup_guard_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")

        fake_client = mock.MagicMock()
        fake_client.node_id = "dev-laptop"
        fake_client.report_task_progress.return_value = {"ok": True}
        fake_client.read_board.return_value = {"head": 1, "messages": []}

        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            daemon = matrix_swarmd.MatrixSwarmDaemon(fake_client)
        daemon._cleanup_state_path = self.base / "cleanup_dup.json"
        daemon._report_result = mock.MagicMock()
        orig_sub_run = subprocess.run

        # 场景 A：paseo run 返回 ID 但缺 Cwd，inspect 全部超时（且模拟 delete 也失败以验证 ID 持久保留在待清账本中）
        run_calls_a = 0
        inspect_calls_a = 0

        def _mock_paseo_inspect_timeout(cmd, *a, **kw):
            nonlocal run_calls_a, inspect_calls_a
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                sub = cmd[1]
                if sub == "run":
                    run_calls_a += 1
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"type": "single", "data": {"Id": f"p_created_{run_calls_a}"}}),
                        stderr="",
                    )
                if sub == "inspect":
                    inspect_calls_a += 1
                    raise subprocess.TimeoutExpired(cmd, 10.0)
                if sub == "delete":
                    raise subprocess.TimeoutExpired(cmd, 25.0)
            return orig_sub_run(cmd, *a, **kw)

        cli_spy = mock.MagicMock()
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "v_insp", "state": "working", "active_task_id": "tsk_insp_1"}],
        }
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_mock_paseo_inspect_timeout), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy):
            daemon.execute_task(
                {
                    "task_id": "tsk_insp_1",
                    "task_seq": 1,
                    "swarm_id": "swm_dup",
                    "member_name": "v_insp",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "v_insp",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "Audit",
                        "_paseo_spawn_retry_backoff_sec": 0.01,
                    },
                }
            )
        self.assertEqual(run_calls_a, 1)
        self.assertGreaterEqual(inspect_calls_a, 2)
        cli_spy.assert_not_called()
        rep_a = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_a["status"], "failed")
        pts_a = rep_a.get("data", {}).get("pending_cleanup_targets") or []
        self.assertTrue(any(pt.get("driver_session_id") == "p_created_1" for pt in pts_a))

        # 场景 B：paseo run 超时及 REQUEST_OUTCOME_UNKNOWN 且 ls 未确认会话 -> 严禁走 2+1
        for mode_idx, fail_mode in enumerate(("timeout", "outcome_unknown"), start=1):
            run_calls_b = 0
            ls_calls_b = 0

            def _mock_unknown(cmd, *a, _fm=fail_mode, **kw):
                nonlocal run_calls_b, ls_calls_b
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    if cmd[1] == "run":
                        run_calls_b += 1
                        if _fm == "timeout":
                            raise subprocess.TimeoutExpired(cmd, 60.0)
                        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: REQUEST_OUTCOME_UNKNOWN")
                    if cmd[1] == "ls":
                        ls_calls_b += 1
                        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            daemon._report_result.reset_mock()
            t_id = f"tsk_unk_{mode_idx}"
            m_nm = f"v_unk_{mode_idx}"
            fake_client.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": base_sha},
                "members": [{"name": m_nm, "state": "working", "active_task_id": t_id}],
            }
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_mock_unknown), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
                 mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy):
                daemon.execute_task(
                    {
                        "task_id": t_id,
                        "task_seq": 1,
                        "swarm_id": "swm_dup",
                        "member_name": m_nm,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": m_nm,
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(repo),
                            "driver": "paseo",
                            "provider_model": "antigravity/gemini-4-neon-xhigh",
                            "brief": "Audit unknown",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                        },
                    }
                )
            self.assertEqual(run_calls_b, 1, f"mode={fail_mode} ran paseo run {run_calls_b} times")
            self.assertEqual(ls_calls_b, 1)
            cli_spy.assert_not_called()
            self.assertEqual(daemon._report_result.call_args.kwargs["status"], "failed")

        # 场景 C：paseo run 返回 REQUEST_OUTCOME_UNKNOWN，但 paseo ls --json 凭本次唯一 spawn_nonce 对账发现会话已建好 -> 直接纳管
        run_calls_c = 0
        captured_title_c = ""

        def _mock_reconciled(cmd, *a, **kw):
            nonlocal run_calls_c, captured_title_c
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    run_calls_c += 1
                    t_i = cmd.index("--title")
                    captured_title_c = cmd[t_i + 1]
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: REQUEST_OUTCOME_UNKNOWN")
                if cmd[1] == "ls":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps([{"Id": "p_reconciled_ok", "Title": captured_title_c, "Cwd": str(repo)}]),
                        stderr="",
                    )
                if cmd[1] in ("inspect", "wait"):
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": "p_reconciled_ok", "Cwd": str(repo), "Status": "idle"}),
                        stderr="",
                    )
                if cmd[1] == "logs":
                    return subprocess.CompletedProcess(cmd, 0, stdout="done\n", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        daemon._report_result.reset_mock()
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "v_rec", "state": "working", "active_task_id": "tsk_rec_1"}],
        }
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_mock_reconciled), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy):
            daemon.execute_task(
                {
                    "task_id": "tsk_rec_1",
                    "task_seq": 1,
                    "swarm_id": "swm_dup",
                    "member_name": "v_rec",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "v_rec",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "Audit reconciled",
                        "timeout_sec": 0.4,
                    },
                }
            )
        self.assertEqual(run_calls_c, 1)
        cli_spy.assert_not_called()
        rep_c = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_c["status"], "succeeded")
        self.assertEqual(rep_c["driver_session_id"], "p_reconciled_ok")

    def test_backoff_sleep_rechecks_control_and_hub_generation_under_seat_lock_before_attempt_2(self) -> None:
        """#185-3: 在退避睡眠末端插入本地 stop/kill 或 Hub 远端换代时，恢复后席位锁内验代必须阻止第二次 paseo run 与 CLI 降级。"""
        repo = self.base / "gen_fence_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "f.txt").write_text("1\n", encoding="utf-8")
        _git(repo, "add", "f.txt")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")
        orig_sub_run = subprocess.run

        # 1) 真实双线程：首轮失败进入最后一段退避睡眠时并发执行 stop_worker，绝不能发起第二次 paseo run
        fake_client = mock.MagicMock()
        fake_client.node_id = "dev-laptop"
        fake_client.report_task_progress.return_value = {"ok": True}
        fake_client.read_board.return_value = {"head": 1, "messages": []}
        hub_member_state = {"name": "v_race", "state": "working", "active_task_id": "tsk_sp_1", "task_epoch": 1}
        fake_client.get_swarm.side_effect = lambda *_a, **_kw: {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [dict(hub_member_state)],
        }

        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            daemon = matrix_swarmd.MatrixSwarmDaemon(fake_client)
        daemon._cleanup_state_path = self.base / "cleanup_race.json"
        daemon._report_result = mock.MagicMock()

        attempt1_failed_ev = threading.Event()
        run_calls_race = 0

        def _mock_race_run(cmd, *a, **kw):
            nonlocal run_calls_race
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                run_calls_race += 1
                attempt1_failed_ev.set()
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="Error: AGENT_CREATE_FAILED: ACP session does not expose model configuration",
                )
            return orig_sub_run(cmd, *a, **kw)

        cli_spy = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_mock_race_run), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy):
            t_spawn = threading.Thread(
                target=daemon.execute_task,
                args=(
                    {
                        "task_id": "tsk_sp_1",
                        "task_seq": 1,
                        "swarm_id": "swm_race",
                        "member_name": "v_race",
                        "action": "spawn_worker",
                        "params": {
                            "member_name": "v_race",
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(repo),
                            "driver": "paseo",
                            "provider_model": "antigravity/gemini-4-neon-xhigh",
                            "brief": "Race test",
                            "_paseo_spawn_retry_backoff_sec": 0.18,
                        },
                    },
                ),
            )
            t_spawn.start()
            self.assertTrue(attempt1_failed_ev.wait(timeout=3.0))
            # 等到最后一段退避 sleep 区间再注入 stop_worker
            time.sleep(0.14)
            hub_member_state.update({"state": "stopped", "active_task_id": "tsk_stop_2", "task_epoch": 2})
            t_stop = threading.Thread(
                target=daemon.execute_task,
                args=(
                    {
                        "task_id": "tsk_stop_2",
                        "task_seq": 2,
                        "swarm_id": "swm_race",
                        "member_name": "v_race",
                        "action": "stop_worker",
                        "params": {"driver": "paseo", "repo_root": str(repo)},
                    },
                ),
            )
            t_stop.start()
            t_spawn.join(timeout=5.0)
            t_stop.join(timeout=5.0)

        self.assertEqual(run_calls_race, 1)
        cli_spy.assert_not_called()

        # 2) Hub 已远端换代但本地控制任务尚未被轮询领取：次轮启动前席位锁内向 Hub 验代亦必须阻断第二次 paseo run
        run_calls_hub_gen = 0
        hub_gen_state = {"name": "v_hubgen", "state": "working", "active_task_id": "tsk_hg_1", "task_epoch": 1}
        fake_client.get_swarm.side_effect = lambda *_a, **_kw: {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [dict(hub_gen_state)],
        }

        def _mock_hub_gen_flip(cmd, *a, **kw):
            nonlocal run_calls_hub_gen
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                run_calls_hub_gen += 1
                # 首轮失败后模拟 Hub 已被新任务换代，但本地尚未收到 stop/kill 任务
                hub_gen_state.update({"active_task_id": "tsk_hg_2", "task_epoch": 2})
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="Error: AGENT_CREATE_FAILED: FetchAvailableModels i/o timeout",
                )
            return orig_sub_run(cmd, *a, **kw)

        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_mock_hub_gen_flip), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy):
            daemon.execute_task(
                {
                    "task_id": "tsk_hg_1",
                    "task_seq": 1,
                    "swarm_id": "swm_race",
                    "member_name": "v_hubgen",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "v_hubgen",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "Hub gen flip",
                        "_paseo_spawn_retry_backoff_sec": 0.02,
                    },
                }
            )
        self.assertEqual(run_calls_hub_gen, 1)
        cli_spy.assert_not_called()

    def test_permanent_agent_create_errors_never_retry_or_fallback_to_cli(self) -> None:
        """#185-4: 带 AGENT_CREATE_FAILED 前缀的 401/403/Directory not found/permission denied/policy violation 一律不重试且不降级 CLI。"""
        permanent_samples = [
            "Error: AGENT_CREATE_FAILED: 401 Unauthorized",
            "Error: AGENT_CREATE_FAILED: Directory not found: /nonexistent",
            "Error: AGENT_CREATE_FAILED: 403 Forbidden",
            "Error: AGENT_CREATE_FAILED: permission denied",
            "Error: AGENT_CREATE_FAILED: safety policy violation",
            "Error: WORKSPACE_CREATE_FAILED: branch already exists",
            "Error: REQUEST_OUTCOME_UNKNOWN",
        ]
        for perm_err in permanent_samples:
            self.assertFalse(
                matrix_swarmd.is_retryable_paseo_create_error(perm_err),
                f"Permanent error wrongly marked retryable: {perm_err}",
            )

        transient_samples = [
            "Error: AGENT_CREATE_FAILED: ACP session does not expose model configuration",
            "Error: AGENT_CREATE_FAILED: FetchAvailableModels failed: i/o timeout",
            "Error: AGENT_CREATE_FAILED: loadCodeAssist: 503 Service Unavailable",
        ]
        for trans_err in transient_samples:
            self.assertTrue(
                matrix_swarmd.is_retryable_paseo_create_error(trans_err),
                f"Transient error not marked retryable: {trans_err}",
            )

        repo = self.base / "perm_err_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "x.txt").write_text("x\n", encoding="utf-8")
        _git(repo, "add", "x.txt")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")

        fake_client = mock.MagicMock()
        fake_client.node_id = "dev-laptop"
        fake_client.report_task_progress.return_value = {"ok": True}
        fake_client.read_board.return_value = {"head": 1, "messages": []}
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            daemon = matrix_swarmd.MatrixSwarmDaemon(fake_client)
        daemon._cleanup_state_path = self.base / "cleanup_perm.json"
        daemon._report_result = mock.MagicMock()
        orig_sub_run = subprocess.run
        cli_spy = mock.MagicMock()

        for idx, perm_msg in enumerate(permanent_samples[:5], start=1):
            paseo_run_cnt = 0

            def _perm_run(cmd, *a, _msg=perm_msg, **kw):
                nonlocal paseo_run_cnt
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                    paseo_run_cnt += 1
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=_msg)
                return orig_sub_run(cmd, *a, **kw)

            tid = f"tsk_perm_{idx}"
            mnm = f"v_perm_{idx}"
            fake_client.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": base_sha},
                "members": [{"name": mnm, "state": "working", "active_task_id": tid}],
            }
            daemon._report_result.reset_mock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_perm_run), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
                 mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy):
                daemon.execute_task(
                    {
                        "task_id": tid,
                        "task_seq": 1,
                        "swarm_id": "swm_perm",
                        "member_name": mnm,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": mnm,
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(repo),
                            "driver": "paseo",
                            "provider_model": "antigravity/gemini-4-neon-xhigh",
                            "brief": "Perm error check",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                        },
                    }
                )
            self.assertEqual(paseo_run_cnt, 1, f"{perm_msg} retried unexpectedly")
            cli_spy.assert_not_called()
            self.assertEqual(daemon._report_result.call_args.kwargs["status"], "failed")

    def test_per_endpoint_proxy_probing_cold_start_dead_marker_and_credential_url_redline(self) -> None:
        """#185-5: 逐端点探活（HTTP 活 + HTTPS 死、shell 反序）、冷启动死代理显式清空、带用户信息外部 URL 绝不进 argv/Provider/drop-in 且重装彻底清理。"""
        fake_home = self.base / "home_proxy_v2"
        fake_home.mkdir(parents=True)
        (fake_home / ".codex").mkdir(parents=True)
        (fake_home / ".codex" / "auth.json").write_text('{"OPENAI_API_KEY":"sk-test"}', encoding="utf-8")

        paseo_cfg = fake_home / ".local" / "share" / "MatrixAIHub" / "paseo" / "home" / "config.json"
        paseo_cfg.parent.mkdir(parents=True)
        paseo_cfg.write_text(
            json.dumps(
                {
                    "agents": {
                        "providers": {
                            "antigravity": {"env": {"HTTP_PROXY": "http://stale-user:secret@proxy.example.com:8080"}},
                            "claude": {"env": {"HTTPS_PROXY": "http://stale-user:secret@proxy.example.com:8080"}},
                            "codex": {"env": {}},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        paseo_unit = fake_home / ".config" / "systemd" / "user" / "matrix-paseo.service"
        paseo_unit.parent.mkdir(parents=True)
        paseo_unit.write_text("[Service]\nExecStart=/bin/true\n", encoding="utf-8")

        from matrix_swarm import mcp_wire as setup_mod

        repo_dir = self.base / "repo_pv2"
        repo_dir.mkdir()
        _git(repo_dir, "init")

        srv_live = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_live.bind(("127.0.0.1", 0))
        srv_live.listen(4)
        live_port = srv_live.getsockname()[1]

        srv_dead = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_dead.bind(("127.0.0.1", 0))
        dead_port = srv_dead.getsockname()[1]
        srv_dead.close()

        live_url = f"http://127.0.0.1:{live_port}"
        dead_url = f"http://127.0.0.1:{dead_port}"
        base_clean = {
            k: v
            for k, v in os.environ.items()
            if k not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy")
        }
        try:
            # 1) HTTP 活 + HTTPS 死：死 HTTPS 地址绝不进入 Provider、drop-in 与 spawn --env，且 spawn 显式下发 HTTPS_PROXY= 清空
            mixed_env = {**base_clean, "HTTP_PROXY": live_url, "HTTPS_PROXY": dead_url}
            with mock.patch("pathlib.Path.home", return_value=fake_home), \
                 mock.patch.dict(os.environ, mixed_env, clear=True):
                rep_mix = setup_mod.configure_node_mcp(
                    python_exe=sys.executable,
                    swarm_script=SDK_DIR / "matrix_swarm.py",
                    skill_src=REPO_ROOT / "matrix_swarm" / "skills" / "matrix-swarm" / "SKILL.md",
                )
                self.assertTrue(rep_mix.get("paseo_proxy_configured"))
                cfg_mix = json.loads(paseo_cfg.read_text(encoding="utf-8"))
                for pname in ("antigravity", "claude", "codex"):
                    penv = cfg_mix["agents"]["providers"][pname]["env"]
                    self.assertEqual(penv.get("HTTP_PROXY"), live_url)
                    self.assertNotIn("HTTPS_PROXY", penv)
                    self.assertNotIn("https_proxy", penv)
                if sys.platform.startswith("linux"):
                    dropin = fake_home / ".config" / "systemd" / "user" / "matrix-paseo.service.d" / "10-matrix-proxy.conf"
                    d_txt = dropin.read_text(encoding="utf-8")
                    self.assertIn(f'Environment="HTTP_PROXY={live_url}"', d_txt)
                    self.assertNotIn(dead_url, d_txt)

                _pbin, penv_mixed = matrix_swarm.discover_paseo_env()
                drv_mix = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", penv_mixed)
                cmd_mix = drv_mix.build_spawn_cmd(
                    "swm_mix",
                    {"member_name": "v1", "role": "verifier", "repo_root": str(repo_dir), "workspace_mode": "inherit"},
                    "Check",
                )
                self.assertIn(f"HTTP_PROXY={live_url}", cmd_mix)
                self.assertNotIn(f"HTTPS_PROXY={dead_url}", cmd_mix)
                self.assertIn("HTTPS_PROXY=", cmd_mix)
                self.assertIn("https_proxy=", cmd_mix)

            # 2) Shell rc 反序（第一项死端口、第二项活端口）：不因首项死端口放弃后续活端口
            (fake_home / ".bashrc").write_text(
                f'export HTTPS_PROXY="{dead_url}"\nexport HTTP_PROXY="{live_url}"\n',
                encoding="utf-8",
            )
            with mock.patch("pathlib.Path.home", return_value=fake_home), \
                 mock.patch.dict(os.environ, base_clean, clear=True):
                res_rc, has_rc_live, had_rc_dead = matrix_swarm.resolve_live_proxy_env({})
                self.assertTrue(has_rc_live)
                self.assertTrue(had_rc_dead)
                self.assertEqual(res_rc.get("HTTP_PROXY"), live_url)
                self.assertNotIn("HTTPS_PROXY", res_rc)

            # 3) 冷启动仅环境变量配置死代理（无 shell rc）：discover_paseo_env 后仍保留失效标记并在 spawn 下发 HTTP_PROXY=
            (fake_home / ".bashrc").unlink()
            dead_only_env = {**base_clean, "HTTP_PROXY": dead_url}
            with mock.patch("pathlib.Path.home", return_value=fake_home), \
                 mock.patch.dict(os.environ, dead_only_env, clear=True):
                _pbin_cold, penv_cold = matrix_swarm.discover_paseo_env()
                drv_cold = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", penv_cold)
                cmd_cold = drv_cold.build_spawn_cmd(
                    "swm_cold",
                    {"member_name": "v1", "role": "verifier", "repo_root": str(repo_dir), "workspace_mode": "inherit"},
                    "Check",
                )
                self.assertIn("HTTP_PROXY=", cmd_cold)
                self.assertIn("HTTPS_PROXY=", cmd_cold)

            # 4) 带用户信息的外部代理 URL：绝不写入 argv、Provider config.json 和 drop-in，且清理旧残留键
            ext_cred_url = "http://alice:super-secret@corp-proxy.example.com:8443"
            cred_env = {**base_clean, "HTTP_PROXY": ext_cred_url, "HTTPS_PROXY": ext_cred_url}
            with mock.patch("pathlib.Path.home", return_value=fake_home), \
                 mock.patch.dict(os.environ, cred_env, clear=True):
                rep_cred = setup_mod.configure_node_mcp(
                    python_exe=sys.executable,
                    swarm_script=SDK_DIR / "matrix_swarm.py",
                    skill_src=REPO_ROOT / "matrix_swarm" / "skills" / "matrix-swarm" / "SKILL.md",
                )
                self.assertFalse(rep_cred.get("paseo_proxy_configured"))
                cfg_cred_raw = paseo_cfg.read_text(encoding="utf-8")
                self.assertNotIn("super-secret", cfg_cred_raw)
                self.assertNotIn("stale-user", cfg_cred_raw)
                self.assertNotIn("corp-proxy.example.com", cfg_cred_raw)
                if sys.platform.startswith("linux"):
                    dropin = fake_home / ".config" / "systemd" / "user" / "matrix-paseo.service.d" / "10-matrix-proxy.conf"
                    self.assertFalse(dropin.exists())

                _pbin_ext, penv_ext = matrix_swarm.discover_paseo_env()
                drv_ext = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", penv_ext)
                cmd_ext = drv_ext.build_spawn_cmd(
                    "swm_ext",
                    {"member_name": "v1", "role": "verifier", "repo_root": str(repo_dir), "workspace_mode": "inherit"},
                    "Check",
                )
                joined_argv = " ".join(cmd_ext)
                self.assertNotIn("super-secret", joined_argv)
                self.assertNotIn("corp-proxy.example.com", joined_argv)
        finally:
            srv_live.close()

    def test_cli_activity_sampler_session_affiliation_and_independent_budget(self) -> None:
        """#185-6: 另一会话日志与共享仓无关文件改动不得为静默进程续命；log 下 400 个旧条目不得饿死持续更新自身 transcript 的活跃任务。"""
        fake_home = self.base / "home_cli_act"
        agy_home = fake_home / ".gemini" / "antigravity-cli"
        log_dir = agy_home / "log"
        brain_dir = agy_home / "brain"
        log_dir.mkdir(parents=True)
        brain_dir.mkdir(parents=True)
        shared_repo = self.base / "shared_inherit_repo"
        shared_repo.mkdir()

        # 在 log/ 预置 400 个旧文件（超过原 360 共享预算）
        old_ts = time.time() - 3600.0
        for i in range(400):
            lf = log_dir / f"old_{i:04d}.log"
            lf.write_text("old\n", encoding="utf-8")
            os.utime(str(lf), (old_ts, old_ts))

        # 1) 静默子进程（sleep 0.65s 后才输出），同时后台线程不断更新另一会话日志、另一 brain 会话及共享仓文件 -> 必须在 idle=0.24s 被杀！
        fake_silent = self.base / "fake_silent_verifier.py"
        fake_silent.write_text(
            "#!/usr/bin/env python3\n"
            "import json, time\n"
            "time.sleep(0.65)\n"
            "print(json.dumps({'session_id': 'should_not_finish', 'response': 'late'}))\n",
            encoding="utf-8",
        )
        fake_silent.chmod(0o755)

        stop_noise = threading.Event()
        other_brain = brain_dir / "conv_other_peer" / ".system_generated" / "logs"
        other_brain.mkdir(parents=True)

        def _background_unrelated_noise() -> None:
            step = 0
            while not stop_noise.is_set():
                step += 1
                (log_dir / "other_peer.log").write_text(f"[swm_other] step={step}\n", encoding="utf-8")
                (other_brain / "transcript.jsonl").write_text(f'{{"swarm":"swm_other","step":{step}}}\n', encoding="utf-8")
                (shared_repo / "unrelated.txt").write_text(f"edit={step}\n", encoding="utf-8")
                time.sleep(0.05)

        noise_thread = threading.Thread(target=_background_unrelated_noise, daemon=True)
        noise_thread.start()
        try:
            t0 = time.monotonic()
            with mock.patch("pathlib.Path.home", return_value=fake_home), \
                 mock.patch.dict(os.environ, {**os.environ, "ANTIGRAVITY_HOME": str(agy_home)}), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value=str(fake_silent)):
                with self.assertRaises(matrix_swarmd.SafeWorkerError):
                    matrix_swarmd.DirectCliWorkerDriver.run_turn(
                        swarm_id="swm_target_mine",
                        member_name="my-verifier",
                        provider_model="antigravity/gemini-4-neon-xhigh",
                        cwd=str(shared_repo),
                        prompt="Audit target specification slice #42",
                        role="verifier",
                        timeout_sec=1.2,
                        idle_timeout_sec=0.24,
                        launch_lock=threading.Lock(),
                        activity_poll_interval_sec=0.05,
                        cwd_is_dedicated_worktree=False,
                    )
            elapsed_silent = time.monotonic() - t0
            self.assertLess(elapsed_silent, 0.55)
        finally:
            stop_noise.set()
            noise_thread.join(timeout=2.0)

        # 2) 即使 log/ 有 400+ 旧文件，持续更新自身归属 brain/<conv>/.system_generated/logs/transcript.jsonl 的 0.55s 任务必须顺利跑完！
        my_logs_dir = brain_dir / "conv_mine_active" / ".system_generated" / "logs"
        my_logs_dir.mkdir(parents=True)
        my_transcript = my_logs_dir / "transcript.jsonl"
        fake_active_affiliated = self.base / "fake_active_affiliated.py"
        fake_active_affiliated.write_text(
            f"#!/usr/bin/env python3\n"
            f"import json, pathlib, sys, time\n"
            f"prompt_arg = sys.argv[sys.argv.index('-p') + 1]\n"
            f"tp = pathlib.Path({str(my_transcript)!r})\n"
            f"for idx in range(6):\n"
            f"    time.sleep(0.09)\n"
            f"    tp.write_text(json.dumps({{'prompt': prompt_arg, 'step': idx}}) + '\\n', encoding='utf-8')\n"
            f"print(json.dumps({{'session_id': 'conv_mine_active', 'response': '[done] survived 400 old logs'}}))\n",
            encoding="utf-8",
        )
        fake_active_affiliated.chmod(0o755)

        with mock.patch("pathlib.Path.home", return_value=fake_home), \
             mock.patch.dict(os.environ, {**os.environ, "ANTIGRAVITY_HOME": str(agy_home)}), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value=str(fake_active_affiliated)):
            res_aff = matrix_swarmd.DirectCliWorkerDriver.run_turn(
                swarm_id="swm_target_mine",
                member_name="my-verifier",
                provider_model="antigravity/gemini-4-neon-xhigh",
                cwd=str(shared_repo),
                prompt="Audit target specification slice #42",
                role="verifier",
                timeout_sec=2.0,
                idle_timeout_sec=0.24,
                launch_lock=threading.Lock(),
                activity_poll_interval_sec=0.05,
                cwd_is_dedicated_worktree=False,
            )
        self.assertEqual(res_aff["returncode"], 0)
        self.assertEqual(res_aff["driver_session_id"], "conv_mine_active")

    def test_paseo_wait_until_idle_enforces_idle_timeout_sub15s_wall_and_mcp_passthrough(self) -> None:
        """#185-7: Paseo wait_until_idle 支持 idle_timeout_sec (wall=60/idle=0.35) 与 <15s 短墙钟 (wall=0.35)，且 MCP add/batch/wake 完整透传三项超时参数。"""
        drv = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", {})

        def _stuck_running_paseo(cmd, *a, **kw):
            sub = cmd[1]
            if sub == "inspect":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"Id": "p_stuck", "Status": "running", "UpdatedAt": "2026-12-24T00:00:00Z"}),
                    stderr="",
                )
            if sub == "wait":
                t_idx = cmd.index("--timeout")
                time.sleep(min(0.15, float(cmd[t_idx + 1])))
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if sub == "logs":
                return subprocess.CompletedProcess(cmd, 0, stdout="unchanged line\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_stuck_running_paseo):
            t0 = time.monotonic()
            st_idle = drv.wait_until_idle("p_stuck", timeout_sec=60.0, idle_timeout_sec=0.35)
            dt_idle = time.monotonic() - t0
            self.assertEqual(st_idle, "timeout")
            self.assertLess(dt_idle, 2.0)

            t1 = time.monotonic()
            st_short_wall = drv.wait_until_idle("p_stuck", timeout_sec=0.35)
            dt_wall = time.monotonic() - t1
            self.assertEqual(st_short_wall, "timeout")
            self.assertLess(dt_wall, 2.0)

        # 验证 MCP SwarmMcpSession 在 add (单条与批量) 及 wake 中均透传 timeout_sec / max_timeout_sec / idle_timeout_sec
        mock_cli = mock.MagicMock()
        mock_cli.node_id = "dev-laptop"
        mock_cli.hub_url = "http://127.0.0.1:18770"
        mock_cli.add_member.return_value = {"ok": True, "members": []}
        mock_cli.member_action.return_value = {"ok": True, "action": "wake"}

        mcp_sess = matrix_swarm.SwarmMcpSession(mock_cli, default_swarm_id="swm_to_1", default_member="coordinator")
        mcp_sess.dispatch_tool(
            "swarm",
            {
                "action": "add",
                "name": "a1",
                "role": "author",
                "brief": "Do work",
                "timeout_sec": 1500,
                "max_timeout_sec": 3000,
                "idle_timeout_sec": 420,
            },
        )
        single_kw = mock_cli.add_member.call_args.kwargs
        self.assertEqual(single_kw["timeout_sec"], 1500)
        self.assertEqual(single_kw["max_timeout_sec"], 3000)
        self.assertEqual(single_kw["idle_timeout_sec"], 420)

        mock_cli.add_member.reset_mock()
        mcp_sess.dispatch_tool(
            "swarm",
            {
                "action": "add",
                "idle_timeout_sec": 300,
                "members": [
                    {"name": "b1", "role": "verifier", "brief": "Verify", "timeout_sec": 900, "max_timeout_sec": 1800},
                ],
            },
        )
        batch_item_sent = mock_cli.add_member.call_args.kwargs["members"][0]
        self.assertEqual(batch_item_sent["timeout_sec"], 900)
        self.assertEqual(batch_item_sent["max_timeout_sec"], 1800)
        self.assertEqual(batch_item_sent["idle_timeout_sec"], 300)

        mcp_sess.dispatch_tool(
            "swarm",
            {
                "action": "wake",
                "name": "b1",
                "prompt": "Re-verify",
                "timeout_sec": 600,
                "idle_timeout_sec": 180,
            },
        )
        wake_kw = mock_cli.member_action.call_args.kwargs
        self.assertEqual(wake_kw["timeout_sec"], 600)
        self.assertEqual(wake_kw["idle_timeout_sec"], 180)

    def test_v3_git_preprobe_timeout_never_claims_human_worktree_and_early_sid_has_no_repo_conflict(self) -> None:
        """#188-1b & #188-2: 首轮前 Git 查询超时绝不等同于确认不存在（不误领/不降级/不删人工工作树）；同仓 inherit 正常 spawn 后 stop 绝不标 repo_conflict 丢 ID。"""
        repo = self.base / "v3_probe_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "m.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", "m.py")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")

        human_br = "swarm/swm_v3p/a_human"
        human_wt = self.base / "v3_human_wt"
        _git(repo, "worktree", "add", "-b", human_br, str(human_wt), "HEAD")

        fake_client = mock.MagicMock()
        fake_client.node_id = "dev-laptop"
        fake_client.report_task_progress.return_value = {"ok": True}
        fake_client.read_board.return_value = {"head": 1, "messages": []}
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "a_human", "state": "working", "active_task_id": "tsk_v3p_1"}],
        }

        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            daemon = matrix_swarmd.MatrixSwarmDaemon(fake_client)
        daemon._cleanup_state_path = self.base / "cleanup_v3p.json"
        daemon._report_result = mock.MagicMock()

        orig_run_git = matrix_swarmd.GitWorktreeManager._run_git
        paseo_failed_yet = {"done": False}

        def _flaky_git_before_spawn(cwd_arg: str, *g_args: str, **g_kw):
            if not paseo_failed_yet["done"] and (
                g_args[:2] == ("worktree", "list")
                or (len(g_args) >= 3 and g_args[0] == "rev-parse" and g_args[2].startswith("refs/heads/"))
            ):
                raise subprocess.TimeoutExpired(["git", *g_args], 5.0)
            return orig_run_git(cwd_arg, *g_args, **g_kw)

        orig_sub_run = subprocess.run

        def _paseo_fail_then_git_recovers(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                paseo_failed_yet["done"] = True
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="Error: AGENT_CREATE_FAILED: ACP session does not expose model configuration",
                )
            return orig_sub_run(cmd, *a, **kw)

        cli_spy = mock.MagicMock()
        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_flaky_git_before_spawn), \
             mock.patch("matrix_swarmd.subprocess.run", side_effect=_paseo_fail_then_git_recovers), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy):
            daemon.execute_task(
                {
                    "task_id": "tsk_v3p_1",
                    "task_seq": 1,
                    "swarm_id": "swm_v3p",
                    "member_name": "a_human",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "a_human",
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["m.py"],
                        "repo_root": str(repo),
                        "base_commit": base_sha,
                        "branch_name": human_br,
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "Test flaky git preprobe",
                        "_paseo_spawn_retry_backoff_sec": 0.01,
                    },
                }
            )
        cli_spy.assert_not_called()
        rep_p = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_p["status"], "failed")
        self.assertEqual(rep_p.get("data", {}).get("pending_cleanup_targets") or [], [])

        # 执行 kill_worker：人工工作树与分支必须完好保留
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo)},
            "members": [{"name": "a_human", "state": "killed", "active_task_id": "tsk_v3p_kill"}],
        }
        daemon.execute_task(
            {
                "task_id": "tsk_v3p_kill",
                "task_seq": 2,
                "swarm_id": "swm_v3p",
                "member_name": "a_human",
                "action": "kill_worker",
                "params": {"driver": "paseo", "repo_root": str(repo)},
            }
        )
        self.assertTrue(human_wt.is_dir())
        self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), human_br))

        # #188-2: 同仓 inherit 正常 spawn 成功后，持久化待清账本仅含 1 条无 repo_conflict 的真实仓记录，stop_worker 完整保留可恢复 session_id
        def _paseo_ok_and_stop(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": "p_inherit_keep_1", "Cwd": str(repo)}),
                        stderr="",
                    )
                if cmd[1] in ("inspect", "wait"):
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": "p_inherit_keep_1", "Cwd": str(repo), "Status": "idle"}),
                        stderr="",
                    )
                if cmd[1] in ("logs", "stop"):
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        daemon._report_result.reset_mock()
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "v_keep", "state": "working", "active_task_id": "tsk_vk_1"}],
        }
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_paseo_ok_and_stop):
            daemon.execute_task(
                {
                    "task_id": "tsk_vk_1",
                    "task_seq": 1,
                    "swarm_id": "swm_v3p",
                    "member_name": "v_keep",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "v_keep",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Verify inherit keep",
                        "timeout_sec": 0.4,
                    },
                }
            )
            pts_vk = daemon._get_persisted_pending_list("swm_v3p", "v_keep")
            self.assertEqual(len(pts_vk), 1)
            self.assertFalse(pts_vk[0].get("repo_conflict"))
            self.assertEqual(pts_vk[0].get("repo_root"), str(repo))

            daemon._report_result.reset_mock()
            fake_client.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": base_sha},
                "members": [{"name": "v_keep", "state": "stopped", "active_task_id": "tsk_vk_stop", "task_epoch": 2}],
            }
            daemon.execute_task(
                {
                    "task_id": "tsk_vk_stop",
                    "task_seq": 2,
                    "swarm_id": "swm_v3p",
                    "member_name": "v_keep",
                    "action": "stop_worker",
                    "params": {
                        "driver": "paseo",
                        "driver_session_id": "p_inherit_keep_1",
                        "repo_root": str(repo),
                    },
                }
            )
            stop_rep = daemon._report_result.call_args.kwargs
            self.assertEqual(stop_rep["status"], "succeeded")
            self.assertEqual(stop_rep["driver_session_id"], "p_inherit_keep_1")

    def test_v3_reconcile_ignores_unverified_old_sessions_and_adopts_nonzero_exit_valid_json_id(self) -> None:
        """#188-3: run 超时后无 CreatedAt/无本次 nonce 的旧同标题会话绝不认领或清理；非零退出但 stdout 已有合法 Id/Cwd 时直接纳管不走 2+1。"""
        repo = self.base / "v3_rec_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "r.txt").write_text("r\n", encoding="utf-8")
        _git(repo, "add", "r.txt")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")

        fake_client = mock.MagicMock()
        fake_client.node_id = "dev-laptop"
        fake_client.report_task_progress.return_value = {"ok": True}
        fake_client.read_board.return_value = {"head": 1, "messages": []}
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            daemon = matrix_swarmd.MatrixSwarmDaemon(fake_client)
        daemon._cleanup_state_path = self.base / "cleanup_v3rec.json"
        daemon._report_result = mock.MagicMock()
        orig_sub_run = subprocess.run
        cli_spy = mock.MagicMock()

        # 1) paseo run 超时，paseo ls 返回两个无 CreatedAt 且无本次 nonce 的旧同标题会话 -> 既不认领报成功，也不写入待清账本误停旧会话
        def _old_idle_sessions_ls(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    raise subprocess.TimeoutExpired(cmd, 60.0)
                if cmd[1] == "ls":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps(
                            [
                                {"Id": "old_idle_1", "Title": "[swm_rec3] @v_old", "Cwd": str(repo), "Status": "idle"},
                                {"Id": "old_idle_2", "Title": "[swm_rec3] @v_old", "Cwd": str(repo), "Status": "idle"},
                            ]
                        ),
                        stderr="",
                    )
            return orig_sub_run(cmd, *a, **kw)

        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "v_old", "state": "working", "active_task_id": "tsk_old_1"}],
        }
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_old_idle_sessions_ls), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy):
            daemon.execute_task(
                {
                    "task_id": "tsk_old_1",
                    "task_seq": 1,
                    "swarm_id": "swm_rec3",
                    "member_name": "v_old",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "v_old",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Old sessions test",
                    },
                }
            )
        rep_old = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_old["status"], "failed")
        self.assertEqual(daemon._get_persisted_pending_list("swm_rec3", "v_old"), [])
        cli_spy.assert_not_called()

        # 2) paseo run 返回 rc=1 且 stderr 为 connection reset by peer，但 stdout 已包含有效 JSON Id/Cwd -> 仅运行 1 次 run，纳管并留账，绝不走 2+1
        rc1_runs = 0

        def _rc1_with_valid_stdout(cmd, *a, **kw):
            nonlocal rc1_runs
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    rc1_runs += 1
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout=json.dumps({"Id": f"p_rc1_ok_{rc1_runs}", "Cwd": str(repo)}),
                        stderr="connection reset by peer",
                    )
                if cmd[1] in ("inspect", "wait"):
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": "p_rc1_ok_1", "Cwd": str(repo), "Status": "idle"}),
                        stderr="",
                    )
                if cmd[1] == "logs":
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        daemon._report_result.reset_mock()
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "v_rc1", "state": "working", "active_task_id": "tsk_rc1"}],
        }
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_rc1_with_valid_stdout), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy):
            daemon.execute_task(
                {
                    "task_id": "tsk_rc1",
                    "task_seq": 1,
                    "swarm_id": "swm_rec3",
                    "member_name": "v_rc1",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "v_rc1",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "rc1 with valid json",
                        "timeout_sec": 0.4,
                    },
                }
            )
        self.assertEqual(rc1_runs, 1)
        cli_spy.assert_not_called()
        rep_rc1 = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_rc1["status"], "succeeded")
        self.assertEqual(rep_rc1["driver_session_id"], "p_rc1_ok_1")
        self.assertTrue(
            any(pt.get("driver_session_id") == "p_rc1_ok_1" for pt in daemon._get_persisted_pending_list("swm_rec3", "v_rc1"))
        )

    def test_v3_pause_inside_build_spawn_cmd_blocks_attempt_1_when_superseded_by_stop(self) -> None:
        """#188-4: 实线程暂停在 build_spawn_cmd 期间插入 stop/kill 后恢复，构造完命令后的席位锁验代必须直接阻断首轮 paseo run。"""
        repo = self.base / "v3_cmd_lock_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "c.txt").write_text("c\n", encoding="utf-8")
        _git(repo, "add", "c.txt")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")

        fake_client = mock.MagicMock()
        fake_client.node_id = "dev-laptop"
        fake_client.report_task_progress.return_value = {"ok": True}
        fake_client.read_board.return_value = {"head": 1, "messages": []}
        hub_st = {"name": "v_cmdlock", "state": "working", "active_task_id": "tsk_cl_1", "task_epoch": 1}
        fake_client.get_swarm.side_effect = lambda *_a, **_kw: {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [dict(hub_st)],
        }

        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            daemon = matrix_swarmd.MatrixSwarmDaemon(fake_client)
        daemon._cleanup_state_path = self.base / "cleanup_cl.json"
        daemon._report_result = mock.MagicMock()
        assert daemon.paseo_driver is not None

        in_build_ev = threading.Event()
        resume_build_ev = threading.Event()
        orig_build = daemon.paseo_driver.build_spawn_cmd

        def _paused_build(*b_args, **b_kw):
            cmd_out = orig_build(*b_args, **b_kw)
            in_build_ev.set()
            resume_build_ev.wait(timeout=4.0)
            return cmd_out

        paseo_runs_called = 0
        orig_sub_run = subprocess.run

        def _spy_sub_run(cmd, *a, **kw):
            nonlocal paseo_runs_called
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                paseo_runs_called += 1
            return orig_sub_run(cmd, *a, **kw)

        with mock.patch.object(daemon.paseo_driver, "build_spawn_cmd", side_effect=_paused_build), \
             mock.patch("matrix_swarmd.subprocess.run", side_effect=_spy_sub_run):
            t_sp = threading.Thread(
                target=daemon.execute_task,
                args=(
                    {
                        "task_id": "tsk_cl_1",
                        "task_seq": 1,
                        "swarm_id": "swm_cl",
                        "member_name": "v_cmdlock",
                        "action": "spawn_worker",
                        "params": {
                            "member_name": "v_cmdlock",
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(repo),
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": "Pause in build_spawn_cmd",
                        },
                    },
                ),
            )
            t_sp.start()
            self.assertTrue(in_build_ev.wait(timeout=3.0))

            hub_st.update({"state": "stopped", "active_task_id": "tsk_cl_stop", "task_epoch": 2})
            t_ctrl = threading.Thread(
                target=daemon.execute_task,
                args=(
                    {
                        "task_id": "tsk_cl_stop",
                        "task_seq": 2,
                        "swarm_id": "swm_cl",
                        "member_name": "v_cmdlock",
                        "action": "stop_worker",
                        "params": {"driver": "paseo", "repo_root": str(repo), "_inflight_wait_sec": 1.5},
                    },
                ),
            )
            t_ctrl.start()
            # 给 stop_worker 50ms 完成首段短锁标记 requested_ctrl 与 superseded，再放行 build_spawn_cmd
            time.sleep(0.06)
            resume_build_ev.set()
            t_sp.join(timeout=4.0)
            t_ctrl.join(timeout=4.0)

        self.assertEqual(paseo_runs_called, 0)

    def test_v3_same_swarm_peer_noise_pinned_transcript_and_bounded_inspect_deadline_and_proxy_recovery(self) -> None:
        """#188-6, #188-7, #188-8: 同群其他成员日志不续命 + 12 个新兄弟目录不挤掉已确认 transcript；慢 inspect 超期后返回 idle 仍判 timeout；冷启动离线回环代理恢复后自动重探生效。"""
        fake_home = self.base / "home_v3_mix"
        agy_home = fake_home / ".gemini" / "antigravity-cli"
        log_dir = agy_home / "log"
        brain_dir = agy_home / "brain"
        log_dir.mkdir(parents=True)
        brain_dir.mkdir(parents=True)
        shared_repo = self.base / "v3_shared_repo"
        shared_repo.mkdir()
        _git(shared_repo, "init")

        # #188-6a: 同群 (swm_same_group) 另一成员 (@peer-author) 持续写日志 -> 静默的 @silent-ver 仍在 idle=0.24s 超时
        fake_silent = self.base / "v3_silent.py"
        fake_silent.write_text(
            "#!/usr/bin/env python3\nimport time\ntime.sleep(0.65)\n",
            encoding="utf-8",
        )
        fake_silent.chmod(0o755)
        stop_peer = threading.Event()

        def _same_swarm_peer_writer() -> None:
            n = 0
            while not stop_peer.is_set():
                n += 1
                (log_dir / "same_swarm_peer.log").write_text(
                    f"[Matrix Swarm swm_same_group] You are @peer-author (role: author) step={n}\n",
                    encoding="utf-8",
                )
                time.sleep(0.05)

        th_peer = threading.Thread(target=_same_swarm_peer_writer, daemon=True)
        th_peer.start()
        try:
            t0 = time.monotonic()
            with mock.patch("pathlib.Path.home", return_value=fake_home), \
                 mock.patch.dict(os.environ, {**os.environ, "ANTIGRAVITY_HOME": str(agy_home)}), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value=str(fake_silent)):
                with self.assertRaises(matrix_swarmd.SafeWorkerError):
                    matrix_swarmd.DirectCliWorkerDriver.run_turn(
                        swarm_id="swm_same_group",
                        member_name="silent-ver",
                        provider_model="antigravity/gemini-4-neon-xhigh",
                        cwd=str(shared_repo),
                        prompt="[Matrix Swarm swm_same_group] You are @silent-ver (role: verifier).",
                        role="verifier",
                        timeout_sec=1.2,
                        idle_timeout_sec=0.24,
                        launch_lock=threading.Lock(),
                        activity_poll_interval_sec=0.05,
                        cwd_is_dedicated_worktree=False,
                    )
            self.assertLess(time.monotonic() - t0, 0.55)
        finally:
            stop_peer.set()
            th_peer.join(timeout=2.0)

        # #188-6b: 已确认归属的 transcript 在中途出现 12 个更新的兄弟目录后，固定直扫仍持续返回有效递增 mtime（绝不退化为 0）
        my_conv_logs = brain_dir / "conv_pinned_target" / ".system_generated" / "logs"
        my_conv_logs.mkdir(parents=True)
        pinned_tp = my_conv_logs / "transcript.jsonl"
        fake_pinned = self.base / "v3_pinned.py"
        fake_pinned.write_text(
            f"#!/usr/bin/env python3\n"
            f"import json, pathlib, sys, time\n"
            f"p_arg = sys.argv[sys.argv.index('-p') + 1]\n"
            f"tp = pathlib.Path({str(pinned_tp)!r})\n"
            f"brain_root = pathlib.Path({str(brain_dir)!r})\n"
            f"for step in range(7):\n"
            f"    time.sleep(0.08)\n"
            f"    if step == 1:\n"
            f"        for k in range(12):\n"
            f"            d = brain_root / f'conv_newer_sibling_{{k:02d}}'\n"
            f"            d.mkdir(exist_ok=True)\n"
            f"            (d / 'note.md').write_text('other\\n', encoding='utf-8')\n"
            f"    tp.write_text(json.dumps({{'prompt': p_arg, 'step': step}}) + '\\n', encoding='utf-8')\n"
            f"print(json.dumps({{'session_id': 'conv_pinned_target', 'response': '[done] pinned survived 12 siblings'}}))\n",
            encoding="utf-8",
        )
        fake_pinned.chmod(0o755)
        with mock.patch("pathlib.Path.home", return_value=fake_home), \
             mock.patch.dict(os.environ, {**os.environ, "ANTIGRAVITY_HOME": str(agy_home)}), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value=str(fake_pinned)):
            res_pin = matrix_swarmd.DirectCliWorkerDriver.run_turn(
                swarm_id="swm_same_group",
                member_name="pinned-ver",
                provider_model="antigravity/gemini-4-neon-xhigh",
                cwd=str(shared_repo),
                prompt="[Matrix Swarm swm_same_group] You are @pinned-ver (role: verifier).",
                role="verifier",
                timeout_sec=2.0,
                idle_timeout_sec=0.22,
                launch_lock=threading.Lock(),
                activity_poll_interval_sec=0.04,
                cwd_is_dedicated_worktree=False,
            )
        self.assertEqual(res_pin["returncode"], 0)
        self.assertEqual(res_pin["driver_session_id"], "conv_pinned_target")

        # #188-7: 虚拟时钟 wall=0.2s, idle=0.1s，首次 inspect 耗时 5s 后才返回 idle -> 必须判 timeout 而非 idle/succeeded
        vclock = {"now": 500.0}

        def _vmono() -> float:
            return vclock["now"]

        def _vsleep(sec: float) -> None:
            vclock["now"] += float(sec)

        seen_inspect_timeouts: list[float] = []

        def _slow_inspect_returns_idle(cmd, *a, **kw):
            if isinstance(cmd, list) and len(cmd) > 1 and cmd[1] == "inspect":
                seen_inspect_timeouts.append(float(kw.get("timeout") or 0.0))
                vclock["now"] += 5.0
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"Id": "p_slow_i", "Status": "idle", "UpdatedAt": "2026-12-24T01:00:00Z"}),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        drv_slow = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", {})
        with mock.patch.object(matrix_swarmd.time, "monotonic", side_effect=_vmono), \
             mock.patch.object(matrix_swarmd.time, "sleep", side_effect=_vsleep), \
             mock.patch("matrix_swarmd.subprocess.run", side_effect=_slow_inspect_returns_idle):
            st_slow = drv_slow.wait_until_idle("p_slow_i", timeout_sec=0.2, idle_timeout_sec=0.1)
        self.assertEqual(st_slow, "timeout")
        self.assertTrue(seen_inspect_timeouts and seen_inspect_timeouts[0] <= 0.2)

        # #188-8: 仅环境变量配置的回环代理冷启动时离线 -> 下发 HTTP_PROXY=；端口恢复监听后**同一 driver 实例**重探成功并下发 HTTP_PROXY=<url>
        probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe_sock.bind(("127.0.0.1", 0))
        recover_port = probe_sock.getsockname()[1]
        probe_sock.close()
        recover_url = f"http://127.0.0.1:{recover_port}"

        clean_no_rc_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy")
        }
        cold_offline_env = {**clean_no_rc_env, "HTTP_PROXY": recover_url}
        with mock.patch("pathlib.Path.home", return_value=fake_home), \
             mock.patch.dict(os.environ, cold_offline_env, clear=True):
            _pbin_r, penv_r = matrix_swarm.discover_paseo_env()
            same_drv = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", penv_r)
            cmd_while_down = same_drv.build_spawn_cmd(
                "swm_rec_p",
                {"member_name": "v1", "role": "verifier", "repo_root": str(shared_repo), "workspace_mode": "inherit"},
                "Check while down",
            )
            self.assertIn("HTTP_PROXY=", cmd_while_down)

            srv_up = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv_up.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv_up.bind(("127.0.0.1", recover_port))
            srv_up.listen(4)
            try:
                cmd_after_up = same_drv.build_spawn_cmd(
                    "swm_rec_p",
                    {"member_name": "v1", "role": "verifier", "repo_root": str(shared_repo), "workspace_mode": "inherit"},
                    "Check after up",
                )
                self.assertIn(f"HTTP_PROXY={recover_url}", cmd_after_up)
                self.assertIn(f"HTTPS_PROXY={recover_url}", cmd_after_up)
                self.assertNotIn("HTTP_PROXY=", cmd_after_up)
            finally:
                srv_up.close()

    def test_v4_concurrent_dirty_wt_sigkill_git_probe_inherit_branch_and_direct_cli_no_force_reset(self) -> None:
        """#191-1 & #191-2: run 期间并发创建的 worktrees/concurrent 与 rc=-9 信号终止预检绝不误认/误删；inherit 不认领分支；无 Paseo 直接降级 CLI 不覆盖已有未检出分支。"""
        repo = self.base / "v4_ws_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "app.py").write_text("base = 1\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", "base")
        base_sha = _git(repo, "rev-parse", "HEAD")

        # 1) #191-1b: git rev-parse 被信号终止 (rc=-9, stderr="") 绝不能判为“分支确认不存在”
        existing_sig_br = "swarm/swm_v4/sig_branch"
        _git(repo, "branch", existing_sig_br, base_sha)
        orig_run_git = matrix_swarmd.GitWorktreeManager._run_git
        with mock.patch.object(
            matrix_swarmd.GitWorktreeManager,
            "_run_git",
            return_value=subprocess.CompletedProcess(["git", "rev-parse"], -9, stdout="", stderr=""),
        ):
            p_ok, p_exists = matrix_swarmd.GitWorktreeManager.probe_local_branch_exists(str(repo), existing_sig_br)
        self.assertFalse(p_ok)
        self.assertFalse(p_exists)

        fake_client = mock.MagicMock()
        fake_client.node_id = "dev-laptop"
        fake_client.report_task_progress.return_value = {"ok": True}
        fake_client.read_board.return_value = {"head": 1, "messages": []}
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            daemon = matrix_swarmd.MatrixSwarmDaemon(fake_client)
        daemon._cleanup_state_path = self.base / "cleanup_v4.json"
        daemon._report_result = mock.MagicMock()
        orig_sub_run = subprocess.run

        # 2) #191-1a: 预检时分支不存在，run 期间另一方并发建 worktrees/concurrent 并写未提交文件，Paseo 报 WORKSPACE_CREATE_FAILED -> 绝不记账或误删
        conc_br = "swarm/swm_v4/a_conc"
        conc_wt = self.base / "worktrees" / "concurrent"
        conc_wt.parent.mkdir(parents=True)

        def _concurrent_other_actor_creates_wt(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                if not conc_wt.exists():
                    _git(repo, "worktree", "add", "-b", conc_br, str(conc_wt), "HEAD")
                    (conc_wt / "uncommitted.txt").write_text("other actor work\n", encoding="utf-8")
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    stdout="",
                    stderr="Error: WORKSPACE_CREATE_FAILED: branch already exists",
                )
            return orig_sub_run(cmd, *a, **kw)

        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "a_conc", "state": "working", "active_task_id": "tsk_conc_1"}],
        }
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_concurrent_other_actor_creates_wt):
            daemon.execute_task(
                {
                    "task_id": "tsk_conc_1",
                    "task_seq": 1,
                    "swarm_id": "swm_v4",
                    "member_name": "a_conc",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "a_conc",
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["app.py"],
                        "repo_root": str(repo),
                        "base_commit": base_sha,
                        "branch_name": conc_br,
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Concurrent branch race",
                    },
                }
            )
        rep_conc = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_conc["status"], "failed")
        self.assertIsNone(rep_conc.get("worktree_path"))
        self.assertIsNone(rep_conc.get("branch_name"))
        self.assertEqual(rep_conc.get("data", {}).get("pending_cleanup_targets") or [], [])

        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo)},
            "members": [{"name": "a_conc", "state": "killed", "active_task_id": "tsk_conc_kill"}],
        }
        daemon.execute_task(
            {
                "task_id": "tsk_conc_kill",
                "task_seq": 2,
                "swarm_id": "swm_v4",
                "member_name": "a_conc",
                "action": "kill_worker",
                "params": {"driver": "paseo", "repo_root": str(repo)},
            }
        )
        self.assertTrue(conc_wt.is_dir())
        self.assertTrue((conc_wt / "uncommitted.txt").is_file())
        self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), conc_br))

        # 3) #191-2a: researcher + inherit 指定已有 swarm/* 分支，成功回执绝不照抄请求分支，普通 kill 不删该分支
        inh_human_br = "swarm/swm_v4/human_keep_br"
        _git(repo, "branch", inh_human_br, base_sha)

        def _inherit_paseo_ok(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": "p_res_inh_1", "Cwd": str(repo)}),
                        stderr="",
                    )
                if cmd[1] in ("inspect", "wait"):
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": "p_res_inh_1", "Cwd": str(repo), "Status": "idle"}),
                        stderr="",
                    )
                if cmd[1] in ("logs", "delete"):
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        daemon._report_result.reset_mock()
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "res_inh", "state": "working", "active_task_id": "tsk_rinh_1"}],
        }
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_inherit_paseo_ok):
            daemon.execute_task(
                {
                    "task_id": "tsk_rinh_1",
                    "task_seq": 1,
                    "swarm_id": "swm_v4",
                    "member_name": "res_inh",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "res_inh",
                        "role": "researcher",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "branch_name": inh_human_br,
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Research only",
                        "timeout_sec": 0.4,
                    },
                }
            )
            rep_inh = daemon._report_result.call_args.kwargs
            self.assertEqual(rep_inh["status"], "succeeded")
            self.assertIsNone(rep_inh["branch_name"])
            pts_inh = daemon._get_persisted_pending_list("swm_v4", "res_inh")
            self.assertTrue(all(pt.get("branch_name") is None for pt in pts_inh))

            fake_client.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo)},
                "members": [{"name": "res_inh", "state": "killed", "active_task_id": "tsk_rinh_kill"}],
            }
            daemon.execute_task(
                {
                    "task_id": "tsk_rinh_kill",
                    "task_seq": 2,
                    "swarm_id": "swm_v4",
                    "member_name": "res_inh",
                    "action": "kill_worker",
                    "params": {"driver": "paseo", "driver_session_id": "p_res_inh_1", "repo_root": str(repo)},
                }
            )
        self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), inh_human_br))

        # 4) #191-2b: 节点无 Paseo (paseo_driver=None) 直接走 CLI 时，已有未检出分支绝不跑 worktree add -B 重置其提交，kill 也不删该分支
        cli_human_br = "swarm/swm_v4/cli_preexisting_br"
        tmp_advance_wt = self.base / "tmp_adv"
        _git(repo, "worktree", "add", "-b", cli_human_br, str(tmp_advance_wt), base_sha)
        (tmp_advance_wt / "human_commit.txt").write_text("precious commit\n", encoding="utf-8")
        _git(tmp_advance_wt, "add", "human_commit.txt")
        _git(tmp_advance_wt, "commit", "-m", "human commit on branch")
        human_tip_sha = _git(tmp_advance_wt, "rev-parse", "HEAD")
        _git(repo, "worktree", "remove", str(tmp_advance_wt))
        self.assertNotEqual(human_tip_sha, base_sha)

        daemon.paseo_driver = None
        daemon._report_result.reset_mock()
        fake_client.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "cli_direct_a", "state": "working", "active_task_id": "tsk_cd_1"}],
        }
        cli_run_spy = mock.MagicMock()
        with mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_run_spy):
            daemon.execute_task(
                {
                    "task_id": "tsk_cd_1",
                    "task_seq": 1,
                    "swarm_id": "swm_v4",
                    "member_name": "cli_direct_a",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "cli_direct_a",
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["app.py"],
                        "branch_name": cli_human_br,
                        "repo_root": str(repo),
                        "base_commit": base_sha,
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "Direct CLI degrade",
                    },
                }
            )
        cli_run_spy.assert_not_called()
        rep_cd = daemon._report_result.call_args.kwargs
        self.assertEqual(rep_cd["status"], "failed")
        self.assertEqual(rep_cd.get("data", {}).get("pending_cleanup_targets") or [], [])
        self.assertEqual(_git(repo, "rev-parse", f"refs/heads/{cli_human_br}"), human_tip_sha)

    def test_v4_launch_lock_409_and_callback_budget_and_json_peer_mention_and_ledger_preservation(self) -> None:
        """#191-3, #191-4, #191-5, #191-6: 启动锁内 progress 409/get_swarm 超时阻断首轮 Popen；on_progress 预算超期不续命；JSON 异属主正文 @alpha 不续命；二次 communicate 超时保留首次 ID 且 cwd_invalid 单次精确替换不丢异仓 R2 记录。"""
        repo = self.base / "v4_mix_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "k.txt").write_text("k\n", encoding="utf-8")
        _git(repo, "add", "k.txt")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")

        # 1) #191-3: build_spawn_cmd 结束前 Hub 已 stop 至 E2（此时 progress 返回 409 或 get_swarm 超时），首轮启动锁内必须阻断 Popen/run
        for fail_kind in ("progress_409", "get_swarm_timeout"):
            fc = mock.MagicMock()
            fc.node_id = "dev-laptop"
            fc.read_board.return_value = {"head": 1, "messages": []}
            prog_calls = {"n": 0}

            def _prog_side_effect(tid, _fk=fail_kind, **_kw):
                prog_calls["n"] += 1
                if prog_calls["n"] >= 2 and _fk == "progress_409":
                    raise matrix_swarm.SwarmApiError(409, "TASK_SUPERSEDED")
                return {"ok": True}

            get_calls = {"n": 0}

            def _get_sw_side_effect(*_a, _fk=fail_kind, **_kw):
                get_calls["n"] += 1
                if get_calls["n"] >= 1 and _fk == "get_swarm_timeout":
                    raise matrix_swarm.SwarmApiError(0, "Hub read timed out")
                return {
                    "swarm": {"repo_root": str(repo), "base_commit": base_sha},
                    "members": [{"name": "v_lck", "state": "working", "active_task_id": "tsk_lck_1", "task_epoch": 1}],
                }

            fc.report_task_progress.side_effect = _prog_side_effect
            fc.get_swarm.side_effect = _get_sw_side_effect
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d_lck = matrix_swarmd.MatrixSwarmDaemon(fc)
            d_lck._cleanup_state_path = self.base / f"cleanup_lck_{fail_kind}.json"
            d_lck._report_result = mock.MagicMock()

            paseo_launched = {"n": 0}
            orig_sub_run = subprocess.run

            def _spy_paseo_launch(cmd, *a, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                    paseo_launched["n"] += 1
                return orig_sub_run(cmd, *a, **kw)

            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_spy_paseo_launch):
                d_lck.execute_task(
                    {
                        "task_id": "tsk_lck_1",
                        "task_seq": 1,
                        "swarm_id": "swm_lck",
                        "member_name": "v_lck",
                        "action": "spawn_worker",
                        "params": {
                            "member_name": "v_lck",
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(repo),
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": "Check lock 409/timeout",
                        },
                    }
                )
            self.assertEqual(paseo_launched["n"], 0, f"fail_kind={fail_kind} still launched paseo run")
            self.assertEqual(d_lck._report_result.call_args.kwargs["status"], "failed")

        # 2) #191-4: 虚拟时钟 wall=1.4s, idle=0.35s，0.25s 进入 on_progress 读日志，0.75s 才返回新内容 -> 超出进入回调前的 idle 截止时间，绝不能续命报成功！
        vc4 = {"t": 1000.0}

        def _vc4_mono() -> float:
            return vc4["t"]

        def _vc4_sleep(s: float) -> None:
            vc4["t"] += float(s)

        fc4 = mock.MagicMock()
        fc4.node_id = "dev-laptop"
        fc4.report_task_progress.return_value = {"ok": True}
        fc4.read_board.return_value = {"head": 1, "messages": []}
        fc4.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": base_sha},
            "members": [{"name": "v_cb", "state": "working", "active_task_id": "tsk_cb_1"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d_cb = matrix_swarmd.MatrixSwarmDaemon(fc4)
        d_cb._cleanup_state_path = self.base / "cleanup_cb4.json"
        d_cb._report_result = mock.MagicMock()

        log_seq = {"n": 0}
        insp_seq = {"n": 0}

        def _slow_logs_in_progress(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                sub = cmd[1]
                if sub == "run":
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"Id": "p_cb_1", "Cwd": str(repo)}), stderr="")
                if sub == "inspect":
                    insp_seq["n"] += 1
                    st_v = "running" if insp_seq["n"] == 1 else "idle"
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": "p_cb_1", "Cwd": str(repo), "Status": st_v, "UpdatedAt": "2026-12-24T01:00:00Z"}),
                        stderr="",
                    )
                if sub == "logs":
                    log_seq["n"] += 1
                    vc4["t"] += 0.50  # 从 ~0.25s 拖到 ~0.75s (> idle 0.35s)
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"new log line {log_seq['n']}\n", stderr="")
                if sub == "wait":
                    vc4["t"] += 0.18
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        with mock.patch.object(matrix_swarmd.time, "monotonic", side_effect=_vc4_mono), \
             mock.patch.object(matrix_swarmd.time, "sleep", side_effect=_vc4_sleep), \
             mock.patch("matrix_swarmd.subprocess.run", side_effect=_slow_logs_in_progress):
            d_cb.execute_task(
                {
                    "task_id": "tsk_cb_1",
                    "task_seq": 1,
                    "swarm_id": "swm_cb",
                    "member_name": "v_cb",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "v_cb",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Callback budget check",
                        "timeout_sec": 1.4,
                        "idle_timeout_sec": 0.35,
                    },
                }
            )
        self.assertEqual(d_cb._report_result.call_args.kwargs["status"], "failed")

        # 3) #191-5: 同群 JSON 日志明确 member=beta、不同 session_id，仅正文提及 @alpha -> 绝不能给静默的 alpha 续命
        fake_home5 = self.base / "home_v4_5"
        agy_home5 = fake_home5 / ".gemini" / "antigravity-cli"
        (agy_home5 / "log").mkdir(parents=True)
        (agy_home5 / "brain").mkdir(parents=True)
        fake_silent5 = self.base / "v4_silent_alpha.py"
        fake_silent5.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(0.65)\n", encoding="utf-8")
        fake_silent5.chmod(0o755)
        stop_beta = threading.Event()

        def _beta_json_mentioning_alpha() -> None:
            idx = 0
            while not stop_beta.is_set():
                idx += 1
                (agy_home5 / "log" / "beta_turn.jsonl").write_text(
                    json.dumps(
                        {
                            "swarm_id": "swm_v4_json",
                            "member": "beta",
                            "session_id": "sess_beta_99",
                            "text": f"@alpha please review step {idx}",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                time.sleep(0.05)

        th_beta = threading.Thread(target=_beta_json_mentioning_alpha, daemon=True)
        th_beta.start()
        try:
            t_s5 = time.monotonic()
            with mock.patch("pathlib.Path.home", return_value=fake_home5), \
                 mock.patch.dict(os.environ, {**os.environ, "ANTIGRAVITY_HOME": str(agy_home5)}), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value=str(fake_silent5)):
                with self.assertRaises(matrix_swarmd.SafeWorkerError):
                    matrix_swarmd.DirectCliWorkerDriver.run_turn(
                        swarm_id="swm_v4_json",
                        member_name="alpha",
                        provider_model="antigravity/gemini-4-neon-xhigh",
                        cwd=str(repo),
                        session_id="sess_alpha_01",
                        prompt="Alpha custom short check",
                        role="verifier",
                        timeout_sec=1.2,
                        idle_timeout_sec=0.24,
                        launch_lock=threading.Lock(),
                        activity_poll_interval_sec=0.05,
                        cwd_is_dedicated_worktree=False,
                    )
            self.assertLess(time.monotonic() - t_s5, 0.55)
        finally:
            stop_beta.set()
            th_beta.join(timeout=2.0)

        # 4) #191-6a: Popen 首次 communicate 超时已带完整 JSON ID，终止后第二次 communicate 再超时且 ls 空 -> 仍保留首次 ID 登记入账！
        class _FakeDoubleTimeoutPopen:
            def __init__(self) -> None:
                self.returncode = None
                self._calls = 0

            def communicate(self, timeout: float = 0.0):
                self._calls += 1
                if self._calls == 1:
                    raise subprocess.TimeoutExpired(
                        ["paseo", "run"],
                        timeout,
                        output=json.dumps({"Id": "p_from_first_comm", "Cwd": str(repo)}),
                        stderr="",
                    )
                raise subprocess.TimeoutExpired(["paseo", "run"], timeout, output="", stderr="")

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            def poll(self):
                return None

        drv_p6 = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", {})
        recorded_early: list[tuple[str, str]] = []
        with mock.patch("matrix_swarmd.subprocess.Popen", side_effect=lambda *a, **kw: _FakeDoubleTimeoutPopen()):
            res_p6 = drv_p6.spawn(
                "swm_p6",
                {"member_name": "v6", "role": "verifier", "workspace_mode": "inherit", "repo_root": str(repo)},
                "Double comm timeout test",
                resolved_cwd=str(repo),
                launch_lock=threading.RLock(),
                on_session_created=lambda s, w: recorded_early.append((s, w)),
            )
        self.assertEqual(res_p6["driver_session_id"], "p_from_first_comm")
        self.assertEqual(recorded_early[0][0], "p_from_first_comm")

        # 5) #191-6b: 账本已有同 ID 异仓 R2 工作树记录，新仓 R1 触发 cwd_invalid 时单次精确替换，每次磁盘快照均绝不为空且完整保留 R2 工作树记录！
        repo_r2 = self.base / "repo_R2"
        repo_r1 = self.base / "repo_R1"
        repo_r2.mkdir()
        repo_r1.mkdir()
        _git(repo_r2, "init")
        _git(repo_r1, "init")
        fc6 = mock.MagicMock()
        fc6.node_id = "dev-laptop"
        fc6.report_task_progress.return_value = {"ok": True}
        fc6.read_board.return_value = {"head": 1, "messages": []}
        fc6.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo_r1)},
            "members": [{"name": "m_r12", "state": "working", "active_task_id": "tsk_r1_bad"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d_r12 = matrix_swarmd.MatrixSwarmDaemon(fc6)
        ledger_r12 = self.base / "ledger_r12.json"
        d_r12._cleanup_state_path = ledger_r12
        d_r12._report_result = mock.MagicMock()
        d_r12._add_persisted_pending_target(
            "swm_r12",
            "m_r12",
            {
                "driver": "paseo",
                "driver_session_id": "shared_sid_x",
                "worktree_path": str(repo_r2 / ".swarm" / "wt_r2"),
                "branch_name": "swarm/swm_r12/m_r12",
                "repo_root": str(repo_r2),
                "task_seq": 1,
                "origin_task_id": "tsk_r2_old",
            },
        )

        disk_snapshots: list[list[dict]] = []
        orig_save_list = d_r12._save_persisted_pending_list

        def _spy_save_list(s_id: str, m_nm: str, items_l: list[dict]) -> None:
            orig_save_list(s_id, m_nm, items_l)
            on_disk = json.loads(ledger_r12.read_text(encoding="utf-8")).get(f"{s_id}:{m_nm}") or []
            disk_snapshots.append(on_disk)

        def _paseo_bad_cwd_and_fail_del(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": "shared_sid_x", "Cwd": "/wrong/unregistered/dir"}),
                        stderr="",
                    )
                if cmd[1] == "delete":
                    raise RuntimeError("delete failed temporarily")
            return orig_sub_run(cmd, *a, **kw)

        with mock.patch.object(d_r12, "_save_persisted_pending_list", side_effect=_spy_save_list), \
             mock.patch("matrix_swarmd.subprocess.run", side_effect=_paseo_bad_cwd_and_fail_del):
            d_r12.execute_task(
                {
                    "task_id": "tsk_r1_bad",
                    "task_seq": 2,
                    "swarm_id": "swm_r12",
                    "member_name": "m_r12",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "m_r12",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo_r1),
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Bad cwd on R1",
                    },
                }
            )
        self.assertTrue(disk_snapshots)
        for snap in disk_snapshots:
            self.assertGreaterEqual(len(snap), 2)
            self.assertTrue(
                any(x.get("repo_root") == str(repo_r2) and x.get("worktree_path") == str(repo_r2 / ".swarm" / "wt_r2") for x in snap)
            )

    def test_v5_sibling_slug_base_branch_sha_tracked_include_hub_errors_r2_downgrade_and_sid_prefix(self) -> None:
        """#194-1..5: 并发 sibling 工作树(connection refused + base_branch + HEAD=B)绝不复用/不降级/不清理；.worktreeinclude 已跟踪文件修改拒绝；旧本地账本 inherit 剥离分支保留 scratch；get_swarm 超时/503/空席位/null active_task_id 禁启动与降级；delete 成功保留 R2 无 ID 工作树；文件名 ID 前缀(self-unique vs log-self-unique-2.log)先验冲突不续命。"""
        orig_sub_run = subprocess.run

        # 1) #194-1a & #194-1b: base_branch=main + base_commit=A，首轮 connection refused 期间第三方建 worktrees/<群ID>-sibling (HEAD=B)
        repo1 = self.base / "v5_repo1"
        repo1.mkdir()
        _git(repo1, "init", "-b", "main")
        _git(repo1, "config", "user.email", "test@example.com")
        _git(repo1, "config", "user.name", "Test")
        (repo1 / "notes.txt").write_text("v1\n", encoding="utf-8")
        (repo1 / ".gitignore").write_text(".env.local\n", encoding="utf-8")
        (repo1 / ".worktreeinclude").write_text("notes.txt\n.env.local\n", encoding="utf-8")
        (repo1 / ".env.local").write_text("LOCAL=1\n", encoding="utf-8")
        _git(repo1, "add", "notes.txt", ".gitignore", ".worktreeinclude")
        _git(repo1, "commit", "-m", "commit A")
        sha_a = _git(repo1, "rev-parse", "HEAD")

        # #194-1b: .worktreeinclude 列出已跟踪文件 notes.txt 时，出现 ` M notes.txt` 必须判为非干净拒绝；未跟踪 `.env.local` 字节一致则通过
        clean_seat_wt = self.base / "paseo_wts" / matrix_swarmd.compute_paseo_worktree_slug("swm_v5_1", "a1")
        clean_seat_wt.parent.mkdir(parents=True)
        _git(repo1, "worktree", "add", "-b", "swarm/swm_v5_1/check_inc", str(clean_seat_wt), sha_a)
        (clean_seat_wt / ".env.local").write_text("LOCAL=1\n", encoding="utf-8")
        self.assertTrue(
            matrix_swarmd.GitWorktreeManager.is_pristine_provisioned_worktree(
                str(clean_seat_wt),
                "swm_v5_1",
                "a1",
                expected_base_commit=sha_a,
                repo_root=str(repo1),
            )
        )
        (clean_seat_wt / "notes.txt").write_text("modified tracked file\n", encoding="utf-8")
        self.assertFalse(
            matrix_swarmd.GitWorktreeManager.is_pristine_provisioned_worktree(
                str(clean_seat_wt),
                "swm_v5_1",
                "a1",
                expected_base_commit=sha_a,
                repo_root=str(repo1),
            )
        )
        _git(repo1, "worktree", "remove", "--force", str(clean_seat_wt))
        _git(repo1, "branch", "-D", "swarm/swm_v5_1/check_inc")

        # #194-1a: 第一次 run 报 connection refused（无 workspace_ready），并发方创建 worktrees/swm_v5_1-sibling 且提交 HEAD=B
        sib_br = "swarm/swm_v5_1/author_main"
        sib_wt = self.base / "worktrees" / "swm_v5_1-sibling"
        sib_wt.parent.mkdir(parents=True)
        paseo_run_cwds: list[str] = []

        def _conn_refused_with_sibling(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                c_i = cmd.index("--cwd")
                paseo_run_cwds.append(cmd[c_i + 1])
                if not sib_wt.exists():
                    _git(repo1, "worktree", "add", "-b", sib_br, str(sib_wt), sha_a)
                    (sib_wt / "sib.txt").write_text("commit B\n", encoding="utf-8")
                    _git(sib_wt, "add", "sib.txt")
                    _git(sib_wt, "commit", "-m", "commit B")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: dial unix: connection refused")
            return orig_sub_run(cmd, *a, **kw)

        fc1 = mock.MagicMock()
        fc1.node_id = "dev-laptop"
        fc1.report_task_progress.return_value = {"ok": True}
        fc1.read_board.return_value = {"head": 1, "messages": []}
        fc1.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo1), "base_commit": sha_a, "base_branch": "main"},
            "members": [{"name": "author_main", "state": "working", "active_task_id": "tsk_v5_sib"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d1 = matrix_swarmd.MatrixSwarmDaemon(fc1)
        d1._cleanup_state_path = self.base / "ledger_v5_1.json"
        d1._report_result = mock.MagicMock()
        cli_spy1 = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_conn_refused_with_sibling), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy1):
            d1.execute_task(
                {
                    "task_id": "tsk_v5_sib",
                    "task_seq": 1,
                    "swarm_id": "swm_v5_1",
                    "member_name": "author_main",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "author_main",
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["notes.txt"],
                        "repo_root": str(repo1),
                        "base_branch": "main",
                        "base_commit": sha_a,
                        "branch_name": sib_br,
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "Test sibling isolation",
                        "_paseo_spawn_retry_backoff_sec": 0.01,
                    },
                }
            )
        self.assertEqual(paseo_run_cwds, [str(repo1)])
        cli_spy1.assert_not_called()
        rep1 = d1._report_result.call_args.kwargs
        self.assertEqual(rep1["status"], "failed")
        self.assertEqual(rep1.get("data", {}).get("pending_cleanup_targets") or [], [])

        fc1.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo1)},
            "members": [{"name": "author_main", "state": "killed", "active_task_id": "tsk_v5_sib_kill"}],
        }
        d1.execute_task(
            {
                "task_id": "tsk_v5_sib_kill",
                "task_seq": 2,
                "swarm_id": "swm_v5_1",
                "member_name": "author_main",
                "action": "kill_worker",
                "params": {"driver": "paseo", "repo_root": str(repo1), "workspace_mode": "worktree"},
            }
        )
        self.assertTrue(sib_wt.is_dir())
        self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo1), sib_br))

        # 2) #194-2 (SDK 升级本地账本): 模拟旧版 760f332 本地账本残留 researcher + inherit 的主仓+分支记录及合法 scratch+分支记录 -> kill 删除会话与 scratch，绝不删分支！
        legacy_br_keep = "swarm/swm_v5_1/legacy_human_br"
        _git(repo1, "branch", legacy_br_keep, sha_a)
        isolated_sc_root = self.base / "matrix-swarm-scratch"
        with mock.patch("matrix_swarmd.get_scratch_root", return_value=isolated_sc_root):
            leg_sc_dir = matrix_swarmd.ensure_scratch_dir("swm_v5_1", "res_legacy")
            d1._add_persisted_pending_target(
                "swm_v5_1",
                "res_legacy",
                {
                    "driver": "paseo",
                    "driver_session_id": "p_leg_inh_main",
                    "worktree_path": str(repo1),
                    "branch_name": legacy_br_keep,
                    "repo_root": str(repo1),
                    "task_seq": 1,
                },
            )
            d1._add_persisted_pending_target(
                "swm_v5_1",
                "res_legacy",
                {
                    "driver": "cli",
                    "driver_session_id": "cli_leg_inh_sc",
                    "worktree_path": str(leg_sc_dir),
                    "branch_name": legacy_br_keep,
                    "repo_root": "",
                    "task_seq": 2,
                },
            )
            fc1.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo1)},
                "members": [{"name": "res_legacy", "state": "killed", "active_task_id": "tsk_leg_kill"}],
            }
            deleted_leg_sids: list[str] = []

            def _mock_leg_del(cmd, *a, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "delete":
                    deleted_leg_sids.append(cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_mock_leg_del):
                d1.execute_task(
                    {
                        "task_id": "tsk_leg_kill",
                        "task_seq": 3,
                        "swarm_id": "swm_v5_1",
                        "member_name": "res_legacy",
                        "action": "kill_worker",
                        "params": {
                            "driver": "paseo",
                            "driver_session_id": "p_leg_inh_main",
                            "worktree_path": str(repo1),
                            "branch_name": legacy_br_keep,
                            "repo_root": str(repo1),
                            "workspace_mode": "inherit",
                        },
                    }
                )
            self.assertEqual(deleted_leg_sids, ["p_leg_inh_main"])
            self.assertFalse(leg_sc_dir.exists())
            self.assertTrue(repo1.is_dir())
            self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo1), legacy_br_keep))

        # 3) #194-3: progress 成功但 get_swarm 抛 SwarmApiError(0, "i/o timeout") / 503，或返回 members=[] / active_task_id=None -> Paseo 启动 0 次且 CLI 降级 0 次！
        for hub_case in ("io_timeout", "503", "empty_members", "null_active_tid"):
            fc3 = mock.MagicMock()
            fc3.node_id = "dev-laptop"
            fc3.report_task_progress.return_value = {"ok": True}
            fc3.read_board.return_value = {"head": 1, "messages": []}
            gs_cnt = {"n": 0}

            def _gs_effect(*_a, _hc=hub_case, **_kw):
                gs_cnt["n"] += 1
                if _hc == "io_timeout":
                    raise matrix_swarm.SwarmApiError(0, "i/o timeout")
                if _hc == "503":
                    raise matrix_swarm.SwarmApiError(503, "503 Service Unavailable")
                if _hc == "empty_members":
                    return {"swarm": {"repo_root": str(repo1)}, "members": []}
                return {
                    "swarm": {"repo_root": str(repo1)},
                    "members": [{"name": "v_hub_chk", "state": "working", "active_task_id": None}],
                }

            fc3.get_swarm.side_effect = _gs_effect
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d3 = matrix_swarmd.MatrixSwarmDaemon(fc3)
            d3._cleanup_state_path = self.base / f"ledger_hc_{hub_case}.json"
            d3._report_result = mock.MagicMock()
            paseo_cnt3 = 0
            orig_popen = subprocess.Popen

            def _no_paseo3(cmd, *a, **kw):
                nonlocal paseo_cnt3
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                    paseo_cnt3 += 1
                return orig_sub_run(cmd, *a, **kw)

            def _no_paseo_popen3(cmd, *a, **kw):
                nonlocal paseo_cnt3
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                    paseo_cnt3 += 1
                return orig_popen(cmd, *a, **kw)

            cli_spy3 = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_no_paseo3), \
                 mock.patch("matrix_swarmd.subprocess.Popen", side_effect=_no_paseo_popen3), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
                 mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy3):
                d3.execute_task(
                    {
                        "task_id": f"tsk_hc_{hub_case}",
                        "task_seq": 1,
                        "swarm_id": "swm_hc",
                        "member_name": "v_hub_chk",
                        "action": "spawn_worker",
                        "params": {
                            "member_name": "v_hub_chk",
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(repo1),
                            "driver": "paseo",
                            "provider_model": "antigravity/gemini-4-neon-xhigh",
                            "brief": f"Hub check {hub_case}",
                        },
                    }
                )
            self.assertEqual(paseo_cnt3, 0, f"case={hub_case}")
            cli_spy3.assert_not_called()
            self.assertEqual(d3._report_result.call_args.kwargs["status"], "failed", f"case={hub_case}")

        # 4) #194-4: 同 ID 异仓 R2 工作树记录 + 新仓 R1 cwd_invalid 且 paseo delete 成功 -> R2 未清工作树降级保留为独立无 ID 目标，回执与重启读回均为 1 项！
        repo_r2_ok = self.base / "v5_R2"
        repo_r1_ok = self.base / "v5_R1"
        repo_r2_ok.mkdir()
        repo_r1_ok.mkdir()
        _git(repo_r2_ok, "init")
        _git(repo_r1_ok, "init")
        fc4 = mock.MagicMock()
        fc4.node_id = "dev-laptop"
        fc4.report_task_progress.return_value = {"ok": True}
        fc4.read_board.return_value = {"head": 1, "messages": []}
        fc4.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo_r1_ok)},
            "members": [{"name": "m_r2_keep", "state": "working", "active_task_id": "tsk_r1_del_ok"}],
        }
        ledger_r2_keep = self.base / "ledger_v5_r2_keep.json"
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d4 = matrix_swarmd.MatrixSwarmDaemon(fc4)
        d4._cleanup_state_path = ledger_r2_keep
        d4._report_result = mock.MagicMock()
        wt_r2_path = str(repo_r2_ok / ".swarm" / "worktrees" / "swm_r2k" / "m_r2_keep")
        br_r2_name = "swarm/swm_r2k/m_r2_keep"
        d4._add_persisted_pending_target(
            "swm_r2k",
            "m_r2_keep",
            {
                "driver": "paseo",
                "driver_session_id": "dup_sid_del_ok",
                "worktree_path": wt_r2_path,
                "branch_name": br_r2_name,
                "repo_root": str(repo_r2_ok),
                "workspace_mode": "worktree",
                "task_seq": 1,
                "origin_task_id": "tsk_r2_orig",
            },
        )

        def _paseo_bad_cwd_del_succeeds(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": "dup_sid_del_ok", "Cwd": "/invalid/unregistered/cwd"}),
                        stderr="",
                    )
                if cmd[1] == "delete":
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_paseo_bad_cwd_del_succeeds):
            d4.execute_task(
                {
                    "task_id": "tsk_r1_del_ok",
                    "task_seq": 2,
                    "swarm_id": "swm_r2k",
                    "member_name": "m_r2_keep",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "m_r2_keep",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo_r1_ok),
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Bad cwd delete succeeds",
                    },
                }
            )
        rep4 = d4._report_result.call_args.kwargs
        self.assertEqual(rep4["status"], "failed")
        pts_in_receipt = rep4["data"]["pending_cleanup_targets"]
        self.assertEqual(len(pts_in_receipt), 1)
        self.assertEqual(pts_in_receipt[0]["driver_session_id"], "")
        self.assertEqual(pts_in_receipt[0]["repo_root"], str(repo_r2_ok))
        self.assertEqual(pts_in_receipt[0]["worktree_path"], wt_r2_path)
        self.assertEqual(pts_in_receipt[0]["branch_name"], br_r2_name)

        # 重启新 daemon 实例读回同一磁盘账本，仍完整保留该 1 项 R2 无 ID 工作树目标
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d4_restarted = matrix_swarmd.MatrixSwarmDaemon(fc4)
        d4_restarted._cleanup_state_path = ledger_r2_keep
        pts_after_restart = d4_restarted._get_persisted_pending_list("swm_r2k", "m_r2_keep")
        self.assertEqual(len(pts_after_restart), 1)
        self.assertEqual(pts_after_restart[0]["driver_session_id"], "")
        self.assertEqual(pts_after_restart[0]["repo_root"], str(repo_r2_ok))
        self.assertEqual(pts_after_restart[0]["worktree_path"], wt_r2_path)

        # 5) #194-5: 文件名仅含 session_id 前缀（self-unique vs log-self-unique-2.log），且 JSON 明示另一成员与另一 session_id -> 静默子进程按时超时！
        fake_home5 = self.base / "home_v5_log"
        agy_home5 = fake_home5 / ".gemini" / "antigravity-cli"
        log_dir5 = agy_home5 / "log"
        log_dir5.mkdir(parents=True)
        silent_py5 = self.base / "v5_silent.py"
        silent_py5.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(0.65)\n", encoding="utf-8")
        silent_py5.chmod(0o755)
        stop_ev5 = threading.Event()

        def _prefix_collision_writer() -> None:
            idx5 = 0
            while not stop_ev5.is_set():
                idx5 += 1
                (log_dir5 / "log-self-unique-2.log").write_text(
                    json.dumps(
                        {
                            "swarm_id": "swm_v5_log",
                            "member": "beta",
                            "session_id": "self-unique-2",
                            "msg": f"working step {idx5}",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                time.sleep(0.05)

        th5 = threading.Thread(target=_prefix_collision_writer, daemon=True)
        th5.start()
        try:
            t_start5 = time.monotonic()
            with mock.patch("pathlib.Path.home", return_value=fake_home5), \
                 mock.patch.dict(os.environ, {**os.environ, "ANTIGRAVITY_HOME": str(agy_home5)}), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value=str(silent_py5)):
                with self.assertRaises(matrix_swarmd.SafeWorkerError):
                    matrix_swarmd.DirectCliWorkerDriver.run_turn(
                        swarm_id="swm_v5_log",
                        member_name="alpha",
                        provider_model="antigravity/gemini-4-neon-xhigh",
                        cwd=str(repo1),
                        prompt="[Matrix Swarm swm_v5_log] Board wakeup for @alpha.",
                        session_id="self-unique",
                        role="verifier",
                        timeout_sec=1.5,
                        idle_timeout_sec=0.24,
                        launch_lock=threading.Lock(),
                        activity_poll_interval_sec=0.04,
                        cwd_is_dedicated_worktree=False,
                    )
            self.assertLess(time.monotonic() - t_start5, 0.55)
        finally:
            stop_ev5.set()
            th5.join(timeout=2.0)

    def test_v6_workspace_ready_paths_exact_slug_early_wt_persist_cross_repo_downgrade_cli_strict_launch_and_pinned_dir_conflict(self) -> None:
        """#197-2..6 & P2: workspace_ready.data.workspacePath 异处拦截 + before workspace_ready 否定句拦截 + <群>-audit- vs audit 精确 slug 隔离；首轮已确认 worktree 在次轮 connection refused 时不丢待清记录；R2 主仓记录降级先剥分支防误删；CLI 降级 build_cli_command 后 get_swarm 503/空席位/空 active_task_id 阻断 Popen；brain 固定目录内新增异属主文件不续命；.worktreeinclude 点文件 ?? .hidden-local 字节比对生效。"""
        orig_sub_run = subprocess.run
        orig_popen = subprocess.Popen

        repo = self.base / "v6_repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        # 注意不写 .gitignore，确保 git status --porcelain 真实输出 `?? .hidden-local` 走完整字节比较分支
        (repo / ".worktreeinclude").write_text("./.hidden-local\n", encoding="utf-8")
        (repo / ".hidden-local").write_text("SECRET_DOT=42\n", encoding="utf-8")
        _git(repo, "add", "a.py", ".worktreeinclude")
        _git(repo, "commit", "-m", "init")
        sha_base = _git(repo, "rev-parse", "HEAD")

        # 补充 P2: `?? .hidden-local` 列在 .worktreeinclude 中且字节一致 -> True；改 1 字节 -> False
        dot_wt = self.base / "paseo_dot" / matrix_swarmd.compute_paseo_worktree_slug("swm_v6", "dot_a")
        dot_wt.parent.mkdir(parents=True)
        _git(repo, "worktree", "add", "-b", "swarm/swm_v6/dot_a", str(dot_wt), sha_base)
        (dot_wt / ".hidden-local").write_text("SECRET_DOT=42\n", encoding="utf-8")
        st_dot = _git(dot_wt, "status", "--porcelain")
        self.assertIn("?? .hidden-local", st_dot)
        self.assertTrue(
            matrix_swarmd.GitWorktreeManager.is_pristine_provisioned_worktree(
                str(dot_wt),
                "swm_v6",
                "dot_a",
                expected_base_commit=sha_base,
                repo_root=str(repo),
            )
        )
        (dot_wt / ".hidden-local").write_text("SECRET_DOT=99\n", encoding="utf-8")
        self.assertFalse(
            matrix_swarmd.GitWorktreeManager.is_pristine_provisioned_worktree(
                str(dot_wt),
                "swm_v6",
                "dot_a",
                expected_base_commit=sha_base,
                repo_root=str(repo),
            )
        )
        _git(repo, "worktree", "remove", "--force", str(dot_wt))
        _git(repo, "branch", "-D", "swarm/swm_v6/dot_a")

        # 1) #197-2 三组反例：① workspace_ready.data.workspacePath 指向别处 ② connection refused before workspace_ready ③ <群>-audit- vs audit
        for case_idx, case_kind in enumerate(("ws_path_elsewhere", "negation_text", "trailing_dash_slug"), start=1):
            m_nm = "audit"
            sw_id = f"swm_v6_c{case_idx}"
            br_c = f"swarm/{sw_id}/{m_nm}"
            leaf_nm = (
                matrix_swarmd.compute_paseo_worktree_slug(sw_id, "audit-")
                if case_kind == "trailing_dash_slug"
                else matrix_swarmd.compute_paseo_worktree_slug(sw_id, "audit")
            )
            cand_wt = self.base / f"cand_wts_{case_idx}" / leaf_nm
            cand_wt.parent.mkdir(parents=True)
            seen_cwds_c: list[str] = []

            def _run_c(cmd, *a, _ck=case_kind, _wt=cand_wt, _br=br_c, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                    seen_cwds_c.append(cmd[cmd.index("--cwd") + 1])
                    if not _wt.exists():
                        _git(repo, "worktree", "add", "-b", _br, str(_wt), sha_base)
                        (_wt / ".hidden-local").write_text("SECRET_DOT=42\n", encoding="utf-8")
                    if _ck == "ws_path_elsewhere":
                        out_s = json.dumps({"type": "workspace_ready", "data": {"workspacePath": str(self.base / "other_place")}})
                        err_s = "Error: AGENT_CREATE_FAILED: transient"
                    elif _ck == "negation_text":
                        out_s = ""
                        err_s = "Error: connection refused before workspace_ready"
                    else:
                        out_s = ""
                        err_s = "Error: AGENT_CREATE_FAILED: transient"
                    return subprocess.CompletedProcess(cmd, 1, stdout=out_s, stderr=err_s)
                return orig_sub_run(cmd, *a, **kw)

            fc_c = mock.MagicMock()
            fc_c.node_id = "dev-laptop"
            fc_c.report_task_progress.return_value = {"ok": True}
            fc_c.read_board.return_value = {"head": 1, "messages": []}
            fc_c.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_base},
                "members": [{"name": m_nm, "state": "working", "active_task_id": f"tsk_c_{case_idx}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d_c = matrix_swarmd.MatrixSwarmDaemon(fc_c)
            d_c._cleanup_state_path = self.base / f"ledger_v6_c{case_idx}.json"
            d_c._report_result = mock.MagicMock()
            cli_spy_c = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_c), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
                 mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy_c):
                d_c.execute_task(
                    {
                        "task_id": f"tsk_c_{case_idx}",
                        "task_seq": 1,
                        "swarm_id": sw_id,
                        "member_name": m_nm,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": m_nm,
                            "role": "author",
                            "workspace_mode": "worktree",
                            "owned_paths": ["a.py"],
                            "repo_root": str(repo),
                            "base_commit": sha_base,
                            "branch_name": br_c,
                            "driver": "paseo",
                            "provider_model": "antigravity/gemini-4-neon-xhigh",
                            "brief": f"Case {case_kind}",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                        },
                    }
                )
            self.assertEqual(seen_cwds_c, [str(repo)], f"case={case_kind} entered unverified wt")
            cli_spy_c.assert_not_called()
            rep_c = d_c._report_result.call_args.kwargs
            self.assertEqual(rep_c["status"], "failed")
            self.assertEqual(rep_c.get("data", {}).get("pending_cleanup_targets") or [], [], f"case={case_kind}")

            fc_c.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo)},
                "members": [{"name": m_nm, "state": "killed", "active_task_id": f"tsk_ck_{case_idx}"}],
            }
            d_c.execute_task(
                {
                    "task_id": f"tsk_ck_{case_idx}",
                    "task_seq": 2,
                    "swarm_id": sw_id,
                    "member_name": m_nm,
                    "action": "kill_worker",
                    "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
                }
            )
            self.assertTrue(cand_wt.is_dir(), f"case={case_kind}")
            self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br_c), f"case={case_kind}")

        # 2) #197-3: 首轮明确回执 worktreePath 且核验通过，次轮按该 cwd 启动但仅报 connection refused（且无 CLI 降级） -> 必须保留待清记录并由 kill 清理！
        sw_p3 = "swm_v6_persist"
        br_p3 = f"swarm/{sw_p3}/a_p3"
        wt_p3 = self.base / "p3_worktrees" / matrix_swarmd.compute_paseo_worktree_slug(sw_p3, "a_p3")
        wt_p3.parent.mkdir(parents=True)
        p3_calls = 0

        def _p3_attempt1_wt_attempt2_conn_refused(cmd, *a, **kw):
            nonlocal p3_calls
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                p3_calls += 1
                if p3_calls == 1:
                    _git(repo, "worktree", "add", "-b", br_p3, str(wt_p3), sha_base)
                    (wt_p3 / ".hidden-local").write_text("SECRET_DOT=42\n", encoding="utf-8")
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout=json.dumps({"type": "workspace_ready", "data": {"worktreePath": str(wt_p3)}}),
                        stderr="Error: AGENT_CREATE_FAILED: FetchAvailableModels i/o timeout",
                    )
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: connection refused")
            return orig_sub_run(cmd, *a, **kw)

        fc_p3 = mock.MagicMock()
        fc_p3.node_id = "dev-laptop"
        fc_p3.report_task_progress.return_value = {"ok": True}
        fc_p3.read_board.return_value = {"head": 1, "messages": []}
        fc_p3.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_base},
            "members": [{"name": "a_p3", "state": "working", "active_task_id": "tsk_p3_1"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d_p3 = matrix_swarmd.MatrixSwarmDaemon(fc_p3)
        d_p3._cleanup_state_path = self.base / "ledger_v6_p3.json"
        d_p3._report_result = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_p3_attempt1_wt_attempt2_conn_refused), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value=None):
            d_p3.execute_task(
                {
                    "task_id": "tsk_p3_1",
                    "task_seq": 1,
                    "swarm_id": sw_p3,
                    "member_name": "a_p3",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "a_p3",
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["a.py"],
                        "repo_root": str(repo),
                        "base_commit": sha_base,
                        "branch_name": br_p3,
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "Persist early verified wt",
                        "_paseo_spawn_retry_backoff_sec": 0.01,
                    },
                }
            )
        self.assertEqual(p3_calls, 2)
        rep_p3 = d_p3._report_result.call_args.kwargs
        self.assertEqual(rep_p3["status"], "failed")
        pts_p3 = rep_p3["data"]["pending_cleanup_targets"]
        self.assertEqual(len(pts_p3), 1)
        self.assertEqual(pts_p3[0]["worktree_path"], str(wt_p3))
        self.assertEqual(pts_p3[0]["branch_name"], br_p3)

        fc_p3.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo)},
            "members": [{"name": "a_p3", "state": "killed", "active_task_id": "tsk_p3_kill"}],
        }
        d_p3.execute_task(
            {
                "task_id": "tsk_p3_kill",
                "task_seq": 2,
                "swarm_id": sw_p3,
                "member_name": "a_p3",
                "action": "kill_worker",
                "params": {
                    "driver": "paseo",
                    "repo_root": str(repo),
                    "workspace_mode": "worktree",
                    "pending_cleanup_targets": pts_p3,
                },
            }
        )
        self.assertFalse(wt_p3.exists())
        self.assertFalse(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br_p3))

        # 3) #197-4a (SDK): R2 旧记录无 workspace_mode 且 worktree_path 为 R2 主仓、携带旧分支，R1 (worktree 模式) cwd_invalid 删除同 ID 会话 -> R2 主仓记录降级时必须连同分支一并剥离，新实例 kill 绝不向 R2 调 branch -D！
        repo_r2_main = self.base / "v6_R2_main"
        repo_r2_main.mkdir()
        _git(repo_r2_main, "init")
        _git(repo_r2_main, "config", "user.email", "test@example.com")
        _git(repo_r2_main, "config", "user.name", "Test")
        (repo_r2_main / "r2.txt").write_text("r2\n", encoding="utf-8")
        _git(repo_r2_main, "add", "r2.txt")
        _git(repo_r2_main, "commit", "-m", "r2 init")
        r2_sha = _git(repo_r2_main, "rev-parse", "HEAD")
        r2_precious_br = "swarm/swm_v6_r12/r2_human_br"
        _git(repo_r2_main, "branch", r2_precious_br, r2_sha)

        fc_4a = mock.MagicMock()
        fc_4a.node_id = "dev-laptop"
        fc_4a.report_task_progress.return_value = {"ok": True}
        fc_4a.read_board.return_value = {"head": 1, "messages": []}
        fc_4a.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_base},
            "members": [{"name": "m_4a", "state": "working", "active_task_id": "tsk_4a_sp"}],
        }
        ledger_4a = self.base / "ledger_v6_4a.json"
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d_4a = matrix_swarmd.MatrixSwarmDaemon(fc_4a)
        d_4a._cleanup_state_path = ledger_4a
        d_4a._report_result = mock.MagicMock()
        d_4a._add_persisted_pending_target(
            "swm_v6_r12",
            "m_4a",
            {
                "driver": "paseo",
                "driver_session_id": "sid_4a_dup",
                "worktree_path": str(repo_r2_main),
                "branch_name": r2_precious_br,
                "repo_root": str(repo_r2_main),
                "origin_task_id": "unknown_old_tid",
            },
        )

        def _paseo_4a_bad_cwd(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": "sid_4a_dup", "Cwd": "/bad/unregistered/dir"}),
                        stderr="",
                    )
                if cmd[1] == "delete":
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_paseo_4a_bad_cwd):
            d_4a.execute_task(
                {
                    "task_id": "tsk_4a_sp",
                    "task_seq": 2,
                    "swarm_id": "swm_v6_r12",
                    "member_name": "m_4a",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "m_4a",
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["a.py"],
                        "repo_root": str(repo),
                        "base_commit": sha_base,
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "R1 worktree bad cwd",
                    },
                }
            )
        rep_4a = d_4a._report_result.call_args.kwargs
        self.assertEqual(rep_4a["data"]["pending_cleanup_targets"], [])
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d_4a_new = matrix_swarmd.MatrixSwarmDaemon(fc_4a)
        d_4a_new._cleanup_state_path = ledger_4a
        d_4a_new._report_result = mock.MagicMock()
        fc_4a.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo)},
            "members": [{"name": "m_4a", "state": "killed", "active_task_id": "tsk_4a_kill"}],
        }
        d_4a_new.execute_task(
            {
                "task_id": "tsk_4a_kill",
                "task_seq": 3,
                "swarm_id": "swm_v6_r12",
                "member_name": "m_4a",
                "action": "kill_worker",
                "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
            }
        )
        self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo_r2_main), r2_precious_br))

        # 4) #197-5: 两轮 Paseo 与降级入口验代均通过，仅在 build_cli_command 之后让 get_swarm 返回 503 / 空成员 / 空 active_task_id -> 0 次 CLI Popen 且报 failed！
        orig_build_cli = matrix_swarmd.DirectCliWorkerDriver.build_cli_command
        for cli_late_case in ("503", "empty_members", "null_active_tid"):
            flipped = {"after_build": False}
            fc_5 = mock.MagicMock()
            fc_5.node_id = "dev-laptop"
            fc_5.report_task_progress.return_value = {"ok": True}
            fc_5.read_board.return_value = {"head": 1, "messages": []}

            def _gs_5(*_a, _clc=cli_late_case, **_kw):
                if flipped["after_build"]:
                    if _clc == "503":
                        raise matrix_swarm.SwarmApiError(503, "Service Unavailable")
                    if _clc == "empty_members":
                        return {"swarm": {"repo_root": str(repo)}, "members": []}
                    return {
                        "swarm": {"repo_root": str(repo)},
                        "members": [{"name": "v_cli_strict", "state": "working", "active_task_id": None}],
                    }
                return {
                    "swarm": {"repo_root": str(repo), "base_commit": sha_base},
                    "members": [{"name": "v_cli_strict", "state": "working", "active_task_id": f"tsk_cs_{_clc}"}],
                }

            fc_5.get_swarm.side_effect = _gs_5
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d_5 = matrix_swarmd.MatrixSwarmDaemon(fc_5)
            d_5._cleanup_state_path = self.base / f"ledger_v6_cs_{cli_late_case}.json"
            d_5._report_result = mock.MagicMock()

            def _paseo_fail_5(cmd, *a, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout="",
                        stderr="Error: AGENT_CREATE_FAILED: FetchAvailableModels i/o timeout",
                    )
                return orig_sub_run(cmd, *a, **kw)

            def _paseo_popen_fail_5(cmd, *a, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                    p_m = mock.MagicMock()
                    p_m.communicate.return_value = ("", "Error: AGENT_CREATE_FAILED: FetchAvailableModels i/o timeout")
                    p_m.returncode = 1
                    return p_m
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/agy":
                    raise AssertionError(f"CLI Popen should have been blocked for {cli_late_case}")
                return orig_popen(cmd, *a, **kw)

            def _hook_build_cli(*b_a, **b_kw):
                res_cmd = orig_build_cli(*b_a, **b_kw)
                flipped["after_build"] = True
                return res_cmd

            cli_popen_cnt = 0

            def _guard_popen(cmd, *a, **kw):
                nonlocal cli_popen_cnt
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/agy":
                    cli_popen_cnt += 1
                return _paseo_popen_fail_5(cmd, *a, **kw)

            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_paseo_fail_5), \
                 mock.patch("matrix_swarmd.subprocess.Popen", side_effect=_guard_popen), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
                 mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "build_cli_command", side_effect=_hook_build_cli):
                d_5.execute_task(
                    {
                        "task_id": f"tsk_cs_{cli_late_case}",
                        "task_seq": 1,
                        "swarm_id": "swm_v6_cs",
                        "member_name": "v_cli_strict",
                        "action": "spawn_worker",
                        "params": {
                            "member_name": "v_cli_strict",
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(repo),
                            "driver": "paseo",
                            "provider_model": "antigravity/gemini-4-neon-xhigh",
                            "brief": f"CLI strict launch {cli_late_case}",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                        },
                    }
                )
            self.assertEqual(cli_popen_cnt, 0, f"case={cli_late_case}")
            self.assertEqual(d_5._report_result.call_args.kwargs["status"], "failed", f"case={cli_late_case}")

        # 5) #197-6: brain 会话目录先由本轮归属文件固定，随后该目录内新增另一文件明示另一 member 与另一 session_id 并持续刷新 -> 静默子进程按时超时！
        fake_home6 = self.base / "home_v6_brain"
        agy_home6 = fake_home6 / ".gemini" / "antigravity-cli"
        conv_dir6 = agy_home6 / "brain" / "conv_shared_dir"
        conv_dir6.mkdir(parents=True)
        own_log6 = conv_dir6 / "own_init.jsonl"
        peer_log6 = conv_dir6 / "later_peer.jsonl"

        silent_after_init6 = self.base / "v6_init_then_silent.py"
        silent_after_init6.write_text(
            f"#!/usr/bin/env python3\n"
            f"import json, pathlib, time\n"
            f"pathlib.Path({str(own_log6)!r}).write_text(\n"
            f"    json.dumps({{'swarm_id': 'swm_v6_b', 'member': 'alpha', 'session_id': 'sid-alpha'}}) + '\\n',\n"
            f"    encoding='utf-8',\n"
            f")\n"
            f"time.sleep(0.65)\n",
            encoding="utf-8",
        )
        silent_after_init6.chmod(0o755)
        stop_ev6 = threading.Event()

        def _peer_in_same_brain_dir() -> None:
            time.sleep(0.08)
            k = 0
            while not stop_ev6.is_set():
                k += 1
                peer_log6.write_text(
                    json.dumps({"swarm_id": "swm_v6_b", "member": "beta", "session_id": "sid-beta", "step": k}) + "\n",
                    encoding="utf-8",
                )
                time.sleep(0.04)

        th6 = threading.Thread(target=_peer_in_same_brain_dir, daemon=True)
        th6.start()
        try:
            t0_6 = time.monotonic()
            with mock.patch("pathlib.Path.home", return_value=fake_home6), \
                 mock.patch.dict(os.environ, {**os.environ, "ANTIGRAVITY_HOME": str(agy_home6)}), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value=str(silent_after_init6)):
                with self.assertRaises(matrix_swarmd.SafeWorkerError):
                    matrix_swarmd.DirectCliWorkerDriver.run_turn(
                        swarm_id="swm_v6_b",
                        member_name="alpha",
                        provider_model="antigravity/gemini-4-neon-xhigh",
                        cwd=str(repo),
                        prompt="[Matrix Swarm swm_v6_b] You are @alpha (role: verifier).",
                        session_id="sid-alpha",
                        role="verifier",
                        timeout_sec=1.6,
                        idle_timeout_sec=0.24,
                        launch_lock=threading.Lock(),
                        activity_poll_interval_sec=0.04,
                        cwd_is_dedicated_worktree=False,
                    )
            self.assertLess(time.monotonic() - t0_6, 0.55)
        finally:
            stop_ev6.set()
            th6.join(timeout=2.0)

    def test_v7_wrapped_workspace_ready_ws_id_rejection_slug_injectivity_symlink_main_repo_and_atomic_seat_ledger(self) -> None:
        """#200-1..3: single 包裹与 type=progress/stage=workspace_ready 异路径及 status=failed 均阻断不回退；id=ws-record-1 的 workspace_ready 不当成 agent ID；audit- 与 audit-<digest> 绝不碰撞；R2 符号链接 repo_root vs 真实主仓 worktree_path 降级同时剥路径与分支；同席位双线程交错 replace+add 不丢待清目标。"""
        orig_sub_run = subprocess.run

        # 0) #200-1b: slug 编码全局单射（audit- vs audit-15f6f2 vs audit-h<digest> / audit--h<digest> 均互不重叠）
        s_dash = matrix_swarmd.compute_paseo_worktree_slug("swm_inj", "audit-")
        s_hex6 = matrix_swarmd.compute_paseo_worktree_slug("swm_inj", "audit-15f6f2")
        tail_tok = s_dash.rsplit("-h", 1)[-1]
        s_mimic_1 = matrix_swarmd.compute_paseo_worktree_slug("swm_inj", f"audit-{tail_tok}")
        s_mimic_2 = matrix_swarmd.compute_paseo_worktree_slug("swm_inj", f"audit-h{tail_tok}")
        s_mimic_3 = matrix_swarmd.compute_paseo_worktree_slug("swm_inj", f"audit--h{tail_tok}")
        self.assertEqual(len({s_dash, s_hex6, s_mimic_1, s_mimic_2, s_mimic_3}), 5)

        repo = self.base / "v7_repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "m.py").write_text("m = 1\n", encoding="utf-8")
        _git(repo, "add", "m.py")
        _git(repo, "commit", "-m", "init")
        sha_m = _git(repo, "rev-parse", "HEAD")

        # 1) #200-1a: 四组工作区事件反例
        # ① {"type":"single","data":{"type":"workspace_ready","workspacePath": elsewhere}}
        # ② {"type":"progress","stage":"workspace_ready","workspacePath": elsewhere}
        # ③ {"type":"workspace_ready","status":"failed","worktreePath": cand_wt}
        # ④ {"type":"workspace_ready","id":"ws-record-1","worktreePath": cand_wt} + rc=1 AGENT_CREATE_FAILED（严禁把 ws-record-1 当作 agent ID 或对其调 delete！）
        for idx7, mode7 in enumerate(("single_wrapped_other", "progress_stage_other", "status_failed", "ws_record_id"), start=1):
            sw7 = f"swm_v7_e{idx7}"
            m7 = "audit"
            br7 = f"swarm/{sw7}/{m7}"
            wt7 = self.base / f"v7_worktrees_{idx7}" / matrix_swarmd.compute_paseo_worktree_slug(sw7, m7)
            wt7.parent.mkdir(parents=True)
            cwds7: list[str] = []
            deletes7: list[str] = []

            def _run7(cmd, *a, _m=mode7, _wt=wt7, _br=br7, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    if cmd[1] == "run":
                        cwds7.append(cmd[cmd.index("--cwd") + 1])
                        if not _wt.exists() and _m != "ws_record_id":
                            _git(repo, "worktree", "add", "-b", _br, str(_wt), sha_m)
                        if _m == "single_wrapped_other":
                            out_j = json.dumps(
                                {
                                    "type": "single",
                                    "data": {"type": "workspace_ready", "workspacePath": str(self.base / "elsewhere_1")},
                                }
                            )
                        elif _m == "progress_stage_other":
                            out_j = json.dumps(
                                {
                                    "type": "progress",
                                    "stage": "workspace_ready",
                                    "workspacePath": str(self.base / "elsewhere_2"),
                                }
                            )
                        elif _m == "status_failed":
                            out_j = json.dumps({"type": "workspace_ready", "status": "failed", "worktreePath": str(_wt)})
                        else:
                            out_j = json.dumps(
                                {"type": "workspace_ready", "id": "ws-record-1", "workspacePath": str(self.base / "elsewhere_ws")}
                            )
                        return subprocess.CompletedProcess(cmd, 1, stdout=out_j, stderr="Error: AGENT_CREATE_FAILED: transient")
                    if cmd[1] == "delete":
                        deletes7.append(cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            fc7 = mock.MagicMock()
            fc7.node_id = "dev-laptop"
            fc7.report_task_progress.return_value = {"ok": True}
            fc7.read_board.return_value = {"head": 1, "messages": []}
            fc7.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_m},
                "members": [{"name": m7, "state": "working", "active_task_id": f"tsk_v7_{idx7}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d7 = matrix_swarmd.MatrixSwarmDaemon(fc7)
            d7._cleanup_state_path = self.base / f"ledger_v7_{idx7}.json"
            d7._report_result = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run7), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value=None):
                d7.execute_task(
                    {
                        "task_id": f"tsk_v7_{idx7}",
                        "task_seq": 1,
                        "swarm_id": sw7,
                        "member_name": m7,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": m7,
                            "role": "author",
                            "workspace_mode": "worktree",
                            "owned_paths": ["m.py"],
                            "repo_root": str(repo),
                            "base_commit": sha_m,
                            "branch_name": br7,
                            "driver": "paseo",
                            "provider_model": "antigravity/gemini-4-neon-xhigh",
                            "brief": f"V7 case {mode7}",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                        },
                    }
                )
            rep7 = d7._report_result.call_args.kwargs
            self.assertEqual(rep7["status"], "failed", f"mode={mode7}")
            self.assertNotEqual(rep7.get("driver_session_id"), "ws-record-1", f"mode={mode7}")
            self.assertEqual(rep7.get("data", {}).get("pending_cleanup_targets") or [], [], f"mode={mode7}")
            if mode7 != "ws_record_id":
                self.assertEqual(cwds7, [str(repo)], f"mode={mode7}")

            fc7.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo)},
                "members": [{"name": m7, "state": "killed", "active_task_id": f"tsk_v7_k{idx7}"}],
            }
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run7):
                d7.execute_task(
                    {
                        "task_id": f"tsk_v7_k{idx7}",
                        "task_seq": 2,
                        "swarm_id": sw7,
                        "member_name": m7,
                        "action": "kill_worker",
                        "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
                    }
                )
            self.assertNotIn("ws-record-1", deletes7, f"mode={mode7}")
            if mode7 != "ws_record_id":
                self.assertTrue(wt7.is_dir(), f"mode={mode7}")
                self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br7), f"mode={mode7}")

        # 2) #200-2: 旧 R2 无 workspace_mode，repo_root 为符号链接而 worktree_path 为同一主仓真实路径 -> cwd_invalid 降级必须同时清掉路径与分支！
        r2_real = self.base / "v7_r2_real_dir"
        r2_real.mkdir()
        _git(r2_real, "init")
        _git(r2_real, "config", "user.email", "test@example.com")
        _git(r2_real, "config", "user.name", "Test")
        (r2_real / "f.txt").write_text("r2\n", encoding="utf-8")
        _git(r2_real, "add", "f.txt")
        _git(r2_real, "commit", "-m", "r2")
        r2_sha_v7 = _git(r2_real, "rev-parse", "HEAD")
        r2_sym_br = "swarm/swm_v7_sym/r2_keep_br"
        _git(r2_real, "branch", r2_sym_br, r2_sha_v7)
        r2_link = self.base / "v7_r2_symlink"
        os.symlink(str(r2_real), str(r2_link))
        self.assertTrue(os.path.samefile(str(r2_real), str(r2_link)))

        fc_sym = mock.MagicMock()
        fc_sym.node_id = "dev-laptop"
        fc_sym.report_task_progress.return_value = {"ok": True}
        fc_sym.read_board.return_value = {"head": 1, "messages": []}
        fc_sym.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_m},
            "members": [{"name": "m_sym", "state": "working", "active_task_id": "tsk_sym_sp"}],
        }
        ledger_sym = self.base / "ledger_v7_sym.json"
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d_sym = matrix_swarmd.MatrixSwarmDaemon(fc_sym)
        d_sym._cleanup_state_path = ledger_sym
        d_sym._report_result = mock.MagicMock()
        d_sym._add_persisted_pending_target(
            "swm_v7_sym",
            "m_sym",
            {
                "driver": "paseo",
                "driver_session_id": "sid_sym_shared",
                "worktree_path": str(r2_real.resolve()),
                "branch_name": r2_sym_br,
                "repo_root": str(r2_link),
                "origin_task_id": "old_untracked_r2_tid",
            },
        )
        d_sym._remove_persisted_pending_sid(
            "swm_v7_sym",
            "m_sym",
            "sid_sym_shared",
            driver="paseo",
            preserve_uncleaned_worktrees=True,
        )
        self.assertEqual(d_sym._get_persisted_pending_list("swm_v7_sym", "m_sym"), [])

        # 3) #200-3: 双线程让 A 在 _replace_provisional_pending_target 读完 _get_persisted_pending_list 后暂停，B 调 _add_persisted_pending_target 写入另一待清工作树 -> 席位账本锁确保交错后重启读回同时含 A 与 B！
        fc_conc = mock.MagicMock()
        fc_conc.node_id = "dev-laptop"
        ledger_conc = self.base / "ledger_v7_conc.json"
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d_conc = matrix_swarmd.MatrixSwarmDaemon(fc_conc)
        d_conc._cleanup_state_path = ledger_conc

        d_conc._add_persisted_pending_target(
            "swm_v7_lck",
            "m_lck",
            {
                "driver": "paseo",
                "driver_session_id": "sid_A",
                "worktree_path": None,
                "branch_name": None,
                "repo_root": str(repo),
                "origin_task_id": "tid_A",
            },
        )
        orig_get_list = d_conc._get_persisted_pending_list
        a_read_done = threading.Event()
        allow_a_continue = threading.Event()
        hook_armed = {"first": True}

        def _hooked_get_list(s_id: str, m_nm: str):
            res_l = orig_get_list(s_id, m_nm)
            if hook_armed["first"] and threading.current_thread().name == "ThreadA-Replace":
                hook_armed["first"] = False
                a_read_done.set()
                allow_a_continue.wait(timeout=0.35)
            return res_l

        wt_a_str = str(repo / ".swarm" / "worktrees" / "swm_v7_lck" / "m_lck_A")
        wt_b_str = str(r2_real / ".swarm" / "worktrees" / "swm_v7_lck" / "m_lck_B")

        def _thread_a_replace() -> None:
            d_conc._replace_provisional_pending_target(
                "swm_v7_lck",
                "m_lck",
                origin_task_id="tid_A",
                provisional_repo_root=str(repo),
                target={
                    "driver": "paseo",
                    "driver_session_id": "sid_A",
                    "worktree_path": wt_a_str,
                    "branch_name": "swarm/swm_v7_lck/a",
                    "repo_root": str(repo),
                    "workspace_mode": "worktree",
                    "origin_task_id": "tid_A",
                },
            )

        def _thread_b_add() -> None:
            a_read_done.wait(timeout=2.0)
            d_conc._add_persisted_pending_target(
                "swm_v7_lck",
                "m_lck",
                {
                    "driver": "cli",
                    "driver_session_id": "",
                    "worktree_path": wt_b_str,
                    "branch_name": "swarm/swm_v7_lck/b",
                    "repo_root": str(r2_real),
                    "workspace_mode": "worktree",
                    "origin_task_id": "tid_B",
                },
            )

        with mock.patch.object(d_conc, "_get_persisted_pending_list", side_effect=_hooked_get_list):
            th_a = threading.Thread(target=_thread_a_replace, name="ThreadA-Replace")
            th_b = threading.Thread(target=_thread_b_add, name="ThreadB-Add")
            th_a.start()
            self.assertTrue(a_read_done.wait(timeout=2.0))
            th_b.start()
            # Thread B 因席位账本锁等待 Thread A 完成落盘，随后放行 Thread A
            time.sleep(0.06)
            allow_a_continue.set()
            th_a.join(timeout=3.0)
            th_b.join(timeout=3.0)

        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d_conc_restarted = matrix_swarmd.MatrixSwarmDaemon(fc_conc)
        d_conc_restarted._cleanup_state_path = ledger_conc
        reloaded = d_conc_restarted._get_persisted_pending_list("swm_v7_lck", "m_lck")
        self.assertEqual(len(reloaded), 2)
        self.assertTrue(any(x.get("driver_session_id") == "sid_A" and x.get("worktree_path") == wt_a_str for x in reloaded))
        self.assertTrue(any(x.get("worktree_path") == wt_b_str and x.get("branch_name") == "swarm/swm_v7_lck/b" for x in reloaded))

    def test_v8_error_stage_ready_truncated_outer_json_agent_id_vs_record_id_and_cleanup_worktree_alias_guard(self) -> None:
        """#203-1..3 + P2: type=error+stage=workspace_ready 绝不认领并发干净目录；TimeoutExpired 缺末尾 `}` 的 workspace_ready 残片不降入内层登记 ws-record-1；agent_created 同带 id=workspaceId 与不同 agentId 精确取 agentId 且身份矛盾走 nonce 对账；cleanup_worktree 同主仓别名在 strict=False/True 均阻断 branch -D；完整席位分支参与 worktree 归属复核。"""
        orig_sub_run = subprocess.run
        repo = self.base / "v8_repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "core.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", "core.py")
        _git(repo, "commit", "-m", "init")
        sha_v8 = _git(repo, "rev-parse", "HEAD")

        # 1) #203-1: {"type":"error","stage":"workspace_ready","message":"provision failed","path": cand_wt}（无 status 字段）
        # 首轮期间并发出现同名干净目录 cand_wt -> 绝不能认领复用，kill(force=false) 绝不能触发 worktree remove --force 或 branch -D！
        sw8_1 = "swm_v8_err_stage"
        m8_1 = "author_e1"
        br8_1 = f"swarm/{sw8_1}/{m8_1}"
        cand_wt8 = self.base / "v8_paseo_worktrees" / matrix_swarmd.compute_paseo_worktree_slug(sw8_1, m8_1)
        cand_wt8.parent.mkdir(parents=True)
        run_cwds_8_1: list[str] = []

        def _run_err_stage_ready(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                run_cwds_8_1.append(cmd[cmd.index("--cwd") + 1])
                if not cand_wt8.exists():
                    _git(repo, "worktree", "add", "-b", br8_1, str(cand_wt8), sha_v8)
                err_ev = json.dumps(
                    {
                        "type": "error",
                        "stage": "workspace_ready",
                        "message": "provision failed",
                        "path": str(cand_wt8),
                    }
                )
                return subprocess.CompletedProcess(cmd, 1, stdout=err_ev, stderr="Error: AGENT_CREATE_FAILED: transient")
            return orig_sub_run(cmd, *a, **kw)

        self.assertEqual(
            matrix_swarmd._extract_paseo_workspace_creation_evidence(
                json.dumps(
                    {
                        "type": "error",
                        "stage": "workspace_ready",
                        "message": "provision failed",
                        "path": str(cand_wt8),
                    }
                )
            ),
            (False, ""),
        )

        fc8_1 = mock.MagicMock()
        fc8_1.node_id = "dev-laptop"
        fc8_1.report_task_progress.return_value = {"ok": True}
        fc8_1.read_board.return_value = {"head": 1, "messages": []}
        fc8_1.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_v8},
            "members": [{"name": m8_1, "state": "working", "active_task_id": "tsk_v8_1"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d8_1 = matrix_swarmd.MatrixSwarmDaemon(fc8_1)
        d8_1._cleanup_state_path = self.base / "ledger_v8_1.json"
        d8_1._report_result = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_err_stage_ready), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value=None):
            d8_1.execute_task(
                {
                    "task_id": "tsk_v8_1",
                    "task_seq": 1,
                    "swarm_id": sw8_1,
                    "member_name": m8_1,
                    "action": "spawn_worker",
                    "params": {
                        "member_name": m8_1,
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["core.py"],
                        "repo_root": str(repo),
                        "base_commit": sha_v8,
                        "branch_name": br8_1,
                        "driver": "paseo",
                        "provider_model": "antigravity/gemini-4-neon-xhigh",
                        "brief": "V8 #203-1 error+workspace_ready",
                        "_paseo_spawn_retry_backoff_sec": 0.01,
                    },
                }
            )
        self.assertEqual(run_cwds_8_1, [str(repo)])
        rep8_1 = d8_1._report_result.call_args.kwargs
        self.assertEqual(rep8_1["status"], "failed")
        self.assertEqual(rep8_1.get("data", {}).get("pending_cleanup_targets") or [], [])

        fc8_1.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo)},
            "members": [{"name": m8_1, "state": "killed", "active_task_id": "tsk_v8_1_kill"}],
        }
        d8_1.execute_task(
            {
                "task_id": "tsk_v8_1_kill",
                "task_seq": 2,
                "swarm_id": sw8_1,
                "member_name": m8_1,
                "action": "kill_worker",
                "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
            }
        )
        self.assertTrue(cand_wt8.is_dir())
        self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br8_1))

        # P2: 即使目录名等于目标 slug 且基线 SHA 一致，若检出分支不是当前完整席位 expected_branch，is_pristine_provisioned_worktree 也必须拒绝！
        self.assertFalse(
            matrix_swarmd.GitWorktreeManager.is_pristine_provisioned_worktree(
                str(cand_wt8),
                sw8_1,
                m8_1,
                expected_base_commit=sha_v8,
                repo_root=str(repo),
                expected_branch=f"swarm/{sw8_1}/other_long_seat_identity",
            )
        )
        self.assertTrue(
            matrix_swarmd.GitWorktreeManager.is_pristine_provisioned_worktree(
                str(cand_wt8),
                sw8_1,
                m8_1,
                expected_base_commit=sha_v8,
                repo_root=str(repo),
                expected_branch=br8_1,
            )
        )

        # 2) #203-2a: TimeoutExpired.output 为 `{"type":"workspace_ready","data":{"id":"ws-record-1","cwd":"..."}}` 去掉最末一个 `}`
        # 绝不能降入内层 `{` 把 ws-record-1 当作 agent ID 登记或后续 delete(ws-record-1)！
        truncated_ws_out = '{"type":"workspace_ready","data":{"id":"ws-record-1","cwd":"' + str(repo) + '"}'
        self.assertEqual(matrix_swarmd.PaseoWorkerDriver._try_extract_json_spawn_receipt(truncated_ws_out), ("", ""))
        self.assertEqual(
            matrix_swarmd.PaseoWorkerDriver._try_extract_json_spawn_receipt_with_status(truncated_ws_out),
            ("", "", True),
        )
        deleted_8_2: list[str] = []

        def _timeout_truncated_ws(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    raise subprocess.TimeoutExpired(cmd, 60.0, output=truncated_ws_out, stderr="")
                if cmd[1] == "ls":
                    return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                if cmd[1] == "delete":
                    deleted_8_2.append(cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        fc8_2 = mock.MagicMock()
        fc8_2.node_id = "dev-laptop"
        fc8_2.report_task_progress.return_value = {"ok": True}
        fc8_2.read_board.return_value = {"head": 1, "messages": []}
        fc8_2.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_v8},
            "members": [{"name": "v_trunc", "state": "working", "active_task_id": "tsk_v8_2"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d8_2 = matrix_swarmd.MatrixSwarmDaemon(fc8_2)
        d8_2._cleanup_state_path = self.base / "ledger_v8_2.json"
        d8_2._report_result = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_timeout_truncated_ws), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"):
            d8_2.execute_task(
                {
                    "task_id": "tsk_v8_2",
                    "task_seq": 1,
                    "swarm_id": "swm_v8_trunc",
                    "member_name": "v_trunc",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "v_trunc",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Truncated outer JSON test",
                    },
                }
            )
        rep8_2 = d8_2._report_result.call_args.kwargs
        self.assertEqual(rep8_2["status"], "failed")
        self.assertNotEqual(rep8_2.get("driver_session_id"), "ws-record-1")
        self.assertEqual(rep8_2.get("data", {}).get("pending_cleanup_targets") or [], [])

        fc8_2.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo)},
            "members": [{"name": "v_trunc", "state": "killed", "active_task_id": "tsk_v8_2_kill"}],
        }
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_timeout_truncated_ws):
            d8_2.execute_task(
                {
                    "task_id": "tsk_v8_2_kill",
                    "task_seq": 2,
                    "swarm_id": "swm_v8_trunc",
                    "member_name": "v_trunc",
                    "action": "kill_worker",
                    "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "inherit"},
                }
            )
        self.assertNotIn("ws-record-1", deleted_8_2)

        # 3) #203-2b: agent_created 同带 id=workspaceId 与不同的 agentId -> 精确提取 agentId；若 id 与 agentId 无解释身份矛盾 -> 走 spawn_nonce 对账！
        ev_ws_plus_ag = json.dumps(
            {
                "type": "agent_created",
                "id": "ws-rec-99",
                "workspaceId": "ws-rec-99",
                "agentId": "ag-real-777",
                "cwd": str(repo),
            }
        )
        self.assertEqual(matrix_swarmd._extract_paseo_id(json.loads(ev_ws_plus_ag)), "ag-real-777")
        self.assertEqual(
            matrix_swarmd.PaseoWorkerDriver._try_extract_json_spawn_receipt_with_status(ev_ws_plus_ag),
            ("ag-real-777", str(repo), False),
        )

        ev_conflict_ids = json.dumps(
            {
                "type": "agent_created",
                "id": "unexplained-other-id",
                "agentId": "ag-candidate-2",
                "cwd": str(repo),
            }
        )
        self.assertEqual(matrix_swarmd._extract_paseo_id(json.loads(ev_conflict_ids)), "")
        self.assertEqual(
            matrix_swarmd.PaseoWorkerDriver._try_extract_json_spawn_receipt_with_status(ev_conflict_ids),
            ("", "", True),
        )

        captured_nonce_8: dict[str, str] = {}

        def _conflict_reconciled_by_nonce(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    for arg_s in cmd:
                        if isinstance(arg_s, str) and arg_s.startswith("MATRIX_SWARM_SPAWN_NONCE="):
                            captured_nonce_8["nonce"] = arg_s.split("=", 1)[1]
                    return subprocess.CompletedProcess(cmd, 0, stdout=ev_conflict_ids, stderr="")
                if cmd[1] == "ls":
                    n_v = captured_nonce_8["nonce"]
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps(
                            [
                                {
                                    "id": "ag-nonce-verified",
                                    "title": f"[swm_v8_conf] @v_conf [{n_v}]",
                                    "cwd": str(repo),
                                    "env": {"MATRIX_SWARM_SPAWN_NONCE": n_v},
                                }
                            ]
                        ),
                        stderr="",
                    )
            return orig_sub_run(cmd, *a, **kw)

        drv8 = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", {})
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_conflict_reconciled_by_nonce):
            sp_conf_res = drv8.spawn(
                "swm_v8_conf",
                {"member_name": "v_conf", "role": "verifier", "workspace_mode": "inherit", "repo_root": str(repo)},
                "Verify conflict falls back to nonce reconciliation",
                resolved_cwd=str(repo),
            )
        self.assertEqual(sp_conf_res["driver_session_id"], "ag-nonce-verified")

        # 4) #203-3 (SDK cleanup_worktree 直接调用): worktree_path 与 repo_root 为同主仓符号链接别名时，strict=False 与 strict=True 均绝不调用 branch -D！
        keep_br_alias = "swarm/swm_v8_alias/keep_main_branch"
        _git(repo, "branch", keep_br_alias, sha_v8)
        repo_sym_alias = self.base / "v8_repo_symlink_alias"
        os.symlink(str(repo), str(repo_sym_alias))
        git_branch_d_calls: list[list[str]] = []
        orig_cls_run_git = matrix_swarmd.GitWorktreeManager._run_git

        def _spy_run_git(cwd_g: str, *g_args: str, **g_kw):
            if len(g_args) >= 2 and g_args[0] == "branch" and g_args[1] == "-D":
                git_branch_d_calls.append(list(g_args))
            return orig_cls_run_git(cwd_g, *g_args, **g_kw)

        for strict_flag in (False, True):
            prog8: dict[str, bool] = {}
            with mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_spy_run_git):
                matrix_swarmd.GitWorktreeManager.cleanup_worktree(
                    str(repo_sym_alias),
                    worktree_path=str(repo.resolve()),
                    branch_name=keep_br_alias,
                    strict=strict_flag,
                    progress_out=prog8,
                )
            self.assertEqual(git_branch_d_calls, [])
            self.assertTrue(prog8.get("dir_cleaned"))
            self.assertTrue(prog8.get("branch_cleaned"))
            self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), keep_br_alias))

    def test_v9_snapshot_race_timeout_ws_status_failed_record_id_array_truncation_and_unconfirmed_no_retry(self) -> None:
        """#206-1..4: daemon 与 driver 两次建树前快照冲突/第二次探测失败绝不外层重认领；status=timed_out 与 code=WORKSPACE_CREATE_TIMEOUT 阻断创建证据；failed=true 错误记录 ID、Id/id 冲突及缺末尾 `]` 数组残片绝不登记删除；rc=1 身份不明且 ls=[] 严格 1 run + 1 ls 失败不重试不降级 CLI。"""
        orig_sub_run = subprocess.run
        repo = self.base / "v9_repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "app.py").write_text("v = 9\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", "init")
        sha_v9 = _git(repo, "rev-parse", "HEAD")

        # 1) #206-1: daemon 首次查无分支，driver 第二次查时精确 slug 干净工作树已在首次 run 前存在（以及第二次探测失败）-> 外层绝不重认领，symbolic-ref 0 次，kill 绝不删树/删分支！
        for sub_mode in ("appeared_before_driver_probe", "second_probe_failed"):
            sw9_1 = f"swm_v9_s1_{sub_mode}"
            m9_1 = "author_snap"
            br9_1 = f"swarm/{sw9_1}/{m9_1}"
            wt9_1 = self.base / f"v9_worktrees_{sub_mode}" / matrix_swarmd.compute_paseo_worktree_slug(sw9_1, m9_1)
            wt9_1.parent.mkdir(parents=True)
            orig_probe_wt = matrix_swarmd.GitWorktreeManager.probe_registered_branch_worktree
            probe_wt_calls = {"n": 0}
            sym_ref_calls = {"n": 0}
            orig_run_git_9 = matrix_swarmd.GitWorktreeManager._run_git

            def _hooked_probe_wt(rp_s: str, br_s: str, _sm=sub_mode, _wt=wt9_1, _br=br9_1):
                probe_wt_calls["n"] += 1
                if probe_wt_calls["n"] == 2:
                    if not _wt.exists():
                        _git(repo, "worktree", "add", "-b", _br, str(_wt), sha_v9)
                    if _sm == "second_probe_failed":
                        return (False, None)
                return orig_probe_wt(rp_s, br_s)

            def _spy_git_9(cwd_s: str, *g_args: str, **g_kw):
                if g_args and g_args[0] == "symbolic-ref":
                    sym_ref_calls["n"] += 1
                return orig_run_git_9(cwd_s, *g_args, **g_kw)

            def _paseo_agent_fail_no_receipt(cmd, *a, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: AGENT_CREATE_FAILED: transient")
                return orig_sub_run(cmd, *a, **kw)

            fc9_1 = mock.MagicMock()
            fc9_1.node_id = "dev-laptop"
            fc9_1.report_task_progress.return_value = {"ok": True}
            fc9_1.read_board.return_value = {"head": 1, "messages": []}
            fc9_1.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v9},
                "members": [{"name": m9_1, "state": "working", "active_task_id": f"tsk_v9_1_{sub_mode}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d9_1 = matrix_swarmd.MatrixSwarmDaemon(fc9_1)
            d9_1._cleanup_state_path = self.base / f"ledger_v9_1_{sub_mode}.json"
            d9_1._report_result = mock.MagicMock()
            cli_spy_9_1 = mock.MagicMock()

            with mock.patch.object(matrix_swarmd.GitWorktreeManager, "probe_registered_branch_worktree", side_effect=_hooked_probe_wt), \
                 mock.patch.object(matrix_swarmd.GitWorktreeManager, "_run_git", side_effect=_spy_git_9), \
                 mock.patch("matrix_swarmd.subprocess.run", side_effect=_paseo_agent_fail_no_receipt), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/agy"), \
                 mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy_9_1):
                d9_1.execute_task(
                    {
                        "task_id": f"tsk_v9_1_{sub_mode}",
                        "task_seq": 1,
                        "swarm_id": sw9_1,
                        "member_name": m9_1,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": m9_1,
                            "role": "author",
                            "workspace_mode": "worktree",
                            "owned_paths": ["app.py"],
                            "repo_root": str(repo),
                            "base_commit": sha_v9,
                            "branch_name": br9_1,
                            "driver": "paseo",
                            "provider_model": "antigravity/gemini-4-neon-xhigh",
                            "brief": f"Snapshot conflict {sub_mode}",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                        },
                    }
                )
            self.assertEqual(sym_ref_calls["n"], 0, f"sub_mode={sub_mode}")
            cli_spy_9_1.assert_not_called()
            rep9_1 = d9_1._report_result.call_args.kwargs
            self.assertEqual(rep9_1["status"], "failed", f"sub_mode={sub_mode}")
            self.assertEqual(rep9_1.get("data", {}).get("pending_cleanup_targets") or [], [], f"sub_mode={sub_mode}")

            fc9_1.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo)},
                "members": [{"name": m9_1, "state": "killed", "active_task_id": f"tsk_v9_1_k_{sub_mode}"}],
            }
            d9_1.execute_task(
                {
                    "task_id": f"tsk_v9_1_k_{sub_mode}",
                    "task_seq": 2,
                    "swarm_id": sw9_1,
                    "member_name": m9_1,
                    "action": "kill_worker",
                    "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
                }
            )
            self.assertTrue(wt9_1.is_dir(), f"sub_mode={sub_mode}")
            self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br9_1), f"sub_mode={sub_mode}")

        # 2) #206-2: rc=1, stderr="", type=progress, stage=workspace_ready, path=cand_wt 分别附 status=timed_out 与 code=WORKSPACE_CREATE_TIMEOUT -> 均绝不认领或删除！
        for idx9_2, extra_kv in enumerate(({"status": "timed_out"}, {"code": "WORKSPACE_CREATE_TIMEOUT"}), start=1):
            sw9_2 = f"swm_v9_to_{idx9_2}"
            m9_2 = "author_to"
            br9_2 = f"swarm/{sw9_2}/{m9_2}"
            wt9_2 = self.base / f"v9_to_worktrees_{idx9_2}" / matrix_swarmd.compute_paseo_worktree_slug(sw9_2, m9_2)
            wt9_2.parent.mkdir(parents=True)
            payload_to = json.dumps({"type": "progress", "stage": "workspace_ready", "path": str(wt9_2), **extra_kv})
            self.assertEqual(matrix_swarmd._extract_paseo_workspace_creation_evidence(payload_to), (False, ""))

            def _run_ws_timeout(cmd, *a, _wt=wt9_2, _br=br9_2, _pl=payload_to, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo" and cmd[1] == "run":
                    if not _wt.exists():
                        _git(repo, "worktree", "add", "-b", _br, str(_wt), sha_v9)
                    return subprocess.CompletedProcess(cmd, 1, stdout=_pl, stderr="")
                return orig_sub_run(cmd, *a, **kw)

            fc9_2 = mock.MagicMock()
            fc9_2.node_id = "dev-laptop"
            fc9_2.report_task_progress.return_value = {"ok": True}
            fc9_2.read_board.return_value = {"head": 1, "messages": []}
            fc9_2.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v9},
                "members": [{"name": m9_2, "state": "working", "active_task_id": f"tsk_v9_2_{idx9_2}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d9_2 = matrix_swarmd.MatrixSwarmDaemon(fc9_2)
            d9_2._cleanup_state_path = self.base / f"ledger_v9_2_{idx9_2}.json"
            d9_2._report_result = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_ws_timeout), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value=None):
                d9_2.execute_task(
                    {
                        "task_id": f"tsk_v9_2_{idx9_2}",
                        "task_seq": 1,
                        "swarm_id": sw9_2,
                        "member_name": m9_2,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": m9_2,
                            "role": "author",
                            "workspace_mode": "worktree",
                            "owned_paths": ["app.py"],
                            "repo_root": str(repo),
                            "base_commit": sha_v9,
                            "branch_name": br9_2,
                            "driver": "paseo",
                            "provider_model": "antigravity/gemini-4-neon-xhigh",
                            "brief": f"WS timeout {extra_kv}",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                        },
                    }
                )
            rep9_2 = d9_2._report_result.call_args.kwargs
            self.assertEqual(rep9_2["status"], "failed")
            self.assertEqual(rep9_2.get("data", {}).get("pending_cleanup_targets") or [], [])
            fc9_2.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo)},
                "members": [{"name": m9_2, "state": "killed", "active_task_id": f"tsk_v9_2_k_{idx9_2}"}],
            }
            d9_2.execute_task(
                {
                    "task_id": f"tsk_v9_2_k_{idx9_2}",
                    "task_seq": 2,
                    "swarm_id": sw9_2,
                    "member_name": m9_2,
                    "action": "kill_worker",
                    "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
                }
            )
            self.assertTrue(wt9_2.is_dir())
            self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br9_2))

        # 3) #206-3:
        # ① single.data 带 failed=true, code=AGENT_CREATE_FAILED, id=err-record-1, Cwd -> 绝不登记或 delete(err-record-1)
        # ② 同一对象 Id="first", id="second" -> 判定身份矛盾 ("", "", True)
        # ③ TimeoutExpired.output 为缺末尾 `]` 的 `[{"id":"rec-1","cwd":"..."}` -> 判定残缺 ("", "", True)，绝不登记或 delete(rec-1)
        failed_single_rec = json.dumps(
            {
                "type": "single",
                "data": {
                    "failed": True,
                    "code": "AGENT_CREATE_FAILED",
                    "id": "err-record-1",
                    "Cwd": str(repo),
                },
            }
        )
        self.assertEqual(matrix_swarmd._extract_paseo_id(json.loads(failed_single_rec)), "")
        self.assertEqual(
            matrix_swarmd.PaseoWorkerDriver._try_extract_json_spawn_receipt_with_status(failed_single_rec),
            ("", "", False),
        )

        dual_case_id_rec = json.dumps({"Id": "first", "id": "second", "Cwd": str(repo)})
        self.assertEqual(matrix_swarmd._extract_paseo_id(json.loads(dual_case_id_rec)), "")
        self.assertEqual(
            matrix_swarmd.PaseoWorkerDriver._try_extract_json_spawn_receipt_with_status(dual_case_id_rec),
            ("", "", True),
        )

        trunc_arr_out = '[{"id":"rec-1","cwd":"' + str(repo) + '"}'
        self.assertEqual(
            matrix_swarmd.PaseoWorkerDriver._try_extract_json_spawn_receipt_with_status(trunc_arr_out),
            ("", "", True),
        )

        deleted_9_3: list[str] = []
        for idx9_3, mode9_3 in enumerate(("failed_single", "trunc_array_timeout"), start=1):
            def _run9_3(cmd, *a, _m=mode9_3, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    if cmd[1] == "run":
                        if _m == "failed_single":
                            return subprocess.CompletedProcess(cmd, 1, stdout=failed_single_rec, stderr="")
                        raise subprocess.TimeoutExpired(cmd, 60.0, output=trunc_arr_out, stderr="")
                    if cmd[1] == "ls":
                        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                    if cmd[1] == "delete":
                        deleted_9_3.append(cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            fc9_3 = mock.MagicMock()
            fc9_3.node_id = "dev-laptop"
            fc9_3.report_task_progress.return_value = {"ok": True}
            fc9_3.read_board.return_value = {"head": 1, "messages": []}
            fc9_3.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v9},
                "members": [{"name": "v_e3", "state": "working", "active_task_id": f"tsk_9_3_{idx9_3}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d9_3 = matrix_swarmd.MatrixSwarmDaemon(fc9_3)
            d9_3._cleanup_state_path = self.base / f"ledger_9_3_{idx9_3}.json"
            d9_3._report_result = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run9_3), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value=None):
                d9_3.execute_task(
                    {
                        "task_id": f"tsk_9_3_{idx9_3}",
                        "task_seq": 1,
                        "swarm_id": f"swm_9_3_{idx9_3}",
                        "member_name": "v_e3",
                        "action": "spawn_worker",
                        "params": {
                            "member_name": "v_e3",
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(repo),
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": f"V9 #206-3 {mode9_3}",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                        },
                    }
                )
            fc9_3.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo)},
                "members": [{"name": "v_e3", "state": "killed", "active_task_id": f"tsk_9_3_k_{idx9_3}"}],
            }
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run9_3):
                d9_3.execute_task(
                    {
                        "task_id": f"tsk_9_3_k_{idx9_3}",
                        "task_seq": 2,
                        "swarm_id": f"swm_9_3_{idx9_3}",
                        "member_name": "v_e3",
                        "action": "kill_worker",
                        "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "inherit"},
                    }
                )
        self.assertEqual(deleted_9_3, [])

        # 4) #206-4: 身份不明（① id/agentId 冲突 ② JSON 截断 ③ agent_created 带不同 id 与 workspaceId 且无 agentId）
        # 在 rc=1 + ACP 瞬态错误 + ls=[] 时，必须严格执行 1 次 run + 1 次 ls 后立即失败，绝不二次 run，也绝不降级 CLI！
        unconf_cases = (
            json.dumps({"type": "agent_created", "id": "unexplained-1", "agentId": "ag-2", "cwd": str(repo)}),
            '{"type":"agent_created","data":{"agentId":"ag-cut"',
            json.dumps({"type": "agent_created", "id": "some-rec-id", "workspaceId": "ws-other-id", "cwd": str(repo)}),
        )
        for idx9_4, bad_out in enumerate(unconf_cases, start=1):
            paseo_ops_9_4: list[str] = []

            def _run9_4(cmd, *a, _out=bad_out, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    paseo_ops_9_4.append(cmd[1])
                    if cmd[1] == "run":
                        return subprocess.CompletedProcess(
                            cmd,
                            1,
                            stdout=_out,
                            stderr="Error: AGENT_CREATE_FAILED: ACP transient disconnect",
                        )
                    if cmd[1] == "ls":
                        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            fc9_4 = mock.MagicMock()
            fc9_4.node_id = "dev-laptop"
            fc9_4.report_task_progress.return_value = {"ok": True}
            fc9_4.read_board.return_value = {"head": 1, "messages": []}
            fc9_4.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v9},
                "members": [{"name": "v_u4", "state": "working", "active_task_id": f"tsk_9_4_{idx9_4}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d9_4 = matrix_swarmd.MatrixSwarmDaemon(fc9_4)
            d9_4._cleanup_state_path = self.base / f"ledger_9_4_{idx9_4}.json"
            d9_4._report_result = mock.MagicMock()
            cli_spy_9_4 = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run9_4), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/codex"), \
                 mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy_9_4):
                d9_4.execute_task(
                    {
                        "task_id": f"tsk_9_4_{idx9_4}",
                        "task_seq": 1,
                        "swarm_id": f"swm_9_4_{idx9_4}",
                        "member_name": "v_u4",
                        "action": "spawn_worker",
                        "params": {
                            "member_name": "v_u4",
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(repo),
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": f"V9 #206-4 case {idx9_4}",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                        },
                    }
                )
            self.assertEqual(paseo_ops_9_4, ["run", "ls"], f"case={idx9_4}")
            cli_spy_9_4.assert_not_called()
            self.assertEqual(d9_4._report_result.call_args.kwargs["status"], "failed", f"case={idx9_4}")

    def test_v10_session_return_unowned_wt_mixed_array_truncation_wrapped_agent_created_and_failed_ls_reconcile(self) -> None:
        """#209-1..4: 预查冲突时发起 run 前直接阻断且返回/对账拿到会话 ID 指向非归属目录时仅删会话不删目录分支；缺尾括号 `[null,{"id":"rec-1",...}` / 数字 / 布尔混合数组绝不误删 rec-1；外层 progress/event 包裹 agent_created 冲突统一 1 run + 1 ls + 0 CLI；ls 唯一命中 Status=failed 保留工作树与会话待清且任务报失败，同 nonce 1 idle + 1 failed 判 ambiguous。"""
        orig_sub_run = subprocess.run
        repo = self.base / "v10_repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "f.py").write_text("v = 10\n", encoding="utf-8")
        _git(repo, "add", "f.py")
        _git(repo, "commit", "-m", "init")
        sha_v10 = _git(repo, "rev-parse", "HEAD")

        # 1) #209-1:
        # ① 首次查无、第二次查到非本席位已登记目录：真实驱动在发起 `paseo run` 前即直接阻断（0 次 run），绝不入账或删除！
        # ② 即便驱动层返回有效会话 ID + 非本席位目录（模拟正常回执或 nonce 对账拿到会话 ID 指向非本席位目录）：外层也拒绝认领目录与分支，仅调用 delete(新会话 ID)，kill(force=false) 0 次 worktree remove / branch -D！
        sw10_1 = "swm_v10_unowned"
        m10_1 = "author_u1"
        br10_1 = f"swarm/{sw10_1}/{m10_1}"
        wt10_1 = self.base / "v10_unowned_worktrees" / matrix_swarmd.compute_paseo_worktree_slug(sw10_1, m10_1)
        wt10_1.parent.mkdir(parents=True)
        orig_probe_wt_10 = matrix_swarmd.GitWorktreeManager.probe_registered_branch_worktree
        probe_cnt_10 = {"n": 0}
        paseo_runs_10_1: list[list[str]] = []

        def _probe_2nd_sees_unowned(rp_s: str, br_s: str):
            probe_cnt_10["n"] += 1
            if probe_cnt_10["n"] == 2 and not wt10_1.exists():
                _git(repo, "worktree", "add", "-b", br10_1, str(wt10_1), sha_v10)
            return orig_probe_wt_10(rp_s, br_s)

        def _spy_paseo_10_1(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    paseo_runs_10_1.append(list(cmd))
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": "p_should_not_run", "Cwd": str(wt10_1)}),
                        stderr="",
                    )
            return orig_sub_run(cmd, *a, **kw)

        fc10_1 = mock.MagicMock()
        fc10_1.node_id = "dev-laptop"
        fc10_1.report_task_progress.return_value = {"ok": True}
        fc10_1.read_board.return_value = {"head": 1, "messages": []}
        fc10_1.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_v10},
            "members": [{"name": m10_1, "state": "working", "active_task_id": "tsk_10_1a"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d10_1 = matrix_swarmd.MatrixSwarmDaemon(fc10_1)
        d10_1._cleanup_state_path = self.base / "ledger_10_1.json"
        d10_1._report_result = mock.MagicMock()
        with mock.patch.object(matrix_swarmd.GitWorktreeManager, "probe_registered_branch_worktree", side_effect=_probe_2nd_sees_unowned), \
             mock.patch("matrix_swarmd.subprocess.run", side_effect=_spy_paseo_10_1):
            d10_1.execute_task(
                {
                    "task_id": "tsk_10_1a",
                    "task_seq": 1,
                    "swarm_id": sw10_1,
                    "member_name": m10_1,
                    "action": "spawn_worker",
                    "params": {
                        "member_name": m10_1,
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["f.py"],
                        "repo_root": str(repo),
                        "base_commit": sha_v10,
                        "branch_name": br10_1,
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Pre-run block check",
                    },
                }
            )
        self.assertEqual(paseo_runs_10_1, [])
        self.assertEqual(d10_1._report_result.call_args.kwargs["status"], "failed")
        self.assertEqual(d10_1._report_result.call_args.kwargs.get("data", {}).get("pending_cleanup_targets") or [], [])

        # ② 纵深防御：模拟 spawn 返回了新会话 ID + 该非归属目录（且 workspace_state 标记预查未确认不存在），外层必须仅 delete 该新会话 ID，绝不把目录或分支入账，后续 kill 绝不删树/删分支！
        deleted_sids_10_1b: list[str] = []

        def _fake_spawn_returning_unowned_wt(*_a, **kw):
            ws_st = kw.get("workspace_state")
            if isinstance(ws_st, dict):
                ws_st["driver_checked"] = True
                ws_st["pre_absence_confirmed"] = False
                ws_st["pre_reg_wt"] = str(wt10_1)
            on_sc = kw.get("on_session_created")
            if callable(on_sc):
                on_sc("p_new_on_unowned", str(wt10_1))
            return {"driver_session_id": "p_new_on_unowned", "worktree_path": str(wt10_1)}

        d10_1._report_result.reset_mock()
        fc10_1.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_v10},
            "members": [{"name": m10_1, "state": "working", "active_task_id": "tsk_10_1b"}],
        }
        with mock.patch.object(d10_1.paseo_driver, "spawn", side_effect=_fake_spawn_returning_unowned_wt), \
             mock.patch.object(d10_1.paseo_driver, "delete", side_effect=lambda s: deleted_sids_10_1b.append(s)):
            d10_1.execute_task(
                {
                    "task_id": "tsk_10_1b",
                    "task_seq": 2,
                    "swarm_id": sw10_1,
                    "member_name": m10_1,
                    "action": "spawn_worker",
                    "params": {
                        "member_name": m10_1,
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["f.py"],
                        "repo_root": str(repo),
                        "base_commit": sha_v10,
                        "branch_name": br10_1,
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Post-spawn ownership defense check",
                    },
                }
            )
        self.assertEqual(deleted_sids_10_1b, ["p_new_on_unowned"])
        self.assertEqual(d10_1._report_result.call_args.kwargs["status"], "failed")
        self.assertEqual(d10_1._report_result.call_args.kwargs.get("data", {}).get("pending_cleanup_targets") or [], [])

        fc10_1.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo)},
            "members": [{"name": m10_1, "state": "killed", "active_task_id": "tsk_10_1_kill"}],
        }
        d10_1.execute_task(
            {
                "task_id": "tsk_10_1_kill",
                "task_seq": 3,
                "swarm_id": sw10_1,
                "member_name": m10_1,
                "action": "kill_worker",
                "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
            }
        )
        self.assertTrue(wt10_1.is_dir())
        self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br10_1))

        # 2) #209-2: 缺尾括号的 `[null,{"id":"rec-1","cwd":"..."}`、`[123,{...}`、`[true,{...}` 均必须判为残缺 ("", "", True)，绝不误删 rec-1！
        for prefix_tok in ("null", "123", "true", "false", "-42.5"):
            trunc_mixed = f'[{prefix_tok},{{"id":"rec-1","cwd":"{repo}"}}'
            self.assertEqual(
                matrix_swarmd.PaseoWorkerDriver._try_extract_json_spawn_receipt_with_status(trunc_mixed),
                ("", "", True),
                f"prefix_tok={prefix_tok}",
            )
        # 同时确认真实行首普通日志标签 `[warn] ` 不误判残缺
        self.assertEqual(
            matrix_swarmd.PaseoWorkerDriver._try_extract_json_spawn_receipt_with_status(
                f'[warn] socket retry\n{{"Id":"ag-clean-1","Cwd":"{repo}"}}'
            ),
            ("ag-clean-1", str(repo), False),
        )

        deleted_10_2: list[str] = []

        def _run_trunc_null_arr(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    raise subprocess.TimeoutExpired(
                        cmd,
                        60.0,
                        output=f'[null,{{"id":"rec-1","cwd":"{repo}"}}',
                        stderr="",
                    )
                if cmd[1] == "ls":
                    return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                if cmd[1] == "delete":
                    deleted_10_2.append(cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        fc10_2 = mock.MagicMock()
        fc10_2.node_id = "dev-laptop"
        fc10_2.report_task_progress.return_value = {"ok": True}
        fc10_2.read_board.return_value = {"head": 1, "messages": []}
        fc10_2.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_v10},
            "members": [{"name": "v_m2", "state": "working", "active_task_id": "tsk_10_2"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d10_2 = matrix_swarmd.MatrixSwarmDaemon(fc10_2)
        d10_2._cleanup_state_path = self.base / "ledger_10_2.json"
        d10_2._report_result = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_trunc_null_arr):
            d10_2.execute_task(
                {
                    "task_id": "tsk_10_2",
                    "task_seq": 1,
                    "swarm_id": "swm_10_2",
                    "member_name": "v_m2",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "v_m2",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Truncated mixed array",
                    },
                }
            )
        fc10_2.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo)},
            "members": [{"name": "v_m2", "state": "killed", "active_task_id": "tsk_10_2_k"}],
        }
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_trunc_null_arr):
            d10_2.execute_task(
                {
                    "task_id": "tsk_10_2_k",
                    "task_seq": 2,
                    "swarm_id": "swm_10_2",
                    "member_name": "v_m2",
                    "action": "kill_worker",
                    "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "inherit"},
                }
            )
        self.assertEqual(deleted_10_2, [])

        # 3) #209-3: 外层 type=progress + stage=agent_created 与 type=event + data={type:agent_created,...} 包裹身份冲突，rc=1 + ACP 瞬态错误 + ls=[] -> 严格 1 run + 1 ls + 0 CLI！
        wrapped_conflicts = (
            json.dumps({"type": "progress", "stage": "agent_created", "id": "unexp-1", "agentId": "ag-2", "cwd": str(repo)}),
            json.dumps({"type": "event", "data": {"type": "agent_created", "id": "unexp-1", "agentId": "ag-2", "cwd": str(repo)}}),
        )
        for idx10_3, w_out in enumerate(wrapped_conflicts, start=1):
            ops_10_3: list[str] = []

            def _run_10_3(cmd, *a, _o=w_out, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    ops_10_3.append(cmd[1])
                    if cmd[1] == "run":
                        return subprocess.CompletedProcess(cmd, 1, stdout=_o, stderr="Error: AGENT_CREATE_FAILED: ACP transient")
                    if cmd[1] == "ls":
                        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            fc10_3 = mock.MagicMock()
            fc10_3.node_id = "dev-laptop"
            fc10_3.report_task_progress.return_value = {"ok": True}
            fc10_3.read_board.return_value = {"head": 1, "messages": []}
            fc10_3.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v10},
                "members": [{"name": "v_w3", "state": "working", "active_task_id": f"tsk_10_3_{idx10_3}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d10_3 = matrix_swarmd.MatrixSwarmDaemon(fc10_3)
            d10_3._cleanup_state_path = self.base / f"ledger_10_3_{idx10_3}.json"
            d10_3._report_result = mock.MagicMock()
            cli_spy_10_3 = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_10_3), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/codex"), \
                 mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy_10_3):
                d10_3.execute_task(
                    {
                        "task_id": f"tsk_10_3_{idx10_3}",
                        "task_seq": 1,
                        "swarm_id": f"swm_10_3_{idx10_3}",
                        "member_name": "v_w3",
                        "action": "spawn_worker",
                        "params": {
                            "member_name": "v_w3",
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(repo),
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": f"Wrapped conflict {idx10_3}",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                        },
                    }
                )
            self.assertEqual(ops_10_3, ["run", "ls"], f"wrapped={idx10_3}")
            cli_spy_10_3.assert_not_called()
            self.assertEqual(d10_3._report_result.call_args.kwargs["status"], "failed")

        # 4) #209-4:
        # ① 本轮新建工作树后 run 报 REQUEST_OUTCOME_UNKNOWN，ls 唯一记录含精确本次 nonce、AgentId、Cwd、Status=failed -> 任务报 failed，会话与新建工作树保留待清，随后 kill 彻底删除会话与工作树+分支！
        sw10_4 = "swm_v10_ls_fail"
        m10_4 = "author_lsf"
        br10_4 = f"swarm/{sw10_4}/{m10_4}"
        wt10_4 = self.base / "v10_lsf_worktrees" / matrix_swarmd.compute_paseo_worktree_slug(sw10_4, m10_4)
        wt10_4.parent.mkdir(parents=True)
        nonce_10_4: dict[str, str] = {}
        deleted_10_4: list[str] = []

        def _run_unknown_then_ls_failed(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    for arg_s in cmd:
                        if isinstance(arg_s, str) and arg_s.startswith("MATRIX_SWARM_SPAWN_NONCE="):
                            nonce_10_4["v"] = arg_s.split("=", 1)[1]
                    if not wt10_4.exists():
                        _git(repo, "worktree", "add", "-b", br10_4, str(wt10_4), sha_v10)
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: REQUEST_OUTCOME_UNKNOWN")
                if cmd[1] == "ls":
                    nv = nonce_10_4["v"]
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps(
                            [
                                {
                                    "AgentId": "p_failed_ls_1",
                                    "Title": f"[{sw10_4}] @{m10_4} [{nv}]",
                                    "Cwd": str(wt10_4),
                                    "Status": "failed",
                                    "Env": {"MATRIX_SWARM_SPAWN_NONCE": nv},
                                }
                            ]
                        ),
                        stderr="",
                    )
                if cmd[1] == "logs":
                    return subprocess.CompletedProcess(cmd, 0, stdout="Error: provider turn failed", stderr="")
                if cmd[1] == "delete":
                    deleted_10_4.append(cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        fc10_4 = mock.MagicMock()
        fc10_4.node_id = "dev-laptop"
        fc10_4.report_task_progress.return_value = {"ok": True}
        fc10_4.read_board.return_value = {"head": 1, "messages": []}
        fc10_4.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_v10},
            "members": [{"name": m10_4, "state": "working", "active_task_id": "tsk_10_4"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d10_4 = matrix_swarmd.MatrixSwarmDaemon(fc10_4)
        d10_4._cleanup_state_path = self.base / "ledger_10_4.json"
        d10_4._report_result = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_unknown_then_ls_failed), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value=None):
            d10_4.execute_task(
                {
                    "task_id": "tsk_10_4",
                    "task_seq": 1,
                    "swarm_id": sw10_4,
                    "member_name": m10_4,
                    "action": "spawn_worker",
                    "params": {
                        "member_name": m10_4,
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["f.py"],
                        "repo_root": str(repo),
                        "base_commit": sha_v10,
                        "branch_name": br10_4,
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "LS Status=failed reconcile",
                    },
                }
            )
        rep10_4 = d10_4._report_result.call_args.kwargs
        self.assertEqual(rep10_4["status"], "failed")
        pts_10_4 = d10_4._get_persisted_pending_list(sw10_4, m10_4)
        self.assertTrue(
            any(
                pt.get("driver_session_id") == "p_failed_ls_1"
                and pt.get("worktree_path") == str(wt10_4)
                and pt.get("branch_name") == br10_4
                for pt in pts_10_4
            )
        )

        fc10_4.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo)},
            "members": [{"name": m10_4, "state": "killed", "active_task_id": "tsk_10_4_kill"}],
        }
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_unknown_then_ls_failed):
            d10_4.execute_task(
                {
                    "task_id": "tsk_10_4_kill",
                    "task_seq": 2,
                    "swarm_id": sw10_4,
                    "member_name": m10_4,
                    "action": "kill_worker",
                    "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
                }
            )
        self.assertEqual(deleted_10_4, ["p_failed_ls_1"])
        self.assertFalse(wt10_4.exists())
        self.assertFalse(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br10_4))

        # ② 同 nonce 一条 Status=idle、一条 Status=failed 时必须判为 ambiguous（绝不能过滤掉 failed 后误判唯一命中！）
        drv10 = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", {})

        def _ls_idle_and_failed(cmd, *a, **kw):
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    [
                        {
                            "AgentId": "p_amb_idle",
                            "Title": "[swm_amb] @v_amb [spn_dup1]",
                            "Cwd": str(repo),
                            "Status": "idle",
                            "Env": {"MATRIX_SWARM_SPAWN_NONCE": "spn_dup1"},
                        },
                        {
                            "AgentId": "p_amb_failed",
                            "Title": "[swm_amb] @v_amb [spn_dup1]",
                            "Cwd": str(repo),
                            "Status": "failed",
                            "Env": {"MATRIX_SWARM_SPAWN_NONCE": "spn_dup1"},
                        },
                    ]
                ),
                stderr="",
            )

        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_ls_idle_and_failed):
            amb_st, amb_list = drv10.reconcile_unknown_spawn("swm_amb", "v_amb", spawn_nonce="spn_dup1")
        self.assertEqual(amb_st, "ambiguous")
        self.assertEqual({s for s, _w in amb_list}, {"p_amb_idle", "p_amb_failed"})

    def test_v11_receipt_vs_cwd_contradiction_and_failed_agent_created_reconcile_no_rerun(self) -> None:
        """#212-1 & #212-3: 两次预查查无后 Popen 前出现同分支 worktrees/manual 且 workspace_ready.path=席位目录 A、agent Cwd=manual（直接返回与 nonce 唯一命中两条路径）均仅回收新会话绝不记账/删 manual；rc=1 且 stdout 含 type=agent_created + agentId + Status=failed（直接事件与 event.data 包裹）统一 1 run + 1 ls + 0 CLI 并锁定失败终态。"""
        orig_sub_run = subprocess.run
        repo = self.base / "v11_repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "m.py").write_text("v = 11\n", encoding="utf-8")
        _git(repo, "add", "m.py")
        _git(repo, "commit", "-m", "init")
        sha_v11 = _git(repo, "rev-parse", "HEAD")

        # 1) #212-1: 两次预查都查无后、run 执行时外部创建同分支 worktrees/manual，workspace_ready.path 为席位目录 A，agent Cwd 却是 manual：
        # 测正常返回 ID 与 REQUEST_OUTCOME_UNKNOWN + ls 唯一命中两条路径 -> 均只 delete(新会话 ID)，manual 与分支绝不入账，kill(force=false) 0 次 worktree remove / branch -D！
        for idx11_1, path_mode in enumerate(("direct_return", "unknown_ls_match"), start=1):
            sw11_1 = f"swm_v11_c_{idx11_1}"
            m11_1 = "author_c1"
            br11_1 = f"swarm/{sw11_1}/{m11_1}"
            seat_dir_a = self.base / f"v11_seat_worktrees_{idx11_1}" / matrix_swarmd.compute_paseo_worktree_slug(sw11_1, m11_1)
            manual_wt = self.base / f"v11_ext_{idx11_1}" / "worktrees" / "manual"
            manual_wt.parent.mkdir(parents=True)
            nonce_11_1: dict[str, str] = {}
            deleted_11_1: list[str] = []

            def _run_contradiction(cmd, *a, _pm=path_mode, _man=manual_wt, _sa=seat_dir_a, _br=br11_1, _sw=sw11_1, _m=m11_1, _ix=idx11_1, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    if cmd[1] == "run":
                        for arg_s in cmd:
                            if isinstance(arg_s, str) and arg_s.startswith("MATRIX_SWARM_SPAWN_NONCE="):
                                nonce_11_1["v"] = arg_s.split("=", 1)[1]
                        if not _man.exists():
                            _git(repo, "worktree", "add", "-b", _br, str(_man), sha_v11)
                        ws_ev = json.dumps({"type": "workspace_ready", "path": str(_sa)})
                        if _pm == "direct_return":
                            ag_ev = json.dumps({"Id": f"p_manual_{_ix}", "Cwd": str(_man)})
                            return subprocess.CompletedProcess(cmd, 0, stdout=f"{ws_ev}\n{ag_ev}", stderr="")
                        return subprocess.CompletedProcess(cmd, 1, stdout=ws_ev, stderr="Error: REQUEST_OUTCOME_UNKNOWN")
                    if cmd[1] == "ls":
                        nv = nonce_11_1["v"]
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps(
                                [
                                    {
                                        "AgentId": f"p_manual_{_ix}",
                                        "Title": f"[{_sw}] @{_m} [{nv}]",
                                        "Cwd": str(_man),
                                        "Status": "idle",
                                        "Env": {"MATRIX_SWARM_SPAWN_NONCE": nv},
                                    }
                                ]
                            ),
                            stderr="",
                        )
                    if cmd[1] == "delete":
                        deleted_11_1.append(cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            fc11_1 = mock.MagicMock()
            fc11_1.node_id = "dev-laptop"
            fc11_1.report_task_progress.return_value = {"ok": True}
            fc11_1.read_board.return_value = {"head": 1, "messages": []}
            fc11_1.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v11},
                "members": [{"name": m11_1, "state": "working", "active_task_id": f"tsk_11_1_{idx11_1}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d11_1 = matrix_swarmd.MatrixSwarmDaemon(fc11_1)
            d11_1._cleanup_state_path = self.base / f"ledger_11_1_{idx11_1}.json"
            d11_1._report_result = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_contradiction), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value=None):
                d11_1.execute_task(
                    {
                        "task_id": f"tsk_11_1_{idx11_1}",
                        "task_seq": 1,
                        "swarm_id": sw11_1,
                        "member_name": m11_1,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": m11_1,
                            "role": "author",
                            "workspace_mode": "worktree",
                            "owned_paths": ["m.py"],
                            "repo_root": str(repo),
                            "base_commit": sha_v11,
                            "branch_name": br11_1,
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": f"Contradiction {path_mode}",
                        },
                    }
                )
            rep11_1 = d11_1._report_result.call_args.kwargs
            self.assertEqual(rep11_1["status"], "failed", f"path_mode={path_mode}")
            self.assertEqual(deleted_11_1, [f"p_manual_{idx11_1}"], f"path_mode={path_mode}")
            self.assertEqual(rep11_1.get("data", {}).get("pending_cleanup_targets") or [], [], f"path_mode={path_mode}")

            fc11_1.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo)},
                "members": [{"name": m11_1, "state": "killed", "active_task_id": f"tsk_11_1_k_{idx11_1}"}],
            }
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_contradiction):
                d11_1.execute_task(
                    {
                        "task_id": f"tsk_11_1_k_{idx11_1}",
                        "task_seq": 2,
                        "swarm_id": sw11_1,
                        "member_name": m11_1,
                        "action": "kill_worker",
                        "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
                    }
                )
            self.assertTrue(manual_wt.is_dir(), f"path_mode={path_mode}")
            self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br11_1), f"path_mode={path_mode}")

        # 2) #212-3: rc=1，stdout 明确含 type=agent_created, agentId, Cwd, Status=failed（直接事件与 event.data 包裹），stderr 为 ACP 瞬态错误：
        # 无论 ls 返回该已建会话（哪怕 ls Status=idle）还是返回 []，均严格 1 run + 1 ls + 0 CLI 且最终报 failed，命中时已建 ID 登记入账！
        failed_created_events = (
            json.dumps({"type": "agent_created", "agentId": "ag_fc_1", "Cwd": str(repo), "Status": "failed"}),
            json.dumps(
                {
                    "type": "event",
                    "data": {"type": "agent_created", "agentId": "ag_fc_2", "Cwd": str(repo), "Status": "failed"},
                }
            ),
        )
        for idx11_3, fc_out in enumerate(failed_created_events, start=1):
            for ls_hit in (True, False):
                ops_11_3: list[str] = []
                nonce_11_3: dict[str, str] = {}
                exp_aid_11_3 = f"ag_fc_{idx11_3}"

                def _run_11_3(cmd, *a, _o=fc_out, _hit=ls_hit, _aid=exp_aid_11_3, _ix=idx11_3, **kw):
                    if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                        ops_11_3.append(cmd[1])
                        if cmd[1] == "run":
                            for arg_s in cmd:
                                if isinstance(arg_s, str) and arg_s.startswith("MATRIX_SWARM_SPAWN_NONCE="):
                                    nonce_11_3["v"] = arg_s.split("=", 1)[1]
                            return subprocess.CompletedProcess(
                                cmd,
                                1,
                                stdout=_o,
                                stderr="Error: AGENT_CREATE_FAILED: ACP session does not expose model configuration",
                            )
                        if cmd[1] == "ls":
                            if not _hit:
                                return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                            nv = nonce_11_3["v"]
                            return subprocess.CompletedProcess(
                                cmd,
                                0,
                                stdout=json.dumps(
                                    [
                                        {
                                            "AgentId": _aid,
                                            "Title": f"[swm_11_3_{_ix}_{_hit}] @v_fc [{nv}]",
                                            "Cwd": str(repo),
                                            "Status": "idle",
                                            "Env": {"MATRIX_SWARM_SPAWN_NONCE": nv},
                                        }
                                    ]
                                ),
                                stderr="",
                            )
                        if cmd[1] == "logs":
                            return subprocess.CompletedProcess(cmd, 0, stdout="Error: turn failed", stderr="")
                    return orig_sub_run(cmd, *a, **kw)

                sw11_3 = f"swm_11_3_{idx11_3}_{ls_hit}"
                fc11_3 = mock.MagicMock()
                fc11_3.node_id = "dev-laptop"
                fc11_3.report_task_progress.return_value = {"ok": True}
                fc11_3.read_board.return_value = {"head": 1, "messages": []}
                fc11_3.get_swarm.return_value = {
                    "swarm": {"repo_root": str(repo), "base_commit": sha_v11},
                    "members": [{"name": "v_fc", "state": "working", "active_task_id": f"tsk_11_3_{idx11_3}_{ls_hit}"}],
                }
                with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                    d11_3 = matrix_swarmd.MatrixSwarmDaemon(fc11_3)
                d11_3._cleanup_state_path = self.base / f"ledger_11_3_{idx11_3}_{ls_hit}.json"
                d11_3._report_result = mock.MagicMock()
                cli_spy_11_3 = mock.MagicMock()
                with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_11_3), \
                     mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/codex"), \
                     mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy_11_3):
                    d11_3.execute_task(
                        {
                            "task_id": f"tsk_11_3_{idx11_3}_{ls_hit}",
                            "task_seq": 1,
                            "swarm_id": sw11_3,
                            "member_name": "v_fc",
                            "action": "spawn_worker",
                            "params": {
                                "member_name": "v_fc",
                                "role": "verifier",
                                "workspace_mode": "inherit",
                                "owned_paths": [],
                                "repo_root": str(repo),
                                "driver": "paseo",
                                "provider_model": "codex/gpt-6.3-astra@max",
                                "brief": "Failed agent_created event",
                                "_paseo_spawn_retry_backoff_sec": 0.01,
                            },
                        }
                    )
                self.assertEqual([op for op in ops_11_3 if op in ("run", "ls")], ["run", "ls"], f"idx={idx11_3}, hit={ls_hit}")
                cli_spy_11_3.assert_not_called()
                rep11_3 = d11_3._report_result.call_args.kwargs
                self.assertEqual(rep11_3["status"], "failed", f"idx={idx11_3}, hit={ls_hit}")
                if ls_hit:
                    pts_11_3 = d11_3._get_persisted_pending_list(sw11_3, "v_fc")
                    self.assertTrue(any(pt.get("driver_session_id") == exp_aid_11_3 for pt in pts_11_3))

    def test_v12_ambiguous_nonce_receipt_guard_stderr_structured_events_and_workspace_creating_running_compat(self) -> None:
        """#215-1..3: 多条 nonce 命中(idle@A + failed@B)核对已记录 workspace_ready.path=A，冲突时只登记会话 ID 绝不登记/删除 B；stderr 携带 workspace_ready(A) 或伴失败态的 agent_created（含 TimeoutExpired.stderr）与 stdout 分别解析合并，普通诊断文本与 stderr 通用 id 不当会话凭据；workspace_creating(status=running) -> workspace_ready(path=A) -> agent_created(Cwd=A) 正常成功不误标冲突。"""
        orig_sub_run = subprocess.run
        repo = self.base / "v12_repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "a.py").write_text("v = 12\n", encoding="utf-8")
        _git(repo, "add", "a.py")
        _git(repo, "commit", "-m", "init")
        sha_v12 = _git(repo, "rev-parse", "HEAD")

        # 1) #215-1: 两次预查均为空，启动前并发出现已登记、基线一致且干净的精确 slug 席位路径 B；
        # stdout 给出 workspace_ready.path=A，随后 REQUEST_OUTCOME_UNKNOWN，ls 返回同次 nonce 的 idle@A 与 failed@B：
        # 冲突时只登记两个会话 ID，绝不把无 ID 的 B 记入账本，后续 kill(force=false) 仅 delete 两个会话，绝不删 B 或分支！
        sw12_1 = "swm_v12_amb"
        m12_1 = "author_amb"
        br12_1 = f"swarm/{sw12_1}/{m12_1}"
        slug12_1 = matrix_swarmd.compute_paseo_worktree_slug(sw12_1, m12_1)
        dir_a = self.base / "v12_root_A" / "worktrees" / slug12_1
        dir_b = self.base / "v12_root_B" / "worktrees" / slug12_1
        dir_b.parent.mkdir(parents=True)
        nonce_12_1: dict[str, str] = {}
        deleted_12_1: list[str] = []

        def _run_amb_ab(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    for arg_s in cmd:
                        if isinstance(arg_s, str) and arg_s.startswith("MATRIX_SWARM_SPAWN_NONCE="):
                            nonce_12_1["v"] = arg_s.split("=", 1)[1]
                    if not dir_b.exists():
                        _git(repo, "worktree", "add", "-b", br12_1, str(dir_b), sha_v12)
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout=json.dumps({"type": "workspace_ready", "path": str(dir_a)}),
                        stderr="Error: REQUEST_OUTCOME_UNKNOWN",
                    )
                if cmd[1] == "ls":
                    nv = nonce_12_1["v"]
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps(
                            [
                                {
                                    "AgentId": "p_amb_a",
                                    "Title": f"[{sw12_1}] @{m12_1} [{nv}]",
                                    "Cwd": str(dir_a),
                                    "Status": "idle",
                                    "Env": {"MATRIX_SWARM_SPAWN_NONCE": nv},
                                },
                                {
                                    "AgentId": "p_amb_b",
                                    "Title": f"[{sw12_1}] @{m12_1} [{nv}]",
                                    "Cwd": str(dir_b),
                                    "Status": "failed",
                                    "Env": {"MATRIX_SWARM_SPAWN_NONCE": nv},
                                },
                            ]
                        ),
                        stderr="",
                    )
                if cmd[1] == "delete":
                    deleted_12_1.append(cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        fc12_1 = mock.MagicMock()
        fc12_1.node_id = "dev-laptop"
        fc12_1.report_task_progress.return_value = {"ok": True}
        fc12_1.read_board.return_value = {"head": 1, "messages": []}
        fc12_1.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_v12},
            "members": [{"name": m12_1, "state": "working", "active_task_id": "tsk_12_1"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d12_1 = matrix_swarmd.MatrixSwarmDaemon(fc12_1)
        d12_1._cleanup_state_path = self.base / "ledger_12_1.json"
        d12_1._report_result = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_amb_ab), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value=None):
            d12_1.execute_task(
                {
                    "task_id": "tsk_12_1",
                    "task_seq": 1,
                    "swarm_id": sw12_1,
                    "member_name": m12_1,
                    "action": "spawn_worker",
                    "params": {
                        "member_name": m12_1,
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["a.py"],
                        "repo_root": str(repo),
                        "base_commit": sha_v12,
                        "branch_name": br12_1,
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Ambiguous A vs B",
                    },
                }
            )
        pts_12_1 = d12_1._get_persisted_pending_list(sw12_1, m12_1)
        self.assertEqual({pt.get("driver_session_id") for pt in pts_12_1}, {"p_amb_a", "p_amb_b"})
        self.assertTrue(all(not pt.get("worktree_path") and not pt.get("branch_name") for pt in pts_12_1))

        fc12_1.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo)},
            "members": [{"name": m12_1, "state": "killed", "active_task_id": "tsk_12_1_k"}],
        }
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_amb_ab):
            d12_1.execute_task(
                {
                    "task_id": "tsk_12_1_k",
                    "task_seq": 2,
                    "swarm_id": sw12_1,
                    "member_name": m12_1,
                    "action": "kill_worker",
                    "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
                }
            )
        self.assertEqual(set(deleted_12_1), {"p_amb_a", "p_amb_b"})
        self.assertTrue(dir_b.is_dir())
        self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br12_1))

        # 2) #215-2:
        # ① workspace_ready(A) 位于 stderr（及 TimeoutExpired.stderr），stdout 为空，ls 唯一命中 failed@B -> 仅 delete 会话，绝不登记/删除 B！
        for idx12_2a, via_timeout in enumerate((False, True), start=1):
            sw12_2 = f"swm_v12_errws_{idx12_2a}"
            m12_2 = "author_ews"
            br12_2 = f"swarm/{sw12_2}/{m12_2}"
            slug12_2 = matrix_swarmd.compute_paseo_worktree_slug(sw12_2, m12_2)
            ews_a = self.base / f"v12_ews_A_{idx12_2a}" / "worktrees" / slug12_2
            ews_b = self.base / f"v12_ews_B_{idx12_2a}" / "worktrees" / slug12_2
            ews_b.parent.mkdir(parents=True)
            nonce_12_2: dict[str, str] = {}
            deleted_12_2: list[str] = []

            def _run_stderr_ws(cmd, *a, _to=via_timeout, _a=ews_a, _b=ews_b, _br=br12_2, _sw=sw12_2, _m=m12_2, _ix=idx12_2a, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    if cmd[1] == "run":
                        for arg_s in cmd:
                            if isinstance(arg_s, str) and arg_s.startswith("MATRIX_SWARM_SPAWN_NONCE="):
                                nonce_12_2["v"] = arg_s.split("=", 1)[1]
                        if not _b.exists():
                            _git(repo, "worktree", "add", "-b", _br, str(_b), sha_v12)
                        err_txt = json.dumps({"type": "workspace_ready", "path": str(_a)}) + "\nError: REQUEST_OUTCOME_UNKNOWN"
                        if _to:
                            raise subprocess.TimeoutExpired(cmd, 60.0, output="", stderr=err_txt)
                        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=err_txt)
                    if cmd[1] == "ls":
                        nv = nonce_12_2["v"]
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps(
                                [
                                    {
                                        "AgentId": f"p_ews_{_ix}",
                                        "Title": f"[{_sw}] @{_m} [{nv}]",
                                        "Cwd": str(_b),
                                        "Status": "failed",
                                        "Env": {"MATRIX_SWARM_SPAWN_NONCE": nv},
                                    }
                                ]
                            ),
                            stderr="",
                        )
                    if cmd[1] == "delete":
                        deleted_12_2.append(cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            fc12_2 = mock.MagicMock()
            fc12_2.node_id = "dev-laptop"
            fc12_2.report_task_progress.return_value = {"ok": True}
            fc12_2.read_board.return_value = {"head": 1, "messages": []}
            fc12_2.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v12},
                "members": [{"name": m12_2, "state": "working", "active_task_id": f"tsk_12_2_{idx12_2a}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d12_2 = matrix_swarmd.MatrixSwarmDaemon(fc12_2)
            d12_2._cleanup_state_path = self.base / f"ledger_12_2_{idx12_2a}.json"
            d12_2._report_result = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_stderr_ws):
                d12_2.execute_task(
                    {
                        "task_id": f"tsk_12_2_{idx12_2a}",
                        "task_seq": 1,
                        "swarm_id": sw12_2,
                        "member_name": m12_2,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": m12_2,
                            "role": "author",
                            "workspace_mode": "worktree",
                            "owned_paths": ["a.py"],
                            "repo_root": str(repo),
                            "base_commit": sha_v12,
                            "branch_name": br12_2,
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": f"stderr ws timeout={via_timeout}",
                        },
                    }
                )
            self.assertEqual(deleted_12_2, [f"p_ews_{idx12_2a}"])
            self.assertEqual(d12_2._get_persisted_pending_list(sw12_2, m12_2), [])

            fc12_2.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo)},
                "members": [{"name": m12_2, "state": "killed", "active_task_id": f"tsk_12_2_k_{idx12_2a}"}],
            }
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_stderr_ws):
                d12_2.execute_task(
                    {
                        "task_id": f"tsk_12_2_k_{idx12_2a}",
                        "task_seq": 2,
                        "swarm_id": sw12_2,
                        "member_name": m12_2,
                        "action": "kill_worker",
                        "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
                    }
                )
            self.assertTrue(ews_b.is_dir())
            self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br12_2))

        # ② stderr 含明确 agent_created + agentId + Status=failed + 可重试 ACP 错误，stdout 为空 -> 严格 1 run + 1 ls + 0 CLI 且报 failed！
        ops_12_2b: list[str] = []

        def _run_stderr_failed_ac(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                ops_12_2b.append(cmd[1])
                if cmd[1] == "run":
                    err_s = (
                        json.dumps({"type": "agent_created", "agentId": "ag_stderr_f1", "Cwd": str(repo), "Status": "failed"})
                        + "\nError: AGENT_CREATE_FAILED: ACP session does not expose model configuration"
                    )
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=err_s)
                if cmd[1] == "ls":
                    return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        fc12_2b = mock.MagicMock()
        fc12_2b.node_id = "dev-laptop"
        fc12_2b.report_task_progress.return_value = {"ok": True}
        fc12_2b.read_board.return_value = {"head": 1, "messages": []}
        fc12_2b.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_v12},
            "members": [{"name": "v_err_ac", "state": "working", "active_task_id": "tsk_12_2b"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d12_2b = matrix_swarmd.MatrixSwarmDaemon(fc12_2b)
        d12_2b._cleanup_state_path = self.base / "ledger_12_2b.json"
        d12_2b._report_result = mock.MagicMock()
        cli_spy_12_2b = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_stderr_failed_ac), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/codex"), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy_12_2b):
            d12_2b.execute_task(
                {
                    "task_id": "tsk_12_2b",
                    "task_seq": 1,
                    "swarm_id": "swm_12_2b",
                    "member_name": "v_err_ac",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "v_err_ac",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "stderr failed agent_created",
                        "_paseo_spawn_retry_backoff_sec": 0.01,
                    },
                }
            )
        self.assertEqual([op for op in ops_12_2b if op in ("run", "ls")], ["run", "ls"])
        cli_spy_12_2b.assert_not_called()
        self.assertEqual(d12_2b._report_result.call_args.kwargs["status"], "failed")

        # ③ 普通诊断文本与 stderr 仅带通用 id 的对象绝不当作会话凭据，也不阻断正常瞬态重试！
        self.assertEqual(
            matrix_swarmd.PaseoWorkerDriver._inspect_stderr_structured_agent_events(
                '{"id":"diag-req-1","detail":"diagnostic trace"}\nError: AGENT_CREATE_FAILED: transient'
            ),
            (False, False, set()),
        )

        # 3) #215-3 (P2 兼容性): workspace_creating(status=running) -> workspace_ready(path=A) -> agent_created(Cwd=A) 正常成功且 0 次 delete！
        sw12_3 = "swm_v12_compat"
        m12_3 = "author_ok"
        br12_3 = f"swarm/{sw12_3}/{m12_3}"
        wt12_3 = self.base / "v12_compat_worktrees" / matrix_swarmd.compute_paseo_worktree_slug(sw12_3, m12_3)
        wt12_3.parent.mkdir(parents=True)
        deleted_12_3: list[str] = []

        def _run_creating_then_ready(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    if not wt12_3.exists():
                        _git(repo, "worktree", "add", "-b", br12_3, str(wt12_3), sha_v12)
                    stream_out = "\n".join(
                        [
                            json.dumps({"type": "workspace_creating", "status": "running"}),
                            json.dumps({"type": "workspace_ready", "path": str(wt12_3)}),
                            json.dumps({"type": "agent_created", "agentId": "p_compat_ok", "Cwd": str(wt12_3)}),
                        ]
                    )
                    return subprocess.CompletedProcess(cmd, 0, stdout=stream_out, stderr="")
                if cmd[1] in ("inspect", "wait"):
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"Id": "p_compat_ok", "Cwd": str(wt12_3), "Status": "idle"}),
                        stderr="",
                    )
                if cmd[1] == "logs":
                    return subprocess.CompletedProcess(cmd, 0, stdout="[done] ok", stderr="")
                if cmd[1] == "delete":
                    deleted_12_3.append(cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        fc12_3 = mock.MagicMock()
        fc12_3.node_id = "dev-laptop"
        fc12_3.report_task_progress.return_value = {"ok": True}
        fc12_3.read_board.return_value = {"head": 1, "messages": [{"seq": 2, "author": m12_3, "body": "[done] ok"}]}
        fc12_3.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_v12},
            "members": [{"name": m12_3, "state": "working", "active_task_id": "tsk_12_3"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d12_3 = matrix_swarmd.MatrixSwarmDaemon(fc12_3)
        d12_3._cleanup_state_path = self.base / "ledger_12_3.json"
        d12_3._report_result = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_creating_then_ready):
            d12_3.execute_task(
                {
                    "task_id": "tsk_12_3",
                    "task_seq": 1,
                    "swarm_id": sw12_3,
                    "member_name": m12_3,
                    "action": "spawn_worker",
                    "params": {
                        "member_name": m12_3,
                        "role": "author",
                        "workspace_mode": "worktree",
                        "owned_paths": ["a.py"],
                        "repo_root": str(repo),
                        "base_commit": sha_v12,
                        "branch_name": br12_3,
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Creating -> Ready -> AgentCreated",
                        "timeout_sec": 0.4,
                    },
                }
            )
        self.assertEqual(deleted_12_3, [])
        self.assertEqual(d12_3._report_result.call_args.kwargs["status"], "succeeded")

    def test_v13_workspace_directory_failed_agent_created_cwd_cross_channel_and_plain_bracket_logs(self) -> None:
        """#218-1 & #218-2: Paseo 0.22.3 workspace.workspaceDirectory=A + ls failed@B 阻断误清 B；agent_created(Status=failed,Cwd=A) 跨 stdout/stderr/TimeoutExpired.stderr 与 ls Cwd=B 冲突及正常 stdout cwd=B + stderr agent_created Cwd=A 均只处理新会话绝不记账/删除 B；`[1234] output delayed`、时间戳 + `[warn]` 与 `HTTP [503]` 绝不误判残缺会话。"""
        orig_sub_run = subprocess.run
        repo = self.base / "v13_repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "c.py").write_text("v = 13\n", encoding="utf-8")
        _git(repo, "add", "c.py")
        _git(repo, "commit", "-m", "init")
        sha_v13 = _git(repo, "rev-parse", "HEAD")

        # 1) #218-1①: kind=workspace, phase=workspace_ready, workspace.workspaceDirectory=A -> UNKNOWN -> ls 同 nonce 唯一命中 failed@B -> 绝不把 B 入账或删除！
        # #218-1②a: agent_created(Status=failed, Cwd=A) 在 stdout / stderr / TimeoutExpired.stderr 中出现，ls 给出 Cwd=B -> 绝不把 B 入账或删除！
        # #218-1②b: 正常 rc=0 stdout 同 ID cwd=B、stderr 明确 agent_created Cwd=A -> 绝不直接采信 B，仅 delete 会话，绝不删 B！
        cases_13_1 = (
            "ws_directory_field",
            "failed_ac_stdout",
            "failed_ac_stderr",
            "failed_ac_timeout_stderr",
            "ok_stdout_b_stderr_ac_a",
        )
        for idx13_1, c_mode in enumerate(cases_13_1, start=1):
            sw13 = f"swm_v13_{idx13_1}"
            m13 = "author_wd"
            br13 = f"swarm/{sw13}/{m13}"
            slug13 = matrix_swarmd.compute_paseo_worktree_slug(sw13, m13)
            wt_a = self.base / f"v13_A_{idx13_1}" / "worktrees" / slug13
            wt_b = self.base / f"v13_B_{idx13_1}" / "worktrees" / slug13
            wt_b.parent.mkdir(parents=True)
            nonce_13: dict[str, str] = {}
            deleted_13: list[str] = []
            sid_13 = f"p_v13_{idx13_1}"

            def _run_13_1(cmd, *a, _cm=c_mode, _a=wt_a, _b=wt_b, _br=br13, _sw=sw13, _m=m13, _sid=sid_13, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    if cmd[1] == "run":
                        for arg_s in cmd:
                            if isinstance(arg_s, str) and arg_s.startswith("MATRIX_SWARM_SPAWN_NONCE="):
                                nonce_13["v"] = arg_s.split("=", 1)[1]
                        if not _b.exists():
                            _git(repo, "worktree", "add", "-b", _br, str(_b), sha_v13)
                        if _cm == "ws_directory_field":
                            ws_payload = json.dumps(
                                {
                                    "kind": "workspace",
                                    "idempotencyKey": "k1",
                                    "revision": 1,
                                    "phase": "workspace_ready",
                                    "workspaceId": "ws-1",
                                    "agentId": None,
                                    "workspace": {
                                        "id": "ws-1",
                                        "workspaceDirectory": str(_a),
                                        "projectRootPath": str(repo),
                                    },
                                    "error": None,
                                }
                            )
                            return subprocess.CompletedProcess(cmd, 1, stdout=ws_payload, stderr="Error: REQUEST_OUTCOME_UNKNOWN")
                        if _cm == "failed_ac_stdout":
                            ac_fail = json.dumps({"type": "agent_created", "agentId": _sid, "Status": "failed", "Cwd": str(_a)})
                            return subprocess.CompletedProcess(cmd, 1, stdout=ac_fail, stderr="Error: AGENT_CREATE_FAILED: transient")
                        if _cm == "failed_ac_stderr":
                            ac_fail = json.dumps({"type": "agent_created", "agentId": _sid, "Status": "failed", "Cwd": str(_a)})
                            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=ac_fail + "\nError: AGENT_CREATE_FAILED: transient")
                        if _cm == "failed_ac_timeout_stderr":
                            ac_fail = json.dumps({"type": "agent_created", "agentId": _sid, "Status": "failed", "Cwd": str(_a)})
                            raise subprocess.TimeoutExpired(cmd, 60.0, output="", stderr=ac_fail)
                        # ok_stdout_b_stderr_ac_a
                        out_b = json.dumps({"type": "single", "data": {"id": _sid, "cwd": str(_b)}})
                        err_a = json.dumps({"type": "agent_created", "agentId": _sid, "Cwd": str(_a)})
                        return subprocess.CompletedProcess(cmd, 0, stdout=out_b, stderr=err_a)
                    if cmd[1] == "ls":
                        nv = nonce_13["v"]
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps(
                                [
                                    {
                                        "AgentId": _sid,
                                        "Title": f"[{_sw}] @{_m} [{nv}]",
                                        "Cwd": str(_b),
                                        "Status": "failed",
                                        "Env": {"MATRIX_SWARM_SPAWN_NONCE": nv},
                                    }
                                ]
                            ),
                            stderr="",
                        )
                    if cmd[1] == "delete":
                        deleted_13.append(cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            fc13 = mock.MagicMock()
            fc13.node_id = "dev-laptop"
            fc13.report_task_progress.return_value = {"ok": True}
            fc13.read_board.return_value = {"head": 1, "messages": []}
            fc13.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v13},
                "members": [{"name": m13, "state": "working", "active_task_id": f"tsk_13_{idx13_1}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d13 = matrix_swarmd.MatrixSwarmDaemon(fc13)
            d13._cleanup_state_path = self.base / f"ledger_13_{idx13_1}.json"
            d13._report_result = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_13_1), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value=None):
                d13.execute_task(
                    {
                        "task_id": f"tsk_13_{idx13_1}",
                        "task_seq": 1,
                        "swarm_id": sw13,
                        "member_name": m13,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": m13,
                            "role": "author",
                            "workspace_mode": "worktree",
                            "owned_paths": ["c.py"],
                            "repo_root": str(repo),
                            "base_commit": sha_v13,
                            "branch_name": br13,
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": f"V13 #218-1 {c_mode}",
                        },
                    }
                )
            self.assertEqual(d13._report_result.call_args.kwargs["status"], "failed", f"c_mode={c_mode}")
            self.assertEqual(deleted_13, [sid_13], f"c_mode={c_mode}")
            self.assertEqual(d13._get_persisted_pending_list(sw13, m13), [], f"c_mode={c_mode}")

            fc13.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo)},
                "members": [{"name": m13, "state": "killed", "active_task_id": f"tsk_13_k_{idx13_1}"}],
            }
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_13_1):
                d13.execute_task(
                    {
                        "task_id": f"tsk_13_k_{idx13_1}",
                        "task_seq": 2,
                        "swarm_id": sw13,
                        "member_name": m13,
                        "action": "kill_worker",
                        "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
                    }
                )
            self.assertTrue(wt_b.is_dir(), f"c_mode={c_mode}")
            self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br13), f"c_mode={c_mode}")

        # 2) #218-2:
        # ① rc=0 且 stdout 为合法 single.data.{agentId,cwd}，在 stdout 或 stderr 增加 `[1234] output delayed` 或 `2026-12-24T05:00:00Z [warn] delayed`（且 ls=[]）-> 绝不误判残缺，直接成功采纳会话 ID！
        for idx13_2, (extra_out_prefix, extra_err_line) in enumerate(
            (
                ("", "[1234] output delayed"),
                ("[1234] output delayed\n", "2026-12-24T05:00:00Z [warn] slow handshake"),
                ("2026-12-24T05:00:00Z [warn] notice\n", "HTTP [503] transient upstream warning"),
            ),
            start=1,
        ):
            sid_ok_13 = f"p_clean_br_{idx13_2}"
            ls_called_13_2 = {"n": 0}

            def _run_ok_with_brackets(cmd, *a, _ep=extra_out_prefix, _ee=extra_err_line, _sid=sid_ok_13, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    if cmd[1] == "run":
                        out_s = _ep + json.dumps({"type": "single", "data": {"agentId": _sid, "cwd": str(repo)}})
                        return subprocess.CompletedProcess(cmd, 0, stdout=out_s, stderr=_ee)
                    if cmd[1] == "ls":
                        ls_called_13_2["n"] += 1
                        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                    if cmd[1] in ("inspect", "wait"):
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps({"Id": _sid, "Cwd": str(repo), "Status": "idle"}),
                            stderr="",
                        )
                    if cmd[1] == "logs":
                        return subprocess.CompletedProcess(cmd, 0, stdout="[done] ok", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            fc13_2 = mock.MagicMock()
            fc13_2.node_id = "dev-laptop"
            fc13_2.report_task_progress.return_value = {"ok": True}
            fc13_2.read_board.return_value = {"head": 1, "messages": [{"seq": 2, "author": "v_br", "body": "[done] ok"}]}
            fc13_2.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v13},
                "members": [{"name": "v_br", "state": "working", "active_task_id": f"tsk_13_2_{idx13_2}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d13_2 = matrix_swarmd.MatrixSwarmDaemon(fc13_2)
            d13_2._cleanup_state_path = self.base / f"ledger_13_2_{idx13_2}.json"
            d13_2._report_result = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_ok_with_brackets):
                d13_2.execute_task(
                    {
                        "task_id": f"tsk_13_2_{idx13_2}",
                        "task_seq": 1,
                        "swarm_id": f"swm_13_2_{idx13_2}",
                        "member_name": "v_br",
                        "action": "spawn_worker",
                        "params": {
                            "member_name": "v_br",
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(repo),
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": "Bracket log test",
                            "timeout_sec": 0.4,
                        },
                    }
                )
            self.assertEqual(ls_called_13_2["n"], 0, f"idx={idx13_2}")
            rep13_2 = d13_2._report_result.call_args.kwargs
            self.assertEqual(rep13_2["status"], "succeeded", f"idx={idx13_2}")
            self.assertEqual(rep13_2["driver_session_id"], sid_ok_13, f"idx={idx13_2}")

        # ② 可重试 ACP 错误前加 `HTTP [503]` 或 `[1234] 2026-12-24 [warn]` -> 完整保留 2 run + 0 ls + 1 CLI 降级成功！
        ops_13_2b: list[str] = []

        def _run_503_acp_retry_and_cli(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                ops_13_2b.append(cmd[1])
                if cmd[1] == "run":
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout="",
                        stderr="HTTP [503] [1234] 2026-12-24 [warn] Error: AGENT_CREATE_FAILED: ACP session does not expose model configuration",
                    )
                if cmd[1] == "ls":
                    return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        fc13_2b = mock.MagicMock()
        fc13_2b.node_id = "dev-laptop"
        fc13_2b.report_task_progress.return_value = {"ok": True}
        fc13_2b.read_board.return_value = {"head": 1, "messages": [{"seq": 2, "author": "v_503", "body": "[done] cli ok"}]}
        fc13_2b.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_v13},
            "members": [{"name": "v_503", "state": "working", "active_task_id": "tsk_13_2b"}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d13_2b = matrix_swarmd.MatrixSwarmDaemon(fc13_2b)
        d13_2b._cleanup_state_path = self.base / "ledger_13_2b.json"
        d13_2b._report_result = mock.MagicMock()
        cli_calls_13_2b = {"n": 0}

        def _fake_cli_13_2b(**_kw):
            cli_calls_13_2b["n"] += 1
            return {
                "returncode": 0,
                "family": "codex",
                "driver_session_id": "cli_503_ok",
                "summary": "[done] cli ok",
                "raw_output": "ok",
                "quota_exhausted": False,
                "log_tail": ["ok"],
            }

        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_503_acp_retry_and_cli), \
             mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/codex"), \
             mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", side_effect=_fake_cli_13_2b):
            d13_2b.execute_task(
                {
                    "task_id": "tsk_13_2b",
                    "task_seq": 1,
                    "swarm_id": "swm_13_2b",
                    "member_name": "v_503",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "v_503",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "HTTP [503] transient fallback",
                        "_paseo_spawn_retry_backoff_sec": 0.01,
                    },
                }
            )
        self.assertEqual(ops_13_2b, ["run", "run"])
        self.assertEqual(cli_calls_13_2b["n"], 1)
        self.assertEqual(d13_2b._report_result.call_args.kwargs["status"], "succeeded")

    def test_v14_ls_inspect_intra_record_cwd_conflict_real_0223_ls_name_tilde_and_generic_id_workspace_path_reconcile(
        self,
    ) -> None:
        """#221-1..3: ls 唯一命中与缺 cwd 后 inspect（含 single.data.agent 外壳）同条记录内 Cwd=A vs workspace.workspaceDirectory=B 均仅回收会话绝不记账/删除 B，且 inherit 热唤醒遇记录内路径冲突 0 次 send、游标保持 1；实包 Paseo 0.22.3 listAgents `{id,shortId,name,status:'error',cwd:'~/myrepo',workspaceId}` 按 CLI HOME 还原 `~/` 并精确匹配整条席位标题与 nonce 保留失败会话；`rc=1` + `single.data={Id:'new-agent',Cwd:wd,WorkspacePath:wd}` + 可重试 ACP 错误强制走 nonce 对账（1 run + 1 ls + 0 CLI），未确认前绝不重跑或降级。"""
        orig_sub_run = subprocess.run
        repo = self.base / "v14_repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "d.py").write_text("v = 14\n", encoding="utf-8")
        _git(repo, "add", "d.py")
        _git(repo, "commit", "-m", "init")
        sha_v14 = _git(repo, "rev-parse", "HEAD")

        # 1) #221-1a: 并发出现 B 的夹具下，ls 唯一命中（failed/idle）与缺 cwd 后 inspect（平铺与 single.data.{agent,workspace} 外壳）同条记录内 Cwd=A vs workspace.workspaceDirectory=B：
        # 均只 delete 会话 ID，B 与分支绝不入账，kill(force=false) 0 次 worktree remove / branch -D！
        conflict_modes = (
            "ls_unique_failed",
            "ls_unique_idle",
            "missing_cwd_inspect_flat",
            "missing_cwd_inspect_agent_envelope",
        )
        for idx14_1, c_mode in enumerate(conflict_modes, start=1):
            sw14 = f"swm_v14_c_{idx14_1}"
            m14 = "author_c14"
            br14 = f"swarm/{sw14}/{m14}"
            slug14 = matrix_swarmd.compute_paseo_worktree_slug(sw14, m14)
            wt_a = self.base / f"v14_A_{idx14_1}" / "worktrees" / slug14
            wt_b = self.base / f"v14_B_{idx14_1}" / "worktrees" / slug14
            wt_b.parent.mkdir(parents=True)
            nonce_14: dict[str, str] = {}
            deleted_14: list[str] = []
            sid_14 = f"p_v14_conf_{idx14_1}"

            def _run_14_1(cmd, *a, _cm=c_mode, _a=wt_a, _b=wt_b, _br=br14, _sw=sw14, _m=m14, _sid=sid_14, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    if cmd[1] == "run":
                        for arg_s in cmd:
                            if isinstance(arg_s, str) and arg_s.startswith("MATRIX_SWARM_SPAWN_NONCE="):
                                nonce_14["v"] = arg_s.split("=", 1)[1]
                        if not _b.exists():
                            _git(repo, "worktree", "add", "-b", _br, str(_b), sha_v14)
                        if _cm.startswith("ls_unique_"):
                            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: REQUEST_OUTCOME_UNKNOWN")
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps({"type": "single", "data": {"agentId": _sid}}),
                            stderr="",
                        )
                    if cmd[1] == "ls":
                        nv = nonce_14["v"]
                        st_ls = "failed" if _cm == "ls_unique_failed" else "idle"
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps(
                                {
                                    "type": "list",
                                    "data": [
                                        {
                                            "id": _sid,
                                            "name": f"[{_sw}] @{_m} [{nv}]",
                                            "status": st_ls,
                                            "Cwd": str(_a),
                                            "workspace": {
                                                "id": "ws-conf-14",
                                                "workspaceDirectory": str(_b),
                                                "projectRootPath": str(repo),
                                            },
                                        }
                                    ],
                                }
                            ),
                            stderr="",
                        )
                    if cmd[1] == "inspect":
                        if _cm == "missing_cwd_inspect_agent_envelope":
                            insp_payload = {
                                "type": "single",
                                "data": {
                                    "agent": {"Id": _sid, "Cwd": str(_a), "Status": "idle"},
                                    "workspace": {"id": "ws-conf-14", "workspaceDirectory": str(_b)},
                                },
                            }
                        else:
                            insp_payload = {
                                "type": "single",
                                "data": {
                                    "Id": _sid,
                                    "Cwd": str(_a),
                                    "Status": "idle",
                                    "workspace": {
                                        "id": "ws-conf-14",
                                        "workspaceDirectory": str(_b),
                                        "projectRootPath": str(repo),
                                    },
                                },
                            }
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(insp_payload), stderr="")
                    if cmd[1] == "delete":
                        deleted_14.append(cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            fc14 = mock.MagicMock()
            fc14.node_id = "dev-laptop"
            fc14.report_task_progress.return_value = {"ok": True}
            fc14.read_board.return_value = {"head": 1, "messages": []}
            fc14.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v14},
                "members": [{"name": m14, "state": "working", "active_task_id": f"tsk_14_1_{idx14_1}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d14 = matrix_swarmd.MatrixSwarmDaemon(fc14)
            d14._cleanup_state_path = self.base / f"ledger_14_1_{idx14_1}.json"
            d14._report_result = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_14_1), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value=None):
                d14.execute_task(
                    {
                        "task_id": f"tsk_14_1_{idx14_1}",
                        "task_seq": 1,
                        "swarm_id": sw14,
                        "member_name": m14,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": m14,
                            "role": "author",
                            "workspace_mode": "worktree",
                            "owned_paths": ["d.py"],
                            "repo_root": str(repo),
                            "base_commit": sha_v14,
                            "branch_name": br14,
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": f"V14 #221-1 {c_mode}",
                        },
                    }
                )
            self.assertEqual(d14._report_result.call_args.kwargs["status"], "failed", f"mode={c_mode}")
            self.assertEqual(deleted_14, [sid_14], f"mode={c_mode}")
            self.assertEqual(d14._get_persisted_pending_list(sw14, m14), [], f"mode={c_mode}")

            fc14.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo)},
                "members": [{"name": m14, "state": "killed", "active_task_id": f"tsk_14_1_k_{idx14_1}"}],
            }
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_14_1):
                d14.execute_task(
                    {
                        "task_id": f"tsk_14_1_k_{idx14_1}",
                        "task_seq": 2,
                        "swarm_id": sw14,
                        "member_name": m14,
                        "action": "kill_worker",
                        "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
                    }
                )
            self.assertTrue(wt_b.is_dir(), f"mode={c_mode}")
            self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br14), f"mode={c_mode}")

        # 2) #221-1b: inherit 热唤醒，inspect 的 Cwd 指向其他目录、嵌套 workspace.workspaceDirectory 指向预期仓 -> 0 次 send，游标保持在 1！
        other_dir = self.base / "v14_other_dir"
        other_dir.mkdir()
        send_calls_14_1b: list[list[str]] = []

        def _run_14_1b_warm(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "inspect":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps(
                            {
                                "type": "single",
                                "data": {
                                    "Id": "p_warm_conf_1",
                                    "Cwd": str(other_dir),
                                    "Status": "idle",
                                    "workspace": {"workspaceDirectory": str(repo)},
                                },
                            }
                        ),
                        stderr="",
                    )
                if cmd[1] == "send":
                    send_calls_14_1b.append(list(cmd))
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"type": "single", "data": {"agentId": "p_warm_conf_1", "status": "sent"}}),
                        stderr="",
                    )
            return orig_sub_run(cmd, *a, **kw)

        fc14_1b = mock.MagicMock()
        fc14_1b.node_id = "dev-laptop"
        fc14_1b.report_task_progress.return_value = {"ok": True}
        fc14_1b.read_board.return_value = {
            "head": 2,
            "messages": [{"seq": 2, "author": "coordinator", "mentions": ["v_warm"], "body": "@v_warm audit v14"}],
        }
        fc14_1b.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_v14},
            "members": [{"name": "v_warm", "state": "working", "active_task_id": "tsk_14_1b_w", "last_seen_seq": 1}],
        }
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
            d14_1b = matrix_swarmd.MatrixSwarmDaemon(fc14_1b)
        d14_1b._cleanup_state_path = self.base / "ledger_14_1b.json"
        d14_1b._report_result = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_14_1b_warm):
            d14_1b.execute_task(
                {
                    "task_id": "tsk_14_1b_w",
                    "task_seq": 2,
                    "swarm_id": "swm_14_1b",
                    "member_name": "v_warm",
                    "action": "wake_worker",
                    "params": {
                        "member_name": "v_warm",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(repo),
                        "driver": "paseo",
                        "driver_session_id": "p_warm_conf_1",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "since_seq": 1,
                    },
                }
            )
        self.assertEqual(send_calls_14_1b, [])
        rep14_1b = d14_1b._report_result.call_args.kwargs
        self.assertEqual(rep14_1b["status"], "failed")
        self.assertIsNone(rep14_1b.get("last_seen_seq"))

        # 3) #221-2: 实包 Paseo 0.22.3 listAgents 输出 `{type:'list', data:[{id, shortId, name, provider, thinking, status:'error', cwd:'~/myrepo', workspaceId, ...}]}`（无 Title/title/Env）：
        # 按 CLI 的 HOME 展开 `~/` 并精确匹配整条席位标题和 nonce（@v_real 绝不误匹配 @v_real2），不误判 cwd_invalid / 不 delete，将失败会话 ID 保留在本地待清账本与 Hub 结果中！
        fake_home = self.base / "v14_cli_home"
        home_repo = fake_home / "myrepo"
        home_repo.mkdir(parents=True)
        _git(home_repo, "init", "-b", "main")
        _git(home_repo, "config", "user.email", "test@example.com")
        _git(home_repo, "config", "user.name", "Test")
        (home_repo / "app.py").write_text("ok = True\n", encoding="utf-8")
        _git(home_repo, "add", "app.py")
        _git(home_repo, "commit", "-m", "init")
        sha_home = _git(home_repo, "rev-parse", "HEAD")

        nonce_14_2: dict[str, str] = {}
        deleted_14_2: list[str] = []
        real_err_sid = "019b7700-2212-7000-8000-00000000e221"

        def _run_14_2_real_ls(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    for arg_s in cmd:
                        if isinstance(arg_s, str) and arg_s.startswith("MATRIX_SWARM_SPAWN_NONCE="):
                            nonce_14_2["v"] = arg_s.split("=", 1)[1]
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: REQUEST_OUTCOME_UNKNOWN")
                if cmd[1] == "ls":
                    nv = nonce_14_2["v"]
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps(
                            {
                                "type": "list",
                                "data": [
                                    {
                                        "id": "019b7700-other-prefix",
                                        "shortId": "019b770",
                                        "name": f"[swm_v14_real] @v_real2 [{nv}]",
                                        "provider": "codex/gpt-6.3-astra",
                                        "thinking": "max",
                                        "status": "idle",
                                        "cwd": "~/myrepo",
                                        "created": "just now",
                                        "createdAt": "2026-12-24T06:00:00.000Z",
                                        "updatedAt": "2026-12-24T06:00:01.000Z",
                                        "lastUserMessageAt": "2026-12-24T06:00:00.000Z",
                                        "archivedAt": None,
                                        "backgroundWork": None,
                                        "waitingOn": None,
                                        "background": False,
                                        "labels": {},
                                        "workspaceId": "ws-other-0223",
                                    },
                                    {
                                        "id": real_err_sid,
                                        "shortId": real_err_sid[:7],
                                        "name": f"[swm_v14_real] @v_real [{nv}]",
                                        "provider": "codex/gpt-6.3-astra",
                                        "thinking": "max",
                                        "status": "error",
                                        "cwd": "~/myrepo",
                                        "created": "just now",
                                        "createdAt": "2026-12-24T06:00:00.000Z",
                                        "updatedAt": "2026-12-24T06:00:01.000Z",
                                        "lastUserMessageAt": "2026-12-24T06:00:00.000Z",
                                        "archivedAt": None,
                                        "backgroundWork": None,
                                        "waitingOn": None,
                                        "background": False,
                                        "labels": {},
                                        "workspaceId": "ws-real-0223",
                                    },
                                ],
                            }
                        ),
                        stderr="",
                    )
                if cmd[1] == "logs":
                    return subprocess.CompletedProcess(cmd, 0, stdout="Error: agent turn failed immediately", stderr="")
                if cmd[1] == "delete":
                    deleted_14_2.append(cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        fc14_2 = mock.MagicMock()
        fc14_2.node_id = "dev-laptop"
        fc14_2.report_task_progress.return_value = {"ok": True}
        fc14_2.read_board.return_value = {"head": 1, "messages": []}
        fc14_2.get_swarm.return_value = {
            "swarm": {"repo_root": str(home_repo), "base_commit": sha_home},
            "members": [{"name": "v_real", "state": "working", "active_task_id": "tsk_14_2"}],
        }
        with mock.patch(
            "matrix_swarmd.discover_paseo_env",
            return_value=("/usr/local/bin/paseo", {"HOME": str(fake_home)}),
        ):
            d14_2 = matrix_swarmd.MatrixSwarmDaemon(fc14_2)
        d14_2._cleanup_state_path = self.base / "ledger_14_2.json"
        d14_2._report_result = mock.MagicMock()
        with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_14_2_real_ls):
            d14_2.execute_task(
                {
                    "task_id": "tsk_14_2",
                    "task_seq": 1,
                    "swarm_id": "swm_v14_real",
                    "member_name": "v_real",
                    "action": "spawn_worker",
                    "params": {
                        "member_name": "v_real",
                        "role": "verifier",
                        "workspace_mode": "inherit",
                        "owned_paths": [],
                        "repo_root": str(home_repo),
                        "driver": "paseo",
                        "provider_model": "codex/gpt-6.3-astra@max",
                        "brief": "Real Paseo 0.22.3 listAgents format",
                    },
                }
            )
        self.assertEqual(deleted_14_2, [])
        rep14_2 = d14_2._report_result.call_args.kwargs
        self.assertEqual(rep14_2["status"], "failed")
        self.assertEqual(rep14_2.get("driver_session_id"), real_err_sid)
        self.assertFalse(bool((rep14_2.get("data") or {}).get("cwd_invalid")))
        pts_14_2 = d14_2._get_persisted_pending_list("swm_v14_real", "v_real")
        self.assertEqual([pt.get("driver_session_id") for pt in pts_14_2], [real_err_sid])

        # 补充校验：仅 @v_real2 带同 nonce 时查询 @v_real 返回 none；Title 与 name 矛盾时返回 error fail-closed
        drv14_2 = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", {"HOME": str(fake_home)})
        with mock.patch(
            "matrix_swarmd.subprocess.run",
            return_value=subprocess.CompletedProcess(
                ["/usr/local/bin/paseo", "ls", "--json"],
                0,
                stdout=json.dumps(
                    {
                        "type": "list",
                        "data": [
                            {
                                "id": "019b7700-prefix2",
                                "name": "[swm_p] @a2 [spn_exact1]",
                                "status": "idle",
                                "cwd": "~/myrepo",
                            }
                        ],
                    }
                ),
                stderr="",
            ),
        ):
            self.assertEqual(drv14_2.reconcile_unknown_spawn("swm_p", "a", spawn_nonce="spn_exact1"), ("none", []))
        with mock.patch(
            "matrix_swarmd.subprocess.run",
            return_value=subprocess.CompletedProcess(
                ["/usr/local/bin/paseo", "ls", "--json"],
                0,
                stdout=json.dumps(
                    {
                        "type": "list",
                        "data": [
                            {
                                "id": "019b7700-title-conf",
                                "Title": "[swm_other] @other [spn_other]",
                                "name": "[swm_p] @a [spn_exact2]",
                                "status": "idle",
                                "cwd": "~/myrepo",
                            }
                        ],
                    }
                ),
                stderr="",
            ),
        ):
            self.assertEqual(drv14_2.reconcile_unknown_spawn("swm_p", "a", spawn_nonce="spn_exact2"), ("error", []))

        # 4) #221-3: rc=1，stdout 为 `single.data={Id:"new-agent", Cwd:wd, WorkspacePath:wd}`，stderr 为可重试 ACP 错误：
        # 无论 ls 返回 [] 还是命中本次 nonce，均严格 1 run + 1 ls + 0 CLI，未确认前绝不重跑第 2 次 run 或降级 CLI！
        for ls_hit_14_3 in (False, True):
            ops_14_3: list[str] = []
            nonce_14_3: dict[str, str] = {}

            def _run_14_3(cmd, *a, _hit=ls_hit_14_3, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    ops_14_3.append(cmd[1])
                    if cmd[1] == "run":
                        for arg_s in cmd:
                            if isinstance(arg_s, str) and arg_s.startswith("MATRIX_SWARM_SPAWN_NONCE="):
                                nonce_14_3["v"] = arg_s.split("=", 1)[1]
                        return subprocess.CompletedProcess(
                            cmd,
                            1,
                            stdout=json.dumps(
                                {
                                    "type": "single",
                                    "data": {
                                        "Id": "new-agent",
                                        "Cwd": str(repo),
                                        "WorkspacePath": str(repo),
                                    },
                                }
                            ),
                            stderr="Error: AGENT_CREATE_FAILED: ACP session does not expose model configuration",
                        )
                    if cmd[1] == "ls":
                        if not _hit:
                            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"type": "list", "data": []}), stderr="")
                        nv = nonce_14_3["v"]
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps(
                                {
                                    "type": "list",
                                    "data": [
                                        {
                                            "id": "new-agent",
                                            "shortId": "new-age",
                                            "name": f"[swm_14_3_{_hit}] @v_wsp [{nv}]",
                                            "status": "error",
                                            "cwd": str(repo),
                                            "workspaceId": None,
                                        }
                                    ],
                                }
                            ),
                            stderr="",
                        )
                    if cmd[1] == "logs":
                        return subprocess.CompletedProcess(cmd, 0, stdout="Error: ACP init failed", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            sw14_3 = f"swm_14_3_{ls_hit_14_3}"
            fc14_3 = mock.MagicMock()
            fc14_3.node_id = "dev-laptop"
            fc14_3.report_task_progress.return_value = {"ok": True}
            fc14_3.read_board.return_value = {"head": 1, "messages": [{"seq": 2, "author": "v_wsp", "body": "[done] should not run cli"}]}
            fc14_3.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v14},
                "members": [{"name": "v_wsp", "state": "working", "active_task_id": f"tsk_14_3_{ls_hit_14_3}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d14_3 = matrix_swarmd.MatrixSwarmDaemon(fc14_3)
            d14_3._cleanup_state_path = self.base / f"ledger_14_3_{ls_hit_14_3}.json"
            d14_3._report_result = mock.MagicMock()
            cli_spy_14_3 = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_14_3), \
                 mock.patch("matrix_swarmd.find_cli_binary", return_value="/usr/local/bin/codex"), \
                 mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn", cli_spy_14_3):
                d14_3.execute_task(
                    {
                        "task_id": f"tsk_14_3_{ls_hit_14_3}",
                        "task_seq": 1,
                        "swarm_id": sw14_3,
                        "member_name": "v_wsp",
                        "action": "spawn_worker",
                        "params": {
                            "member_name": "v_wsp",
                            "role": "verifier",
                            "workspace_mode": "inherit",
                            "owned_paths": [],
                            "repo_root": str(repo),
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": "Generic Id + WorkspacePath on rc=1",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                        },
                    }
                )
            self.assertEqual([op for op in ops_14_3 if op in ("run", "ls")], ["run", "ls"], f"hit={ls_hit_14_3}")
            cli_spy_14_3.assert_not_called()
            rep14_3 = d14_3._report_result.call_args.kwargs
            self.assertEqual(rep14_3["status"], "failed", f"hit={ls_hit_14_3}")
            if ls_hit_14_3:
                pts_14_3 = d14_3._get_persisted_pending_list(sw14_3, "v_wsp")
                self.assertEqual([pt.get("driver_session_id") for pt in pts_14_3], ["new-agent"])

    def test_v15_paseo_0223_server_slugify_fixed_point_nested_run_cwd_conflict_latch_and_cli_home_workspace_ready_retry(
        self,
    ) -> None:
        """#224-1..3: compute_paseo_worktree_slug 严格满足 Paseo Server 0.22.3 normalizeWorktreeSlug(slugify(x))==x 不动点（<=50、无 `_`/`--`/大写），服务端对 `--worktree-slug` 执行真实 slugify 建树后首启与 ACP 失败二次复用均通过；paseo run `single.data` 内 `agentId` 有效但 `Cwd=B` 与 `payload.workspace`/`result.workspace`/`workspace.worktree` 路径 `A` 冲突时直接锁存 `ws_receipt_conflict`，绝不被后续 `inspect=B` 覆盖入账或误删 B；CLI `HOME` 与 daemon `HOME` 不同时 `workspace_ready(~/worktrees/...)` + ACP 失败正确按 `run_cli_home` 还原并复用工作树完成第 2 次重试。"""
        orig_sub_run = subprocess.run
        import re as _re
        import shutil as _shutil

        def _paseo_0223_normalize_worktree_slug(raw_slug: str) -> str:
            # 1:1 复刻 @getpaseo/protocol/dist/branch-slug.js: validateBranchSlug(slugify(input))
            s = _re.sub(r"[^a-z0-9]+", "-", raw_slug.lower()).strip("-")
            if len(s) > 50:
                trunc = s[:50]
                last_h = trunc.rfind("-")
                s = trunc[:last_h] if last_h > 25 else trunc.rstrip("-")
            if not s or len(s) > 100 or not _re.fullmatch(r"[a-z0-9-/]+", s) or s.startswith("-") or s.endswith("-") or "--" in s:
                raise ValueError(f"Invalid worktree name: {s!r}")
            return s

        # 1) #224-1a: 多组含下划线、双连字符、大写、超长与空串样本的 slugify 不动点与碰撞隔离校验（若本机存在真实 Paseo 0.22.3 branch-slug.js 则同步用 node 实调核验！）
        slug_samples = [
            ("swm_000000000111", "audit"),
            ("swm_000000000111", "audit-"),
            ("swm-000000000111", "audit"),
            ("SWM_Upper__Case_99", "Sub__Author--V2"),
            ("swm_" + "x" * 60, "member_" + "y" * 60),
            ("___", "---"),
        ]
        generated_slugs: list[str] = []
        for sw_s, mb_s in slug_samples:
            sl = matrix_swarmd.compute_paseo_worktree_slug(sw_s, mb_s)
            self.assertLessEqual(len(sl), 50)
            self.assertNotIn("_", sl)
            self.assertNotIn("--", sl)
            self.assertEqual(_paseo_0223_normalize_worktree_slug(sl), sl, f"sample=({sw_s!r}, {mb_s!r})")
            generated_slugs.append(sl)
        self.assertEqual(len(set(generated_slugs)), len(slug_samples))

        real_branch_slug_js = Path(
            "/home/dev/.local/share/MatrixAIHub/paseo/cli-0.22.3/node_modules/@getpaseo/protocol/dist/branch-slug.js"
        )
        node_bin = _shutil.which("node")
        if node_bin and real_branch_slug_js.is_file():
            node_proc = orig_sub_run(
                [
                    node_bin,
                    "--input-type=module",
                    "-e",
                    (
                        f"import {{ slugify, validateBranchSlug }} from {json.dumps(real_branch_slug_js.as_uri())};"
                        f"const arr = {json.dumps(generated_slugs)};"
                        "const out = arr.map(s => ({in: s, slug: slugify(s), valid: validateBranchSlug(slugify(s)).valid}));"
                        "console.log(JSON.stringify(out));"
                    ),
                ],
                capture_output=True,
                text=True,
                timeout=10.0,
            )
            self.assertEqual(node_proc.returncode, 0, node_proc.stderr)
            for item in json.loads(node_proc.stdout):
                self.assertTrue(item["valid"])
                self.assertEqual(item["slug"], item["in"])

        repo = self.base / "v15_repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "e.py").write_text("v = 15\n", encoding="utf-8")
        _git(repo, "add", "e.py")
        _git(repo, "commit", "-m", "init")
        sha_v15 = _git(repo, "rev-parse", "HEAD")

        # 1b) #224-1b: 模拟 Paseo Server 对 `--worktree-slug` 强制执行 `_paseo_0223_normalize_worktree_slug` 生成目录（绝不直接回显入参）：
        # 测试 ① 首启直接成功（0 delete，worktree 与会话正常登记）；② 首轮建树后 ACP 瞬态失败 -> 第 2 轮复用已建规范化目录成功！
        for retry_mode in (False, True):
            sw15_1 = "swm_000000000111" if not retry_mode else "swm_000000000222"
            m15_1 = "audit-"
            br15_1 = f"swarm/{sw15_1}/{m15_1}"
            srv_wt_root = self.base / f"v15_srv_wts_{retry_mode}" / "worktrees"
            srv_wt_root.mkdir(parents=True)
            run_cmds_15_1: list[list[str]] = []
            deleted_15_1: list[str] = []
            created_srv_wt: dict[str, Path] = {}

            def _run_15_1_srv_slugify(cmd, *a, _rm=retry_mode, _root=srv_wt_root, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    if cmd[1] == "run":
                        run_cmds_15_1.append(list(cmd))
                        attempt_no = len(run_cmds_15_1)
                        if "--worktree-slug" in cmd:
                            req_slug = cmd[cmd.index("--worktree-slug") + 1]
                            req_br = cmd[cmd.index("--new-branch") + 1]
                            norm_slug = _paseo_0223_normalize_worktree_slug(req_slug)
                            wt_dir = _root / norm_slug
                            _git(repo, "worktree", "add", "-b", req_br, str(wt_dir), sha_v15)
                            created_srv_wt["p"] = wt_dir
                            if _rm and attempt_no == 1:
                                ws_ev = json.dumps(
                                    {
                                        "kind": "workspace",
                                        "phase": "workspace_ready",
                                        "workspaceId": "ws-15-1",
                                        "workspace": {
                                            "id": "ws-15-1",
                                            "workspaceDirectory": str(wt_dir),
                                            "projectRootPath": str(repo),
                                        },
                                    }
                                )
                                return subprocess.CompletedProcess(
                                    cmd,
                                    1,
                                    stdout=ws_ev,
                                    stderr="Error: AGENT_CREATE_FAILED: ACP session does not expose model configuration",
                                )
                            return subprocess.CompletedProcess(
                                cmd,
                                0,
                                stdout=json.dumps({"type": "single", "data": {"agentId": "p_15_ok_1", "cwd": str(wt_dir)}}),
                                stderr="",
                            )
                        cwd_arg = cmd[cmd.index("--cwd") + 1]
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps({"type": "single", "data": {"agentId": "p_15_ok_2", "cwd": cwd_arg}}),
                            stderr="",
                        )
                    if cmd[1] in ("inspect", "wait"):
                        wt_s = str(created_srv_wt["p"])
                        sid_s = "p_15_ok_2" if _rm else "p_15_ok_1"
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps({"type": "single", "data": {"Id": sid_s, "Cwd": wt_s, "Status": "idle"}}),
                            stderr="",
                        )
                    if cmd[1] == "logs":
                        return subprocess.CompletedProcess(cmd, 0, stdout="[done] slugify ok", stderr="")
                    if cmd[1] == "delete":
                        deleted_15_1.append(cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            fc15_1 = mock.MagicMock()
            fc15_1.node_id = "dev-laptop"
            fc15_1.report_task_progress.return_value = {"ok": True}
            fc15_1.read_board.return_value = {"head": 1, "messages": [{"seq": 2, "author": m15_1, "body": "[done] ok"}]}
            fc15_1.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v15},
                "members": [{"name": m15_1, "state": "working", "active_task_id": f"tsk_15_1_{retry_mode}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d15_1 = matrix_swarmd.MatrixSwarmDaemon(fc15_1)
            d15_1._cleanup_state_path = self.base / f"ledger_15_1_{retry_mode}.json"
            d15_1._report_result = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_15_1_srv_slugify):
                d15_1.execute_task(
                    {
                        "task_id": f"tsk_15_1_{retry_mode}",
                        "task_seq": 1,
                        "swarm_id": sw15_1,
                        "member_name": m15_1,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": m15_1,
                            "role": "author",
                            "workspace_mode": "worktree",
                            "owned_paths": ["e.py"],
                            "repo_root": str(repo),
                            "base_commit": sha_v15,
                            "branch_name": br15_1,
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": f"Server slugify retry={retry_mode}",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                            "timeout_sec": 0.4,
                        },
                    }
                )
            self.assertEqual(deleted_15_1, [], f"retry_mode={retry_mode}")
            self.assertEqual(len(run_cmds_15_1), 2 if retry_mode else 1, f"retry_mode={retry_mode}")
            if retry_mode:
                self.assertNotIn("--new-workspace", run_cmds_15_1[1])
                self.assertEqual(run_cmds_15_1[1][run_cmds_15_1[1].index("--cwd") + 1], str(created_srv_wt["p"]))
            rep15_1 = d15_1._report_result.call_args.kwargs
            self.assertEqual(rep15_1["status"], "succeeded", f"retry_mode={retry_mode}")
            self.assertEqual(rep15_1["worktree_path"], str(created_srv_wt["p"]), f"retry_mode={retry_mode}")
            pts15_1 = d15_1._get_persisted_pending_list(sw15_1, m15_1)
            self.assertEqual([pt.get("worktree_path") for pt in pts15_1], [str(created_srv_wt["p"])])

        # 2) #224-2: paseo run 返回 `single.data` 中 `agentId` 有效、`Cwd=B`，同时 `payload.workspace` / `result.workspace` / `workspace.worktree` 携带 `workspaceDirectory=A`：
        # 递归冲突位必须直接锁存，禁止调 `inspect=B` 覆盖入账，仅 delete(session_id)，kill(force=false) 0 次 worktree remove / branch -D！
        nested_run_shapes = ("payload_workspace", "result_workspace", "workspace_worktree")
        for idx15_2, shape_mode in enumerate(nested_run_shapes, start=1):
            sw15_2 = f"swm_v15_nc_{idx15_2}"
            m15_2 = "author_nc"
            br15_2 = f"swarm/{sw15_2}/{m15_2}"
            slug15_2 = matrix_swarmd.compute_paseo_worktree_slug(sw15_2, m15_2)
            wt_a2 = self.base / f"v15_ncA_{idx15_2}" / "worktrees" / slug15_2
            wt_b2 = self.base / f"v15_ncB_{idx15_2}" / "worktrees" / slug15_2
            wt_b2.parent.mkdir(parents=True)
            sid15_2 = f"p_15_nc_{idx15_2}"
            deleted_15_2: list[str] = []
            inspect_calls_15_2 = {"n": 0}

            def _run_15_2_nested_conf(cmd, *a, _sm=shape_mode, _a=wt_a2, _b=wt_b2, _br=br15_2, _sid=sid15_2, **kw):
                if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                    if cmd[1] == "run":
                        if not _b.exists():
                            _git(repo, "worktree", "add", "-b", _br, str(_b), sha_v15)
                        data_d: dict[str, object] = {"agentId": _sid, "Cwd": str(_b)}
                        if _sm == "payload_workspace":
                            data_d["payload"] = {"workspace": {"workspaceDirectory": str(_a)}}
                        elif _sm == "result_workspace":
                            data_d["result"] = {"workspace": {"workspaceDirectory": str(_a)}}
                        else:
                            data_d["workspace"] = {"worktree": {"workspaceDirectory": str(_a)}}
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps({"type": "single", "data": data_d}),
                            stderr="",
                        )
                    if cmd[1] == "inspect":
                        inspect_calls_15_2["n"] += 1
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout=json.dumps({"type": "single", "data": {"Id": _sid, "Cwd": str(_b), "Status": "idle"}}),
                            stderr="",
                        )
                    if cmd[1] == "delete":
                        deleted_15_2.append(cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return orig_sub_run(cmd, *a, **kw)

            fc15_2 = mock.MagicMock()
            fc15_2.node_id = "dev-laptop"
            fc15_2.report_task_progress.return_value = {"ok": True}
            fc15_2.read_board.return_value = {"head": 1, "messages": []}
            fc15_2.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo), "base_commit": sha_v15},
                "members": [{"name": m15_2, "state": "working", "active_task_id": f"tsk_15_2_{idx15_2}"}],
            }
            with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})):
                d15_2 = matrix_swarmd.MatrixSwarmDaemon(fc15_2)
            d15_2._cleanup_state_path = self.base / f"ledger_15_2_{idx15_2}.json"
            d15_2._report_result = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_15_2_nested_conf):
                d15_2.execute_task(
                    {
                        "task_id": f"tsk_15_2_{idx15_2}",
                        "task_seq": 1,
                        "swarm_id": sw15_2,
                        "member_name": m15_2,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": m15_2,
                            "role": "author",
                            "workspace_mode": "worktree",
                            "owned_paths": ["e.py"],
                            "repo_root": str(repo),
                            "base_commit": sha_v15,
                            "branch_name": br15_2,
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": f"Nested run conflict {shape_mode}",
                        },
                    }
                )
            self.assertEqual(inspect_calls_15_2["n"], 0, f"shape={shape_mode}")
            self.assertEqual(deleted_15_2, [sid15_2], f"shape={shape_mode}")
            self.assertEqual(d15_2._report_result.call_args.kwargs["status"], "failed", f"shape={shape_mode}")
            self.assertEqual(d15_2._get_persisted_pending_list(sw15_2, m15_2), [], f"shape={shape_mode}")

            fc15_2.get_swarm.return_value = {
                "swarm": {"repo_root": str(repo)},
                "members": [{"name": m15_2, "state": "killed", "active_task_id": f"tsk_15_2_k_{idx15_2}"}],
            }
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_15_2_nested_conf):
                d15_2.execute_task(
                    {
                        "task_id": f"tsk_15_2_k_{idx15_2}",
                        "task_seq": 2,
                        "swarm_id": sw15_2,
                        "member_name": m15_2,
                        "action": "kill_worker",
                        "params": {"driver": "paseo", "repo_root": str(repo), "workspace_mode": "worktree"},
                    }
                )
            self.assertTrue(wt_b2.is_dir(), f"shape={shape_mode}")
            self.assertTrue(matrix_swarmd.GitWorktreeManager.local_branch_exists(str(repo), br15_2), f"shape={shape_mode}")

        # 3) #224-3: CLI HOME 与 daemon HOME 不同时，首轮 `workspace_ready(~/worktrees/<slug>)` + ACP 瞬态失败 -> 按 `run_cli_home` 还原并持久化账本，第 2 轮复用该工作树成功！
        daemon_home_15 = self.base / "v15_daemon_home"
        cli_home_15 = self.base / "v15_paseo_cli_home"
        daemon_home_15.mkdir()
        (cli_home_15 / "worktrees").mkdir(parents=True)
        sw15_3 = "swm_v15_diffhome"
        m15_3 = "author_dh"
        br15_3 = f"swarm/{sw15_3}/{m15_3}"
        slug15_3 = matrix_swarmd.compute_paseo_worktree_slug(sw15_3, m15_3)
        cli_wt_15_3 = cli_home_15 / "worktrees" / slug15_3
        run_cmds_15_3: list[list[str]] = []

        def _run_15_3_diff_home(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "/usr/local/bin/paseo":
                if cmd[1] == "run":
                    run_cmds_15_3.append(list(cmd))
                    if len(run_cmds_15_3) == 1:
                        _git(repo, "worktree", "add", "-b", br15_3, str(cli_wt_15_3), sha_v15)
                        return subprocess.CompletedProcess(
                            cmd,
                            1,
                            stdout=json.dumps({"type": "workspace_ready", "path": f"~/worktrees/{slug15_3}"}),
                            stderr="Error: AGENT_CREATE_FAILED: ACP session does not expose model configuration",
                        )
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"type": "single", "data": {"agentId": "p_15_dh_ok", "cwd": str(cli_wt_15_3)}}),
                        stderr="",
                    )
                if cmd[1] in ("inspect", "wait"):
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"type": "single", "data": {"Id": "p_15_dh_ok", "Cwd": str(cli_wt_15_3), "Status": "idle"}}),
                        stderr="",
                    )
                if cmd[1] == "logs":
                    return subprocess.CompletedProcess(cmd, 0, stdout="[done] diff home ok", stderr="")
            return orig_sub_run(cmd, *a, **kw)

        fc15_3 = mock.MagicMock()
        fc15_3.node_id = "dev-laptop"
        fc15_3.report_task_progress.return_value = {"ok": True}
        fc15_3.read_board.return_value = {"head": 1, "messages": [{"seq": 2, "author": m15_3, "body": "[done] ok"}]}
        fc15_3.get_swarm.return_value = {
            "swarm": {"repo_root": str(repo), "base_commit": sha_v15},
            "members": [{"name": m15_3, "state": "working", "active_task_id": "tsk_15_3"}],
        }
        with mock.patch.dict(os.environ, {"HOME": str(daemon_home_15)}), \
             mock.patch(
                 "matrix_swarmd.discover_paseo_env",
                 return_value=("/usr/local/bin/paseo", {"HOME": str(cli_home_15)}),
             ):
            d15_3 = matrix_swarmd.MatrixSwarmDaemon(fc15_3)
            d15_3._cleanup_state_path = self.base / "ledger_15_3.json"
            d15_3._report_result = mock.MagicMock()
            with mock.patch("matrix_swarmd.subprocess.run", side_effect=_run_15_3_diff_home):
                d15_3.execute_task(
                    {
                        "task_id": "tsk_15_3",
                        "task_seq": 1,
                        "swarm_id": sw15_3,
                        "member_name": m15_3,
                        "action": "spawn_worker",
                        "params": {
                            "member_name": m15_3,
                            "role": "author",
                            "workspace_mode": "worktree",
                            "owned_paths": ["e.py"],
                            "repo_root": str(repo),
                            "base_commit": sha_v15,
                            "branch_name": br15_3,
                            "driver": "paseo",
                            "provider_model": "codex/gpt-6.3-astra@max",
                            "brief": "CLI HOME != daemon HOME workspace_ready tilde retry",
                            "_paseo_spawn_retry_backoff_sec": 0.01,
                            "timeout_sec": 0.4,
                        },
                    }
                )
        self.assertEqual(len(run_cmds_15_3), 2)
        self.assertNotIn("--new-workspace", run_cmds_15_3[1])
        self.assertEqual(run_cmds_15_3[1][run_cmds_15_3[1].index("--cwd") + 1], str(cli_wt_15_3))
        self.assertEqual(d15_3._report_result.call_args.kwargs["status"], "succeeded")


if __name__ == "__main__":
    unittest.main()
