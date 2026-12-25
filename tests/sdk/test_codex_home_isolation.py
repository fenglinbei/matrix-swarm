"""后台受管 Codex Worker 专属 CODEX_HOME 隔离、CLI 无痕/唤醒防裂变与未合入工作树保护测试。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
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


class TestCodexHomeIsolationAndAntiSpam(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.user_codex = self.base / "user_dot_codex"
        self.iso_codex = self.base / "isolated_codex_home"
        self.user_codex.mkdir(parents=True)

        (self.user_codex / "auth.json").write_text(
            json.dumps(
                {
                    "auth_mode": "chatgpt",
                    "tokens": {
                        "account_id": "acct_primary_1",
                        "access_token": "tok_v1",
                        "refresh_token": "ref_v1",
                    },
                }
            ),
            encoding="utf-8",
        )
        (self.user_codex / "config.toml").write_text(
            'model = "gpt-6.3-astra"\n'
            'model_reasoning_effort = "ultra"\n'
            "[tui]\n"
            "screen_reader_detection_done = true\n\n"
            "[marketplaces.openai-bundled]\n"
            'source = "/tmp/bundled"\n\n'
            '[plugins."visualize@openai-bundled"]\n'
            "enabled = true\n\n"
            "[model_providers.custom_gw]\n"
            'base_url = "https://api.example.com/v1"\n\n'
            "[mcp_servers.heavy_personal_tool]\n"
            'command = "/usr/bin/node"\n'
            'args = ["heavy.js"]\n\n'
            '[projects."/home/demo/trusted_a"]\n'
            'trust_level = "trusted"\n\n'
            "# BEGIN MATRIX_SWARM_MCP\n"
            "[mcp_servers.matrix_swarm]\n"
            'command = "/usr/bin/python3"\n'
            'args = ["-I", "-B", "/opt/matrix_swarm.py", "mcp", "--agent-kind", "codex"]\n'
            "# END MATRIX_SWARM_MCP\n",
            encoding="utf-8",
        )
        (self.user_codex / "models_cache.json").write_text(
            json.dumps({"models": [{"slug": "gpt-6.3-astra"}]}),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ensure_swarm_codex_home_strips_desktop_bloat_and_syncs_oauth_safely(self) -> None:
        wt_target = self.base / "worktree_target"
        wt_target.mkdir()
        env = {
            "MATRIX_USER_CODEX_HOME": str(self.user_codex),
            "MATRIX_SWARM_CODEX_HOME": str(self.iso_codex),
        }

        out_dir = matrix_swarm.ensure_swarm_codex_home(
            base_env=env,
            trusted_paths=[str(wt_target)],
        )
        self.assertEqual(out_dir, str(self.iso_codex))
        self.assertTrue((self.iso_codex / "auth.json").is_file())
        self.assertTrue((self.iso_codex / "models_cache.json").is_file())
        if os.name != "nt":
            self.assertEqual(self.iso_codex.stat().st_mode & 0o777, 0o700)
            self.assertEqual((self.iso_codex / "auth.json").stat().st_mode & 0o777, 0o600)
            self.assertEqual((self.iso_codex / "config.toml").stat().st_mode & 0o777, 0o600)

        iso_toml = (self.iso_codex / "config.toml").read_text(encoding="utf-8")
        self.assertIn('model = "gpt-6.3-astra"', iso_toml)
        self.assertIn("[model_providers.custom_gw]", iso_toml)
        self.assertIn("[mcp_servers.matrix_swarm]", iso_toml)
        self.assertIn('/home/demo/trusted_a', iso_toml)
        self.assertIn(str(wt_target.resolve()), iso_toml)
        # 剥离桌面 UI 插件与其他重型个人 MCP
        self.assertNotIn("[tui]", iso_toml)
        self.assertNotIn("marketplaces.", iso_toml)
        self.assertNotIn("visualize@openai-bundled", iso_toml)
        self.assertNotIn("heavy_personal_tool", iso_toml)

        # 同账号后台刷新的较新 OAuth access_token 不应被旧 mtime 的个人 auth.json 回退覆盖
        refreshed_payload = {
            "auth_mode": "chatgpt",
            "tokens": {
                "account_id": "acct_primary_1",
                "access_token": "tok_refreshed_in_bg",
                "refresh_token": "ref_v2",
            },
        }
        (self.iso_codex / "auth.json").write_text(json.dumps(refreshed_payload), encoding="utf-8")
        now_ts = time.time()
        os.utime(self.user_codex / "auth.json", (now_ts - 60, now_ts - 60))
        os.utime(self.iso_codex / "auth.json", (now_ts + 10, now_ts + 10))
        matrix_swarm.ensure_swarm_codex_home(base_env=env)
        kept_auth = json.loads((self.iso_codex / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(kept_auth["tokens"]["access_token"], "tok_refreshed_in_bg")

        # 用户切换了新账号时（即便 mtime 相同或更新）必须立即同步新账号凭证
        switched_payload = {
            "auth_mode": "chatgpt",
            "tokens": {
                "account_id": "acct_switched_2",
                "access_token": "tok_new_acct",
            },
        }
        (self.user_codex / "auth.json").write_text(json.dumps(switched_payload), encoding="utf-8")
        os.utime(self.user_codex / "auth.json", (now_ts + 20, now_ts + 20))
        matrix_swarm.ensure_swarm_codex_home(base_env=env)
        synced_auth = json.loads((self.iso_codex / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(synced_auth["tokens"]["account_id"], "acct_switched_2")

        # 拒绝符号链接 CODEX_HOME
        if os.name != "nt":
            sym_home = self.base / "sym_codex_home"
            sym_home.symlink_to(self.iso_codex)
            with self.assertRaises(RuntimeError):
                matrix_swarm.ensure_swarm_codex_home(
                    base_env={**env, "MATRIX_SWARM_CODEX_HOME": str(sym_home)}
                )

    def test_paseo_driver_injects_isolated_codex_home_and_unwraps_single_envelope(self) -> None:
        repo_dir = self.base / "repo"
        repo_dir.mkdir()
        _git(repo_dir, "init")
        p_env = {
            **os.environ,
            "MATRIX_USER_CODEX_HOME": str(self.user_codex),
            "MATRIX_SWARM_CODEX_HOME": str(self.iso_codex),
        }
        drv = matrix_swarmd.PaseoWorkerDriver("/usr/local/bin/paseo", p_env)

        codex_cmd = drv.build_spawn_cmd(
            "swm_iso1",
            {
                "member_name": "verifier",
                "role": "verifier",
                "provider_model": "codex/gpt-6.3-astra@max",
                "repo_root": str(repo_dir),
                "workspace_mode": "inherit",
            },
            "Audit changes",
        )
        self.assertIn(f"CODEX_HOME={self.iso_codex}", codex_cmd)

        claude_cmd = drv.build_spawn_cmd(
            "swm_iso1",
            {
                "member_name": "visual",
                "role": "visual-verifier",
                "provider_model": "claude/claude-opus-5-6@max",
                "repo_root": str(repo_dir),
                "workspace_mode": "inherit",
            },
            "Check UI",
        )
        self.assertFalse(any(str(a).startswith("CODEX_HOME=") for a in claude_cmd))

        # 验证 Paseo 0.22+ `{"type":"single","data":{...}}` 外壳在 spawn 与 inspect 中均可正确提取 ID 与 Cwd
        wrapped_resp = json.dumps(
            {"type": "single", "data": {"Id": "p_wrapped_01", "Cwd": str(repo_dir), "Status": "idle"}}
        )
        with mock.patch(
            "matrix_swarmd.subprocess.run",
            return_value=subprocess.CompletedProcess(args=["paseo"], returncode=0, stdout=wrapped_resp, stderr=""),
        ):
            sp_res = drv.spawn(
                "swm_iso1",
                {
                    "member_name": "verifier",
                    "role": "verifier",
                    "provider_model": "codex/gpt-6.3-astra@max",
                    "repo_root": str(repo_dir),
                    "workspace_mode": "inherit",
                },
                "Audit changes",
                resolved_cwd=str(repo_dir),
            )
            self.assertEqual(sp_res["driver_session_id"], "p_wrapped_01")
            self.assertEqual(sp_res["worktree_path"], str(repo_dir))
            self.assertTrue((self.iso_codex / "config.toml").is_file())

            insp_res = drv.inspect("p_wrapped_01")
            self.assertEqual(insp_res.get("Id"), "p_wrapped_01")
            self.assertEqual(matrix_swarmd._extract_paseo_cwd(insp_res), str(repo_dir))

    def test_direct_cli_codex_home_ephemeral_and_nested_ndjson_thread_id(self) -> None:
        with mock.patch("matrix_swarmd.find_cli_binary", return_value="/bin/codex"):
            cmd_eph, fam = matrix_swarmd.DirectCliWorkerDriver.build_cli_command(
                "codex/gpt-6.3-astra@max",
                "One-shot audit",
                role="verifier",
                ephemeral=True,
            )
            self.assertEqual(fam, "codex")
            self.assertIn("--ephemeral", cmd_eph)

            cmd_norm, _ = matrix_swarmd.DirectCliWorkerDriver.build_cli_command(
                "codex/gpt-6.3-astra@max",
                "Multi-turn audit",
                role="verifier",
                ephemeral=False,
            )
            self.assertNotIn("--ephemeral", cmd_norm)

        ndjson_stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread": {"id": "01a2beef-1111-7222-8333-444455556666"}}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "msg_1", "type": "agent_message", "text": "[done] @coordinator LGTM #5"},
                    }
                ),
            ]
        )
        captured_env = {}

        def _fake_run(cmd, cwd=None, env=None, **kwargs):
            captured_env.update(env or {})
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=ndjson_stdout, stderr="")

        with mock.patch("matrix_swarmd.find_cli_binary", return_value="/bin/codex"), \
             mock.patch.dict(
                 os.environ,
                 {
                     "MATRIX_USER_CODEX_HOME": str(self.user_codex),
                     "MATRIX_SWARM_CODEX_HOME": str(self.iso_codex),
                 },
                 clear=False,
             ), \
             mock.patch("matrix_swarmd.subprocess.run", side_effect=_fake_run):
            res = matrix_swarmd.DirectCliWorkerDriver.run_turn(
                swarm_id="swm_cli_nd",
                member_name="verifier",
                provider_model="codex/gpt-6.3-astra@max",
                cwd=str(self.base),
                prompt="Verify #5",
                role="verifier",
            )
        self.assertEqual(captured_env.get("CODEX_HOME"), str(self.iso_codex))
        self.assertEqual(res["driver_session_id"], "01a2beef-1111-7222-8333-444455556666")
        self.assertEqual(res["summary"], "[done] @coordinator LGTM #5")

    def test_cleanup_isolated_codex_session_and_preserve_worktree_on_kill(self) -> None:
        # 1. 验证隔离目录 rollout JSONL 精准清理且绝不误删个人 ~/.codex
        sid = "01a2cafe-9999-7000-8111-222233334444"
        iso_sess_dir = self.iso_codex / "sessions" / "2026" / "12" / "23"
        user_sess_dir = self.user_codex / "sessions" / "2026" / "12" / "23"
        iso_sess_dir.mkdir(parents=True)
        user_sess_dir.mkdir(parents=True)
        iso_file = iso_sess_dir / f"rollout-2026-12-23T22-00-00-{sid}.jsonl"
        other_iso_file = iso_sess_dir / "rollout-2026-12-23T22-00-00-01a20000-0000-7000-8000-000000000001.jsonl"
        user_same_id_file = user_sess_dir / f"rollout-2026-12-23T22-00-00-{sid}.jsonl"
        for f in (iso_file, other_iso_file, user_same_id_file):
            f.write_text("{}\n", encoding="utf-8")

        env = {
            "MATRIX_USER_CODEX_HOME": str(self.user_codex),
            "MATRIX_SWARM_CODEX_HOME": str(self.iso_codex),
        }
        removed = matrix_swarm.cleanup_swarm_codex_session(sid, base_env=env)
        self.assertEqual(removed, 1)
        self.assertFalse(iso_file.exists())
        self.assertTrue(other_iso_file.exists())
        self.assertTrue(user_same_id_file.exists())

        # 2. 验证 kill_worker 在 preserve_worktree=True 时仅销毁 Paseo 会话、保留未合入 Git 工作树与分支
        repo = self.base / "wt_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / "a.txt").write_text("base\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")

        wt_str, br_name, _ = matrix_swarmd.GitWorktreeManager.ensure_worktree(
            str(repo),
            swarm_id="swm_pres",
            member_name="author1",
            base_ref=base_sha,
        )
        wt_path = Path(wt_str)
        (wt_path / "a.txt").write_text("unmerged change\n", encoding="utf-8")
        _git(wt_path, "add", "a.txt")
        _git(wt_path, "commit", "-m", "wip unmerged")

        fake_client = mock.MagicMock()
        fake_client.node_id = "gpu-box-01"
        fake_client.report_task_progress.return_value = {"ok": True}
        with mock.patch("matrix_swarmd.discover_paseo_env", return_value=("/bin/paseo", dict(env))):
            daemon = matrix_swarmd.MatrixSwarmDaemon(fake_client)
        daemon.paseo_driver = mock.MagicMock()

        daemon.execute_task(
            {
                "task_id": "tsk_closeout_pres",
                "swarm_id": "swm_pres",
                "member_name": "author1",
                "action": "kill_worker",
                "task_seq": 2,
                "params": {
                    "driver": "paseo",
                    "driver_session_id": "p_unmerged_sess",
                    "worktree_path": wt_str,
                    "branch_name": br_name,
                    "repo_root": str(repo),
                    "preserve_worktree": True,
                },
            }
        )
        daemon.paseo_driver.delete.assert_called_once_with("p_unmerged_sess")
        self.assertTrue(wt_path.is_dir())
        self.assertEqual(_git(repo, "rev-parse", "--verify", f"refs/heads/{br_name}") != "", True)

    def test_setup_swarm_node_configures_isolated_codex_home_and_paseo_config(self) -> None:
        from matrix_swarm import mcp_wire as mod

        fake_home = self.base / "fake_home"
        (fake_home / ".codex").mkdir(parents=True)
        (fake_home / ".codex" / "auth.json").write_text('{"OPENAI_API_KEY":"sk-test"}', encoding="utf-8")
        paseo_cfg = fake_home / ".local" / "share" / "MatrixAIHub" / "paseo" / "home" / "config.json"
        paseo_cfg.parent.mkdir(parents=True)
        paseo_cfg.write_text(json.dumps({"daemon": {"listen": "/tmp/p.sock"}}), encoding="utf-8")

        with mock.patch("pathlib.Path.home", return_value=fake_home), \
             mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MATRIX_SWARM_CODEX_HOME", None)
            os.environ.pop("MATRIX_USER_CODEX_HOME", None)
            rep = mod.configure_node_mcp(
                python_exe=sys.executable,
                swarm_script=SDK_DIR / "matrix_swarm.py",
                skill_src=REPO_ROOT / "matrix_swarm" / "skills" / "matrix-swarm" / "SKILL.md",
            )
        expected_iso = str(fake_home / ".local" / "share" / "MatrixAIHub" / "codex-swarm-home")
        self.assertEqual(rep.get("swarm_codex_home"), expected_iso)
        self.assertTrue(rep.get("paseo_codex_home_configured"))
        updated_paseo = json.loads(paseo_cfg.read_text(encoding="utf-8"))
        self.assertEqual(
            updated_paseo["agents"]["providers"]["codex"]["env"]["CODEX_HOME"],
            expected_iso,
        )


if __name__ == "__main__":
    unittest.main()
