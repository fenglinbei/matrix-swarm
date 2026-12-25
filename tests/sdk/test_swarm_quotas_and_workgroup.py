"""SDK 额度脱敏解析、无头 Paseo/CLI 权限修复与外部会话接入工作群单元测试。"""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from unittest.mock import MagicMock

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_SDK_DIR = str(_REPO_ROOT / "matrix_swarm" / "sdk")

from matrix_swarm.sdk import matrix_swarm as ms, matrix_swarmd as msd  # noqa: E402


class SwarmQuotaAndWorkgroupSdkTests(unittest.TestCase):
    def test_mask_local_account_label_and_iso_epoch(self) -> None:
        self.assertEqual(ms.mask_local_account_label("devuser12345@example.com"), "de•••@example.com")
        self.assertEqual(ms.mask_local_account_label("Pro (alice_dev@example.com) sk-abcdefghijkl123456"), "Pro (al•••@example.com) [REDACTED]")
        self.assertEqual(ms.mask_local_account_label("ab@example.org"), "a•••@example.org")
        self.assertEqual(ms.mask_local_account_label("de•••@example.com"), "de•••@example.com")
        ts = ms._parse_iso_to_epoch("2026-12-22T03:15:07Z")
        self.assertIsNotNone(ts)
        self.assertGreater(int(ts or 0), 1700000000)

    def test_paseo_spawn_injects_autonomous_modes(self) -> None:
        drv = msd.PaseoWorkerDriver("/usr/local/bin/paseo", dict(os.environ))
        with tempfile.TemporaryDirectory() as tmpdir, \
             mock.patch("matrix_swarmd._is_valid_git_repo_dir", return_value=True):
            return self._assert_paseo_spawn_modes(drv, tmpdir)

    def _assert_paseo_spawn_modes(self, drv: msd.PaseoWorkerDriver, repo_dir: str) -> None:
        claude_cmd = drv.build_spawn_cmd(
            "swm_test123",
            {
                "member_name": "ui-author",
                "role": "author",
                "provider_model": "claude/claude-opus-5-5",
                "repo_root": repo_dir,
                "workspace_mode": "worktree",
            },
            "Build UI",
        )
        self.assertIn("--mode", claude_cmd)
        self.assertIn("bypassPermissions", claude_cmd)

        codex_verifier_cmd = drv.build_spawn_cmd(
            "swm_test123",
            {
                "member_name": "code-verifier",
                "role": "verifier",
                "provider_model": "codex/gpt-6.3-astra",
                "repo_root": repo_dir,
                "workspace_mode": "inherit",
            },
            "Verify code",
        )
        self.assertIn("--mode", codex_verifier_cmd)
        self.assertIn("auto-review", codex_verifier_cmd)
        self.assertIn("--thinking", codex_verifier_cmd)
        self.assertIn("max", codex_verifier_cmd)

        # 验证仅保留五大白名单模型过滤（Opus 默认升级至 5.6，保留 5.5 供大模型研究回退），彻底剔除 Astra 6 / Terra / Sol / Sonnet
        self.assertEqual(ms.filter_whitelist_models_for_family("codex", ["gpt-6-astra", "gpt-6.2-sol", "gpt-6.1-terra"]), [])
        self.assertIn("gpt-6.3-astra@max", ms.filter_whitelist_models_for_family("codex", ["gpt-6.3-astra", "gpt-6.2-sol"]))
        self.assertEqual(ms.filter_whitelist_models_for_family("claude", ["claude-sonnet-5-5", "claude-sonnet-5[1m]", "claude-fable-5-2"]), [])
        claude_filtered = ms.filter_whitelist_models_for_family("claude", ["claude-opus-5-6", "claude-opus-5-5", "claude-sonnet-5-5"])
        self.assertIn("claude-opus-5-6@max", claude_filtered)
        self.assertIn("claude-opus-5-5@max", claude_filtered)
        self.assertEqual(ms.split_provider_model_and_effort("opus"), ("claude/claude-opus-5-6", "claude-opus-5-6", "claude", "max"))
        self.assertEqual(ms.split_provider_model_and_effort("opus5.5"), ("claude/claude-opus-5-5", "claude-opus-5-5", "claude", "max"))

        codex_author_cmd = drv.build_spawn_cmd(
            "swm_test123",
            {
                "member_name": "code-author",
                "role": "author",
                "provider_model": "codex/gpt-6.3-astra",
                "repo_root": repo_dir,
                "workspace_mode": "worktree",
            },
            "Write code",
        )
        self.assertIn("full-access", codex_author_cmd)

    def test_direct_cli_non_interactive_approval_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_codex = Path(td) / "codex"
            fake_codex.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_codex.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{td}{os.pathsep}{old_path}"
            try:
                cmd_init, fam = msd.DirectCliWorkerDriver.build_cli_command(
                    "codex/gpt-6.3-astra",
                    "Audit code",
                    role="verifier",
                )
                self.assertEqual(fam, "codex")
                self.assertIn("--approve-for-me", cmd_init)
                self.assertIn("read-only", cmd_init)

                cmd_resume, _ = msd.DirectCliWorkerDriver.build_cli_command(
                    "codex/gpt-6.3-astra",
                    "Follow up",
                    session_id="01a299a4-03dc-7122-8608-51743f09a621",
                    role="verifier",
                )
                self.assertIn('approval_policy="never"', cmd_resume)
            finally:
                os.environ["PATH"] = old_path

    def test_mcp_external_session_safe_peer_identity_and_auto_node_add(self) -> None:
        fake_client = MagicMock()
        fake_client.node_id = "dev-laptop"
        fake_client.hub_url = "http://127.0.0.1:18770"
        fake_client.join_workgroup.return_value = {
            "ok": True,
            "swarm_id": "swm_abc123",
            "joined_as": "codex-dev-laptop",
            "head_seq": 7,
            "join_digest": {"milestone_posts": [], "recent_messages": []},
        }
        fake_client.add_member.return_value = {"ok": True}

        # 确保未传 MATRIX_SWARM_MEMBER 时外部会话不会默认冒充 coordinator
        old_mem = os.environ.pop("MATRIX_SWARM_MEMBER", None)
        try:
            sess = ms.SwarmMcpSession(fake_client, agent_kind="codex")
            self.assertEqual(sess.member_name, "codex-dev-laptop")
            res = sess.dispatch_tool("swarm", {"action": "join", "query": "StartLine", "role": "verifier"})
            self.assertEqual(res["joined_as"], "codex-dev-laptop")
            self.assertEqual(sess.swarm_id, "swm_abc123")

            # add 未传 node_id 时应传 'auto' + preferred_node，交给 Hub 按实时额度择优
            sess.dispatch_tool("swarm", {"action": "add", "name": "helper", "role": "author"})
            _, kwargs = fake_client.add_member.call_args
            self.assertEqual(kwargs["node_id"], "auto")
            self.assertEqual(kwargs["preferred_node"], "dev-laptop")
        finally:
            if old_mem is not None:
                os.environ["MATRIX_SWARM_MEMBER"] = old_mem


if __name__ == "__main__":
    unittest.main()
