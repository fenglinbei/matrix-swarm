"""5 客户端幂等 MCP 织入/卸载、统一 CLI 安全红线与 30 楼零 Token Demo 回放测试。"""

from __future__ import annotations

import http.server
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.parse

from matrix_swarm import cli, demo_fixture, mcp_wire


class _DemoMockHubHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_json(self, code: int, data: dict) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/v1/auth/session":
            self._send_json(
                200,
                {
                    "authenticated": True,
                    "auth_mode": "local",
                    "user_email": "local@matrix.localhost",
                    "auth_user": "local",
                    "csrf_token": "csrf_demo_secret_123",
                    "login_url": None,
                },
            )
            return
        if parsed.path == "/ingest/v1/swarm/models":
            auth = self.headers.get("Authorization", "")
            if auth == "Bearer mx_localdemo001":
                self._send_json(200, {"models": []})
            else:
                self._send_json(401, {"detail": "unauthorized"})
            return
        if parsed.path == "/ingest/v1/quotas":
            self._send_json(200, {"accounts": []})
            return
        self._send_json(404, {"detail": f"unhandled GET {parsed.path}"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        parsed = urllib.parse.urlparse(self.path)
        srv = self.server  # type: ignore[attr-defined]

        if parsed.path.startswith("/api/v1/"):
            if self.headers.get("X-Matrix-CSRF") != "csrf_demo_secret_123":
                self._send_json(403, {"detail": "CSRF validation failed"})
                return

        if parsed.path in ("/ingest/v1/swarm", "/api/v1/swarm"):
            srv.created_swarm = body
            self._send_json(
                200,
                {"swarm": {"swarm_id": "swm_demo30", "coordinator_epoch": 1, "head_seq": 0}},
            )
            return
        if parsed.path in ("/ingest/v1/swarm/swm_demo30/channels", "/api/v1/swarm/swm_demo30/channels"):
            srv.channels.append(body)
            self._send_json(200, {"ok": True})
            return
        if parsed.path in ("/ingest/v1/swarm/swm_demo30/members", "/api/v1/swarm/swm_demo30/members"):
            srv.members.append(body)
            self._send_json(200, {"ok": True})
            return
        if parsed.path in ("/ingest/v1/swarm/swm_demo30/messages", "/api/v1/swarm/swm_demo30/messages"):
            srv.seq += 1
            srv.messages.append({"seq": srv.seq, **body})
            self._send_json(200, {"ok": True, "message": {"seq": srv.seq, **body}})
            return
        if parsed.path.startswith("/ingest/v1/swarm/swm_demo30/members/") and parsed.path.endswith("/artifact"):
            member_name = parsed.path.split("/")[6]
            srv.artifacts.append((member_name, body))
            if getattr(srv, "simulate_system_posts", False) and body.get("block_reason") == "out_of_scope":
                srv.seq += 1
                srv.messages.append({"seq": srv.seq, "author": "system", "kind": "alert", "text": "out_of_scope system notice"})
            self._send_json(200, {"ok": True})
            return
        if parsed.path == "/ingest/v1/quotas/sync":
            srv.quotas_synced = body.get("items") or []
            self._send_json(200, {"ok": True})
            return
        self._send_json(404, {"detail": f"unhandled POST {parsed.path}"})

    def do_PATCH(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        parsed = urllib.parse.urlparse(self.path)
        srv = self.server  # type: ignore[attr-defined]
        if parsed.path.startswith("/ingest/v1/swarm/swm_demo30/members/"):
            member_name = parsed.path.split("/")[6]
            srv.patches.append((member_name, body))
            if getattr(srv, "simulate_system_posts", False) and (
                body.get("block_reason") == "quota" or body.get("action") == "model"
            ):
                srv.seq += 1
                srv.messages.append({"seq": srv.seq, "author": "system", "kind": "status", "text": "system hook post"})
            self._send_json(200, {"ok": True})
            return
        self._send_json(404, {"detail": f"unhandled PATCH {parsed.path}"})


class TestFiveClientMcpWireAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_five_clients_idempotent_wire_backup_and_clean_uninstall(self) -> None:
        fake_home = self.base / "home"
        fake_home.mkdir()

        # 预先写入各客户端既有用户配置，验证 .bak 备份与无损卸载保留其他 MCP
        claude_cfg = fake_home / ".claude.json"
        claude_orig = json.dumps({"mcpServers": {"existing-fs": {"command": "npx", "args": ["fs"]}}}, indent=2) + "\n"
        claude_cfg.write_text(claude_orig, encoding="utf-8")

        codex_cfg = fake_home / ".codex" / "config.toml"
        codex_cfg.parent.mkdir(parents=True)
        codex_orig = 'model = "gpt-5.4"\n\n[mcp_servers.user_tool]\ncommand = "uvx"\n'
        codex_cfg.write_text(codex_orig, encoding="utf-8")

        agy_cfg = fake_home / ".gemini" / "config" / "mcp_config.json"
        agy_cfg.parent.mkdir(parents=True)
        agy_cfg.write_text(json.dumps({"mcpServers": {"keep-me": {"command": "echo"}}}), encoding="utf-8")

        cursor_cfg = fake_home / ".cursor" / "mcp.json"
        cursor_cfg.parent.mkdir(parents=True)
        cursor_cfg.write_text(json.dumps({"mcpServers": {"cursor-user": {"command": "node"}}}), encoding="utf-8")

        windsurf_cfg = fake_home / ".codeium" / "windsurf" / "mcp_config.json"
        windsurf_cfg.parent.mkdir(parents=True)
        windsurf_cfg.write_text(json.dumps({"mcpServers": {"ws-user": {"command": "python3"}}}), encoding="utf-8")

        # 第一次织入：带自定义命令、hub_url 与 node_token
        rep1 = mcp_wire.configure_node_mcp(
            home_dir=fake_home,
            command="/usr/local/bin/matrix-swarm",
            hub_url="http://127.0.0.1:18770",
            node_token="mx_deadbeef00112233",
        )
        self.assertEqual(set(rep1["clients"].keys()), {"claude", "codex", "antigravity", "cursor", "windsurf"})
        self.assertTrue(rep1["skill_installed"])
        for cname in ("claude", "codex", "antigravity", "cursor", "windsurf"):
            self.assertIn(cname, rep1["backups"])
            self.assertTrue(Path(rep1["backups"][cname]).is_file())

        # 验证 5 客户端全部包含 matrix-swarm 条目与环境变量，且原有条目保留
        for jpath, kept_key in (
            (claude_cfg, "existing-fs"),
            (agy_cfg, "keep-me"),
            (cursor_cfg, "cursor-user"),
            (windsurf_cfg, "ws-user"),
        ):
            parsed = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertIn(kept_key, parsed["mcpServers"])
            entry = parsed["mcpServers"]["matrix-swarm"]
            self.assertEqual(entry["command"], "/usr/local/bin/matrix-swarm")
            self.assertEqual(entry["args"][0], "mcp")
            self.assertEqual(entry["env"]["MATRIX_HUB_URL"], "http://127.0.0.1:18770")
            self.assertEqual(entry["env"]["MATRIX_NODE_TOKEN"], "mx_deadbeef00112233")

        codex_text = codex_cfg.read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.matrix_swarm]", codex_text)
        self.assertIn("[mcp_servers.matrix_swarm.env]", codex_text)
        self.assertIn('MATRIX_HUB_URL = "http://127.0.0.1:18770"', codex_text)
        self.assertIn('MATRIX_NODE_TOKEN = "mx_deadbeef00112233"', codex_text)
        self.assertIn("[mcp_servers.user_tool]", codex_text)

        # 验证 SKILL.md 写入双路径
        self.assertTrue((fake_home / ".agents" / "skills" / "matrix-swarm" / "SKILL.md").is_file())
        self.assertTrue((fake_home / ".gemini" / "config" / "skills" / "matrix-swarm" / "SKILL.md").is_file())

        # 第二次幂等运行：不覆盖原始 .bak 备份且内容保持一致
        self.assertEqual((fake_home / ".claude.json.bak").read_text(encoding="utf-8"), claude_orig)
        rep2 = mcp_wire.configure_node_mcp(
            home_dir=fake_home,
            command="/usr/local/bin/matrix-swarm",
            hub_url="http://127.0.0.1:18770",
            node_token="mx_deadbeef00112233",
        )
        self.assertEqual(rep2["backups"], {})
        self.assertEqual((fake_home / ".claude.json.bak").read_text(encoding="utf-8"), claude_orig)

        # 卸载：干净回滚所有 5 客户端与 SKILL.md，且保留全部其他用户 MCP 配置
        un_rep = mcp_wire.uninstall_node_mcp(home_dir=fake_home)
        self.assertTrue(un_rep["ok"])
        self.assertEqual(set(un_rep["removed_clients"].keys()), {"claude", "codex", "antigravity", "cursor", "windsurf"})
        for jpath, kept_key in (
            (claude_cfg, "existing-fs"),
            (agy_cfg, "keep-me"),
            (cursor_cfg, "cursor-user"),
            (windsurf_cfg, "ws-user"),
        ):
            parsed = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertNotIn("matrix-swarm", parsed["mcpServers"])
            self.assertIn(kept_key, parsed["mcpServers"])

        codex_after = codex_cfg.read_text(encoding="utf-8")
        self.assertNotIn("matrix_swarm", codex_after)
        self.assertIn('model = "gpt-5.4"', codex_after)
        self.assertIn("[mcp_servers.user_tool]", codex_after)
        self.assertFalse((fake_home / ".agents" / "skills" / "matrix-swarm" / "SKILL.md").exists())
        self.assertFalse((fake_home / ".gemini" / "config" / "skills" / "matrix-swarm" / "SKILL.md").exists())

    def test_cli_up_security_redline_blocks_non_loopback_local_mode(self) -> None:
        self.assertTrue(cli.is_loopback_host("127.0.0.1"))
        self.assertTrue(cli.is_loopback_host("localhost"))
        self.assertTrue(cli.is_loopback_host("::1"))
        self.assertTrue(cli.is_loopback_host("[::1]"))
        self.assertFalse(cli.is_loopback_host("0.0.0.0"))
        self.assertFalse(cli.is_loopback_host("::"))
        self.assertFalse(cli.is_loopback_host("192.168.1.20"))
        self.assertFalse(cli.is_loopback_host("hub.example.org"))

        # 非回环地址 + auth-mode=local 必须拒绝启动并提示改用 --auth-mode token
        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            rc = cli.main(["up", "--host", "0.0.0.0", "--auth-mode", "local"])
        self.assertEqual(rc, 2)
        self.assertIn("--auth-mode token", err_buf.getvalue())

        # token/proxy 模式允许绑定 0.0.0.0
        self.assertIsNone(cli.validate_bind_security("0.0.0.0", "token"))
        self.assertIsNone(cli.validate_bind_security("0.0.0.0", "proxy"))

    def test_cli_node_join_dry_run_and_mcp_forwarding(self) -> None:
        dest, nid, port = cli.parse_ssh_target("ssh://dev@gpu-box.example.com:2222")
        self.assertEqual(dest, "dev@gpu-box.example.com")
        self.assertEqual(nid, "gpu-box")
        self.assertEqual(port, 2222)

        out_buf = io.StringIO()
        with mock.patch("sys.stdout", out_buf):
            rc = cli.main(
                [
                    "node",
                    "join",
                    "ssh://dev@gpu-box.example.com:2222",
                    "--hub",
                    "http://10.0.0.2:18770",
                    "--dry-run",
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(out_buf.getvalue())
        self.assertEqual(payload["node_id"], "gpu-box")
        self.assertIn("-p", payload["ssh_cmd"])
        self.assertIn("2222", payload["ssh_cmd"])
        self.assertIn("MATRIX_NODE_TOKEN_IN", payload["remote_script"])

        forwarded = cli._forward_mcp_argv(
            ["--agent-kind", "claude", "--hub-url", "http://127.0.0.1:18770", "--token=mx_abc"]
        )
        self.assertEqual(
            forwarded,
            ["--hub-url", "http://127.0.0.1:18770", "--token=mx_abc", "mcp", "--agent-kind", "claude"],
        )

    def test_demo_fixture_integrity_and_30_post_replay_both_ingest_and_csrf_modes(self) -> None:
        # 静态完整性校验：30 楼、4 异构成员、全 attach 零 Token、末帖保持 active checkpoint、Inline Diff 与越界拦截齐备
        self.assertEqual(len(demo_fixture.DEMO_POSTS), 30)
        self.assertEqual(len(demo_fixture.DEMO_ROSTER), 4)
        self.assertTrue(all(m["driver"] == "attach" for m in demo_fixture.DEMO_ROSTER))
        self.assertEqual(demo_fixture.DEMO_POSTS[-1]["author"], "coordinator")
        self.assertEqual(demo_fixture.DEMO_POSTS[-1]["kind"], "checkpoint")
        self.assertIn("quote_remote_arg", demo_fixture.DEMO_TRANSPORT_DIFF)
        self.assertIn("createPortal", demo_fixture.DEMO_UI_DIFF_OUT_OF_SCOPE)
        self.assertIn("src/transport/constants.py", demo_fixture.DEMO_UI_DIFF_OUT_OF_SCOPE)

        # 1) 模拟真实 Hub 在 3 个 Hook 插入系统帖（共 33 楼 HEAD #33），验证动态 #seq 精准映射与 diff_stat.files_count
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DemoMockHubHandler)
        srv.seq = 0  # type: ignore[attr-defined]
        srv.simulate_system_posts = True  # type: ignore[attr-defined]
        srv.channels = []  # type: ignore[attr-defined]
        srv.members = []  # type: ignore[attr-defined]
        srv.messages = []  # type: ignore[attr-defined]
        srv.artifacts = []  # type: ignore[attr-defined]
        srv.patches = []  # type: ignore[attr-defined]
        srv.quotas_synced = []  # type: ignore[attr-defined]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            hub_url = f"http://127.0.0.1:{srv.server_port}"
            data_dir = self.base / "demo_data"
            data_dir.mkdir()
            (data_dir / "local-node-token").write_text("mx_localdemo001\n", encoding="utf-8")

            res = demo_fixture.run_demo_replay(hub_url=hub_url, data_dir=data_dir, instant=True)
            self.assertTrue(res["ok"])
            self.assertEqual(res["posts_count"], 30)
            self.assertEqual(res["head_seq"], 33)
            self.assertEqual(res["artifacts_pushed"], 2)
            self.assertTrue(res["csrf_verified"])
            self.assertTrue(res["used_ingest_api"])
            self.assertEqual(len(srv.messages), 33)  # type: ignore[attr-defined]
            self.assertEqual(len(srv.members), 4)  # type: ignore[attr-defined]
            self.assertEqual(len(srv.artifacts), 2)  # type: ignore[attr-defined]

            # 验证动态 #seq 重写：Step 15 -> #16, Step 17 -> #19, Step 22 -> #24, Step 25 -> #27, Step 26 -> #28
            step_map = res["step_to_seq"]
            self.assertEqual(step_map[15], 16)
            self.assertEqual(step_map[17], 19)
            self.assertEqual(step_map[26], 28)
            msg_by_seq = {m["seq"]: m for m in srv.messages}  # type: ignore[attr-defined]
            self.assertIn("#16", msg_by_seq[step_map[16]]["text"])
            self.assertIn("#19", msg_by_seq[step_map[18]]["text"])
            self.assertIn("#28", msg_by_seq[step_map[27]]["text"])
            self.assertIn("#24", msg_by_seq[step_map[27]]["text"])
            self.assertIn("#475569", msg_by_seq[step_map[20]]["text"])  # 十六进制色值绝不被误改写
            self.assertIn("#28", msg_by_seq[step_map[30]]["text"])
            self.assertEqual(msg_by_seq[step_map[30]]["kind"], "checkpoint")

            # 确认触发了额度阻塞与热切模型
            patch_actions = [(m, p.get("action"), p.get("block_reason"), p.get("provider_model")) for m, p in srv.patches]  # type: ignore[attr-defined]
            self.assertTrue(any(m == "ui-author" and br == "quota" for m, _, br, _ in patch_actions))
            self.assertTrue(any(m == "ui-author" and act == "model" and "carbon" in str(pm) for m, act, _, pm in patch_actions))
            # 确认推送了越界文件 Diff 且同时携带 files_count 与 files_changed
            for _m, art_body in srv.artifacts:  # type: ignore[attr-defined]
                self.assertEqual(art_body["diff_stat"]["files_count"], 3)
                self.assertEqual(art_body["diff_stat"]["files_changed"], 3)
            ui_art = next(b for m, b in srv.artifacts if m == "ui-author")  # type: ignore[attr-defined]
            self.assertIn("src/transport/constants.py", ui_art["changed_files"])
            self.assertEqual(ui_art["block_reason"], "out_of_scope")

            # 2) 无节点令牌仅靠 /api/v1/auth/session CSRF Token 也可完整回放 30 楼
            srv.seq = 0  # type: ignore[attr-defined]
            srv.simulate_system_posts = False  # type: ignore[attr-defined]
            srv.messages = []  # type: ignore[attr-defined]
            empty_dir = self.base / "empty_data"
            empty_dir.mkdir()
            with mock.patch("matrix_swarm.demo_fixture.discover_config", return_value=(None, None, "local")):
                res_csrf = demo_fixture.run_demo_replay(hub_url=hub_url, data_dir=empty_dir, instant=True)
            self.assertTrue(res_csrf["ok"])
            self.assertEqual(res_csrf["posts_count"], 30)
            self.assertTrue(res_csrf["csrf_verified"])
            self.assertFalse(res_csrf["used_ingest_api"])
            self.assertEqual(len(srv.messages), 30)  # type: ignore[attr-defined]
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)

    def test_cli_up_headless_check_handshake_and_clean_exit(self) -> None:
        class _HealthModelsHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/healthz":
                    body = b'{"ok":true}'
                    code = 200
                elif self.path == "/ingest/v1/swarm/models" and self.headers.get("Authorization") == "Bearer mx_ci_tok_01":
                    body = b'{"models":[{"provider":"claude","driver":"cli"}]}'
                    code = 200
                else:
                    body = b'{"detail":"forbidden"}'
                    code = 403
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HealthModelsHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            data_dir = self.base / "ci_data"
            data_dir.mkdir()
            (data_dir / "local-node-token").write_text("mx_ci_tok_01\n", encoding="utf-8")

            fake_hub_proc = mock.MagicMock()
            fake_hub_proc.poll.return_value = None
            out_buf = io.StringIO()
            with mock.patch("matrix_swarm.cli.subprocess.Popen", return_value=fake_hub_proc) as popen_mock, \
                 mock.patch("matrix_swarm.cli.subprocess.run", return_value=mock.Mock(returncode=0, stderr="")) as run_mock, \
                 mock.patch("matrix_swarm.cli._probe_environment_summary", return_value={"clis": {"claude": "/bin/claude"}, "paseo_bin": None, "paseo_ready": False, "models": [], "gpus": []}), \
                 mock.patch("sys.stdout", out_buf):
                rc = cli.main(
                    [
                        "up",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(srv.server_port),
                        "--data-dir",
                        str(data_dir),
                        "--headless-check",
                    ]
                )
            self.assertEqual(rc, 0)
            # 验证 MATRIX_AUTO_BOOTSTRAP_LOCAL_NODE=1 透传给 Hub 子进程
            hub_env_passed = popen_mock.call_args.kwargs["env"]
            self.assertEqual(hub_env_passed["MATRIX_AUTO_BOOTSTRAP_LOCAL_NODE"], "1")
            self.assertEqual(hub_env_passed["MATRIX_AUTH_MODE"], "local")
            # 验证内嵌 daemon 以 --once 握手，且严格通过子进程 env MATRIX_NODE_TOKEN 传参（argv 绝不含明文 token！）
            daemon_cmd = run_mock.call_args.args[0]
            daemon_env = run_mock.call_args.kwargs["env"]
            self.assertIn("--once", daemon_cmd)
            self.assertNotIn("--token", daemon_cmd)
            self.assertNotIn("mx_ci_tok_01", " ".join(daemon_cmd))
            self.assertEqual(daemon_env["MATRIX_NODE_TOKEN"], "mx_ci_tok_01")
            self.assertNotIn("MATRIX_TOKEN", daemon_env)
            fake_hub_proc.terminate.assert_called_once()
            self.assertIn('"headless_check": true', out_buf.getvalue())
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)

    def test_mcp_wire_permissions_toml_boundaries_parse_errors_and_skill_guard(self) -> None:
        """Regression tests (#18 P1): preserve 0600 permissions under umask 022, fix legacy TOML
        section boundaries, fail-closed on corrupt JSON/TOML, create .bak on standalone uninstall,
        and never delete custom non-matrix-swarm SKILL.md."""
        fake_home = self.base / "sec_home"
        fake_home.mkdir()

        # 1. 新建 .claude.json 与 config.toml 在 POSIX 下默认 0600
        old_umask = os.umask(0o022) if not sys.platform.startswith("win") else 0
        try:
            mcp_wire.configure_node_mcp(
                home_dir=fake_home,
                command="/usr/local/bin/matrix-swarm",
                clients=("claude", "codex"),
            )
            if not sys.platform.startswith("win"):
                self.assertEqual(stat.S_IMODE((fake_home / ".claude.json").stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE((fake_home / ".codex" / "config.toml").stat().st_mode), 0o600)

            # 2. 单独卸载前先建 .bak、保留全部五端 0600 权限位、且旧无标记 Codex 段后的其他 MCP & profile 绝不丢失！
            iso_home = self.base / "unmarked_home"
            iso_home.mkdir()
            json_files = [
                iso_home / ".claude.json",
                iso_home / ".gemini" / "config" / "mcp_config.json",
                iso_home / ".cursor" / "mcp.json",
                iso_home / ".codeium" / "windsurf" / "mcp_config.json",
            ]
            for jf in json_files:
                jf.parent.mkdir(parents=True, exist_ok=True)
                jf.write_text(
                    json.dumps(
                        {
                            "mcpServers": {
                                "matrix-swarm": {"command": "matrix-swarm", "args": ["mcp"]},
                                "keep-other": {"command": "npx", "args": ["other"]},
                            }
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                if not sys.platform.startswith("win"):
                    os.chmod(jf, 0o600)

            codex_cfg = iso_home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True, exist_ok=True)
            legacy_codex = (
                'model = "gpt-5.4"\n\n'
                '[mcp_servers.matrix_swarm]\n'
                'command = "matrix-swarm"\n'
                'args = ["mcp", "--agent-kind", "codex"]\n\n'
                '[mcp_servers.matrix_swarm.env]\n'
                'MATRIX_HUB_URL = "http://127.0.0.1:18770"\n\n'
                '[mcp_servers.other_mcp]\n'
                'command = "uvx"\n'
                'args = ["other-mcp"]\n\n'
                '[profiles.fast]\n'
                'model = "o4-mini"\n'
            )
            codex_cfg.write_text(legacy_codex, encoding="utf-8")
            if not sys.platform.startswith("win"):
                os.chmod(codex_cfg, 0o600)

            # 放置一个用户自定义无关同名 Skill（不含 matrix-swarm 标识）
            custom_skill = iso_home / ".agents" / "skills" / "matrix-swarm" / "SKILL.md"
            custom_skill.parent.mkdir(parents=True, exist_ok=True)
            custom_skill.write_text("---\nname: my-custom-tool\n---\n# Custom User Notes\n", encoding="utf-8")

            un_rep = mcp_wire.uninstall_node_mcp(home_dir=iso_home)
            self.assertTrue(un_rep["ok"])
            self.assertEqual(set(un_rep["backups"].keys()), {"claude", "codex", "antigravity", "cursor", "windsurf"})
            for jf in json_files:
                self.assertTrue(jf.with_name(f"{jf.name}.bak").is_file())
                if not sys.platform.startswith("win"):
                    self.assertEqual(stat.S_IMODE(jf.stat().st_mode), 0o600)
                parsed = json.loads(jf.read_text(encoding="utf-8"))
                self.assertNotIn("matrix-swarm", parsed["mcpServers"])
                self.assertIn("keep-other", parsed["mcpServers"])

            # Codex 卸载后保留 [mcp_servers.other_mcp] 与 [profiles.fast] 以及 0600 权限和 .bak
            self.assertTrue(codex_cfg.with_name("config.toml.bak").is_file())
            if not sys.platform.startswith("win"):
                self.assertEqual(stat.S_IMODE(codex_cfg.stat().st_mode), 0o600)
            after_toml = codex_cfg.read_text(encoding="utf-8")
            self.assertNotIn("matrix_swarm", after_toml)
            self.assertIn("[mcp_servers.other_mcp]", after_toml)
            self.assertIn("[profiles.fast]", after_toml)
            self.assertIn('model = "o4-mini"', after_toml)

            # 用户自定义非 matrix-swarm SKILL.md 绝不被误删！
            self.assertTrue(custom_skill.is_file())
            self.assertIn(str(custom_skill), un_rep["skipped_skills"])

            # 3. 损坏 JSON / TOML 必须报错停止，绝不覆盖原文件！
            bad_home = self.base / "corrupt_home"
            bad_home.mkdir()
            bad_json = bad_home / ".claude.json"
            bad_json_raw = "{broken json!!!"
            bad_json.write_text(bad_json_raw, encoding="utf-8")
            with self.assertRaises(ValueError):
                mcp_wire.configure_node_mcp(home_dir=bad_home, clients=("claude",))
            self.assertEqual(bad_json.read_text(encoding="utf-8"), bad_json_raw)
            with self.assertRaises(ValueError):
                mcp_wire.uninstall_node_mcp(home_dir=bad_home, clients=("claude",))
            self.assertEqual(bad_json.read_text(encoding="utf-8"), bad_json_raw)

            bad_toml = bad_home / ".codex" / "config.toml"
            bad_toml.parent.mkdir(parents=True, exist_ok=True)
            bad_toml_raw = "[unclosed_header\nkey = 123\n"
            bad_toml.write_text(bad_toml_raw, encoding="utf-8")
            with self.assertRaises(ValueError):
                mcp_wire.configure_node_mcp(home_dir=bad_home, clients=("codex",))
            self.assertEqual(bad_toml.read_text(encoding="utf-8"), bad_toml_raw)
            with self.assertRaises(ValueError):
                mcp_wire.uninstall_node_mcp(home_dir=bad_home, clients=("codex",))
            self.assertEqual(bad_toml.read_text(encoding="utf-8"), bad_toml_raw)
        finally:
            if not sys.platform.startswith("win"):
                os.umask(old_umask)

    def test_cli_up_env_precedence_tty_wire_and_safe_shell_quoting(self) -> None:
        """Verify CLI > env (MATRIX_AUTH_MODE / MATRIX_PROXY_SECRET / MATRIX_DATA_DIR) > defaults,
        interactive TTY wire prompting, safe shlex.quote in remote script, and env credential helpers."""
        parser = cli.build_parser()

        # 1. Env vars respected when CLI args omitted
        args_default = parser.parse_args(["up", "--host", "0.0.0.0"])
        mode1, dir1, nid1, err1 = cli.resolve_up_options(
            args_default,
            environ={"MATRIX_AUTH_MODE": "token", "MATRIX_DATA_DIR": str(self.base / "env_data"), "MATRIX_LOCAL_NODE_ID": "env-box"},
        )
        self.assertIsNone(err1)
        self.assertEqual(mode1, "token")
        self.assertEqual(dir1, (self.base / "env_data").resolve())
        self.assertEqual(nid1, "env-box")
        self.assertIsNone(cli.validate_bind_security("0.0.0.0", mode1))

        # Legacy MATRIX_PROXY_SECRET automatically resolves auth_mode='proxy'
        mode_proxy, _, _, err_p = cli.resolve_up_options(
            args_default,
            environ={"MATRIX_PROXY_SECRET": "legacy-secret-123"},
        )
        self.assertIsNone(err_p)
        self.assertEqual(mode_proxy, "proxy")
        self.assertIsNone(cli.validate_bind_security("0.0.0.0", mode_proxy))

        # Explicit CLI --auth-mode local overrides MATRIX_AUTH_MODE=token and triggers bind security error
        args_explicit = parser.parse_args(["up", "--host", "0.0.0.0", "--auth-mode", "local", "--data-dir", str(self.base / "cli_data")])
        mode_exp, dir_exp, _, _ = cli.resolve_up_options(
            args_explicit,
            environ={"MATRIX_AUTH_MODE": "token", "MATRIX_DATA_DIR": str(self.base / "env_data")},
        )
        self.assertEqual(mode_exp, "local")
        self.assertEqual(dir_exp, (self.base / "cli_data").resolve())
        self.assertIsNotNone(cli.validate_bind_security("0.0.0.0", mode_exp))

        # 2. Interactive TTY wire default vs CI/non-TTY vs explicit --wire/--no-wire
        self.assertFalse(cli._should_wire_on_up(parser.parse_args(["up", "--headless-check", "--wire"])))
        self.assertTrue(cli._should_wire_on_up(parser.parse_args(["up", "--wire"])))
        self.assertFalse(cli._should_wire_on_up(parser.parse_args(["up", "--no-wire"])))
        with mock.patch("matrix_swarm.cli._is_interactive_tty", return_value=False):
            self.assertFalse(cli._should_wire_on_up(parser.parse_args(["up"])))
        with mock.patch("matrix_swarm.cli._is_interactive_tty", return_value=True), \
             mock.patch("builtins.input", return_value=""):
            self.assertTrue(cli._should_wire_on_up(parser.parse_args(["up"])))
        with mock.patch("matrix_swarm.cli._is_interactive_tty", return_value=True), \
             mock.patch("builtins.input", return_value="n"):
            self.assertFalse(cli._should_wire_on_up(parser.parse_args(["up"])))

        # 3. Remote join script safely quotes node_id & hub_url everywhere (including final echo/printf!)
        script = cli.build_remote_join_script("http://10.0.0.2:18770/$(id)", "gpu$(whoami)")
        self.assertIn("'gpu$(whoami)'", script)
        self.assertIn("'http://10.0.0.2:18770/$(id)'", script)
        self.assertNotIn('echo "Joined node gpu$(whoami)', script)

        # 4. _resolve_hub_admin_headers supports MATRIX_ADMIN_TOKEN & MATRIX_PROXY_SECRET
        h_admin = cli._resolve_hub_admin_headers(environ={"MATRIX_ADMIN_TOKEN": "mxa_env_secret"})
        self.assertEqual(h_admin, {"Authorization": "Bearer mxa_env_secret"})
        h_proxy = cli._resolve_hub_admin_headers(
            environ={"MATRIX_PROXY_SECRET": "px_secret", "MATRIX_ALLOWED_EMAILS": "ops@example.com,dev@example.com"}
        )
        self.assertEqual(
            h_proxy,
            {"X-Matrix-Proxy-Secret": "px_secret", "X-Forwarded-Email": "ops@example.com"},
        )

    def test_codex_toml_missing_parser_fails_closed_and_multiline_strings_preserve_exact_bytes(self) -> None:
        # 1. Missing tomllib/tomli parser must fail closed instead of overwriting corrupt TOML
        codex_cfg = self.base / "no_parser_home" / ".codex" / "config.toml"
        codex_cfg.parent.mkdir(parents=True)
        corrupt_raw = 'model = "unterminated\n[broken\n'
        codex_cfg.write_text(corrupt_raw, encoding="utf-8")
        with mock.patch.object(mcp_wire, "tomllib", None):
            with self.assertRaises(ValueError):
                mcp_wire.configure_node_mcp(home_dir=codex_cfg.parent.parent, clients=["codex"], command="matrix-swarm")
            with self.assertRaises(ValueError):
                mcp_wire.uninstall_node_mcp(home_dir=codex_cfg.parent.parent, clients=["codex"])
        self.assertEqual(codex_cfg.read_text(encoding="utf-8"), corrupt_raw)

        # 2. Valid TOML containing multiline developer_instructions with fake [mcp_servers.matrix_swarm] & triple newlines
        tricky_home = self.base / "tricky_toml_home"
        tricky_codex = tricky_home / ".codex" / "config.toml"
        tricky_codex.parent.mkdir(parents=True)
        tricky_content = (
            'model = "gpt-5.4"\n\n\n'
            'developer_instructions = """\n'
            'Example config snippet:\n'
            '# BEGIN MATRIX_SWARM_MCP\n'
            '[mcp_servers.matrix_swarm]\n'
            'command = "do-not-delete-me"\n'
            '# END MATRIX_SWARM_MCP\n'
            'Keep all lines intact.\n'
            '"""\n\n\n'
            '[profiles.fast]\n'
            'approval_policy = "never"\n'
        )
        tricky_codex.write_text(tricky_content, encoding="utf-8")

        # Standalone uninstall when no real top-level matrix_swarm table exists -> 100% byte-for-byte unchanged!
        un_noop = mcp_wire.uninstall_node_mcp(home_dir=tricky_home, clients=["codex"])
        self.assertIn("codex", un_noop["skipped_clients"])
        self.assertEqual(tricky_codex.read_text(encoding="utf-8"), tricky_content)

        # Wire + uninstall preserves developer_instructions verbatim
        mcp_wire.configure_node_mcp(home_dir=tricky_home, clients=["codex"], command="/usr/local/bin/matrix-swarm")
        wired_txt = tricky_codex.read_text(encoding="utf-8")
        self.assertIn('command = "do-not-delete-me"', wired_txt)
        self.assertIn('command = "/usr/local/bin/matrix-swarm"', wired_txt)

        mcp_wire.uninstall_node_mcp(home_dir=tricky_home, clients=["codex"])
        after_un_txt = tricky_codex.read_text(encoding="utf-8")
        self.assertEqual(after_un_txt, tricky_content)


if __name__ == "__main__":
    unittest.main()
