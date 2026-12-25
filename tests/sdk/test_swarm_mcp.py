"""matrix_swarm stdio MCP 协议、长轮询分片续连与配置生成器单元测试。"""

from __future__ import annotations

import http.server
import io
import json
import os
from pathlib import Path
import sys
import threading
import subprocess
import unittest
from unittest import mock
import urllib.parse

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SDK_DIR = REPO_ROOT / "matrix_swarm" / "sdk"
if str(SDK_DIR) not in sys.path:
    sys.path.insert(0, str(SDK_DIR))

from matrix_swarm.sdk import matrix_swarm  # noqa: E402


class _MockSwarmHubHandler(http.server.BaseHTTPRequestHandler):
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
        if parsed.path == "/ingest/v1/swarm/models":
            self._send_json(
                200,
                {
                    "server_time": 1796582400,
                    "models": [
                        {
                            "node_id": "dev-laptop",
                            "provider": "claude",
                            "family": "claude",
                            "driver": "paseo",
                            "default_model": "claude-sonnet-4-5",
                            "models": ["claude-sonnet-4-5"],
                            "status": "available",
                            "updated_at": 1796582400,
                        }
                    ],
                },
            )
            return
        if parsed.path == "/ingest/v1/swarm/swm_demo123/messages":
            self._send_json(
                200,
                {
                    "swarm_id": "swm_demo123",
                    "head": 2,
                    "messages": [
                        {
                            "swarm_id": "swm_demo123",
                            "seq": 2,
                            "channel": "main",
                            "author": "verifier",
                            "kind": "done",
                            "tag": "[done]",
                            "mentions": ["coordinator"],
                            "refs": [1],
                            "body": "@coordinator [done] All checks passed on #1",
                            "meta": {},
                            "created_at": 1796582405,
                        }
                    ],
                },
            )
            return
        if parsed.path == "/ingest/v1/swarm/swm_demo123":
            self._send_json(
                200,
                {
                    "swarm": {
                        "swarm_id": "swm_demo123",
                        "title": "Demo Swarm",
                        "project": "demo",
                        "home_node": "dev-laptop",
                        "head_seq": 2,
                        "status": "active",
                        "model_routing": "hetero-review",
                        "merge_policy": "coordinator",
                    },
                    "channels": [{"channel": "main", "topic": "", "archived": False}],
                    "members": [{"name": "coordinator", "state": "working"}],
                    "messages": [],
                },
            )
            return
        self._send_json(404, {"detail": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/ingest/v1/swarm":
            self._send_json(
                200,
                {
                    "swarm": {
                        "swarm_id": "swm_demo123",
                        "title": body.get("title", "Demo"),
                        "project": body.get("project", "demo"),
                        "home_node": "dev-laptop",
                        "head_seq": 0,
                        "status": "active",
                        "model_routing": "hetero-review",
                        "merge_policy": "coordinator",
                    },
                    "available_models": [],
                },
            )
            return

        if parsed.path == "/ingest/v1/swarm/models":
            self._send_json(200, {"ok": True, "models": body.get("items", [])})
            return

        if parsed.path == "/ingest/v1/swarm/swm_demo123/messages":
            self._send_json(
                200,
                {
                    "ok": True,
                    "message": {
                        "swarm_id": "swm_demo123",
                        "seq": 3,
                        "channel": body.get("channel", "main"),
                        "author": body.get("author", "coordinator"),
                        "body": body.get("text", ""),
                        "mentions": ["verifier"],
                        "refs": [],
                    },
                },
            )
            return

        if parsed.path == "/ingest/v1/swarm/swm_demo123/wait":
            self.server.wait_calls += 1  # type: ignore[attr-defined]
            if self.server.wait_calls < 2:  # type: ignore[attr-defined]
                self._send_json(
                    200,
                    {"woke": False, "swarm_id": "swm_demo123", "head": 2, "trigger_messages": [], "messages": []},
                )
            else:
                self._send_json(
                    200,
                    {
                        "woke": True,
                        "swarm_id": "swm_demo123",
                        "head": 4,
                        "trigger_messages": [{"seq": 4, "author": "api", "body": "@coordinator [done] ready"}],
                        "messages": [{"seq": 4, "author": "api", "body": "@coordinator [done] ready"}],
                    },
                )
            return

        self._send_json(404, {"detail": f"unhandled {parsed.path}"})


class TestMatrixSwarmMcp(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_swarm_env = {
            k: os.environ.pop(k)
            for k in (
                "MATRIX_SWARM_ID",
                "MATRIX_SWARM_MEMBER",
                "MATRIX_SWARM_ROLE",
                "MATRIX_SWARM_MANAGED_WORKER",
                "MATRIX_SWARM_AGENT_KIND",
                "MATRIX_SWARM_FULL_TOOLS",
            )
            if k in os.environ
        }
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockSwarmHubHandler)
        self.httpd.wait_calls = 0  # type: ignore[attr-defined]
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.client = matrix_swarm.MatrixSwarmClient(
            hub_url=f"http://127.0.0.1:{self.port}",
            token="mx_testtoken123456",
            node_id="dev-laptop",
        )

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        os.environ.update(self._saved_swarm_env)

    def test_mcp_jsonrpc_ndjson_and_lsp_framing(self) -> None:
        session = matrix_swarm.SwarmMcpSession(self.client, agent_kind="antigravity")

        # 1. NDJSON initialize + tools/list
        init_resp = matrix_swarm.handle_jsonrpc_request(
            session,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        )
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "matrix-swarm")

        tools_resp = matrix_swarm.handle_jsonrpc_request(
            session,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert tools_resp is not None
        tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
        self.assertEqual(tool_names, ["swarm", "post_message", "read_board", "swarm_wait"])

        # 2. LSP Content-Length framing round-trip
        buf = io.BytesIO()
        matrix_swarm.write_jsonrpc_message(
            buf,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "swarm", "arguments": {"action": "models"}},
            },
            framing="lsp",
        )
        buf.seek(0)
        decoded, detected_framing = matrix_swarm.read_jsonrpc_message(buf)
        self.assertEqual(detected_framing, "lsp")
        assert decoded is not None
        call_resp = matrix_swarm.handle_jsonrpc_request(session, decoded)
        assert call_resp is not None
        self.assertFalse(call_resp["result"]["isError"])
        models_payload = json.loads(call_resp["result"]["content"][0]["text"])
        self.assertEqual(models_payload["models"][0]["provider"], "claude")

    def test_mcp_session_init_post_read_and_chained_wait(self) -> None:
        session = matrix_swarm.SwarmMcpSession(
            self.client,
            default_swarm_id="swm_demo123",
            default_member="coordinator",
        )
        posted = session.dispatch_tool("post_message", {"text": "@verifier check #2"})
        self.assertEqual(posted["message"]["seq"], 3)

        board = session.dispatch_tool("read_board", {"since": 0})
        self.assertEqual(board["head"], 2)

        # 验证 wait_board 自动跨多段轮询续连直至 woke=True
        orig_slice = matrix_swarm.LONG_POLL_SLICE_SEC
        matrix_swarm.LONG_POLL_SLICE_SEC = 0.05
        try:
            waited = session.dispatch_tool("swarm_wait", {"since": 2, "wait_sec": 2.0})
            self.assertTrue(waited["woke"])
            self.assertGreaterEqual(self.httpd.wait_calls, 2)  # type: ignore[attr-defined]
        finally:
            matrix_swarm.LONG_POLL_SLICE_SEC = orig_slice

    def test_install_mcp_snippets(self) -> None:
        snippets = matrix_swarm.build_mcp_install_snippets("/opt/matrix/matrix_swarm.py")
        self.assertIn("matrix-swarm", snippets["antigravity_mcp_config_json"]["mcpServers"])
        self.assertIn("claude mcp add matrix-swarm", snippets["claude_code_command"])
        self.assertIn("[mcp_servers.matrix_swarm]", snippets["codex_config_toml"])

    def test_cross_os_path_helpers_and_detect_git_context(self) -> None:
        self.assertEqual(matrix_swarm.extract_path_basename("C:\\Users\\demo\\my-repo\\"), "my-repo")
        self.assertEqual(matrix_swarm.extract_path_basename("/home/dev/project/demo/"), "demo")
        self.assertEqual(matrix_swarm.extract_path_basename("\\\\server\\share\\proj\\"), "proj")
        self.assertEqual(matrix_swarm.extract_path_basename(r"\\server\share"), "")
        self.assertEqual(matrix_swarm.extract_path_basename("C:\\"), "")
        self.assertEqual(matrix_swarm.extract_path_basename("/"), "")

        with mock.patch("matrix_swarm.sdk.matrix_swarm.os.name", "nt"):
            self.assertTrue(matrix_swarm.is_foreign_os_path("/tmp"))
            self.assertTrue(matrix_swarm.is_foreign_os_path("/home/dev/repo"))
            self.assertFalse(matrix_swarm.is_foreign_os_path("//server/share/repo"))
            self.assertEqual(matrix_swarm.detect_git_context("/tmp"), ("", "", ""))

        with mock.patch("matrix_swarm.sdk.matrix_swarm.os.name", "posix"):
            self.assertTrue(matrix_swarm.is_foreign_os_path(r"C:\Users\a\repo"))
            self.assertTrue(matrix_swarm.is_foreign_os_path("D:/work/repo"))
            self.assertTrue(matrix_swarm.is_foreign_os_path(r"\\server\share\repo"))
            self.assertFalse(matrix_swarm.is_foreign_os_path("/tmp"))
            self.assertEqual(matrix_swarm.detect_git_context(r"C:\Users\a\repo"), ("", "", ""))

        self.assertEqual(matrix_swarm.detect_git_context(""), ("", "", ""))
        with mock.patch("matrix_swarm.sdk.matrix_swarm.os.path.isdir", return_value=True), mock.patch(
            "matrix_swarm.sdk.matrix_swarm.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["git"], timeout=5.0),
        ):
            self.assertEqual(matrix_swarm.detect_git_context("/tmp"), ("", "", ""))
        with mock.patch("matrix_swarm.sdk.matrix_swarm.os.path.isdir", return_value=True), mock.patch(
            "matrix_swarm.sdk.matrix_swarm.subprocess.run",
            side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
        ):
            self.assertEqual(matrix_swarm.detect_git_context("/tmp"), ("", "", ""))

    def test_mcp_init_join_quotas_never_fallback_to_non_git_cwd(self) -> None:
        mock_client = mock.MagicMock()
        mock_client.node_id = "win"
        mock_client.hub_url = "http://127.0.0.1:18770"
        mock_client.get_quotas.return_value = {"accounts": [{"id": "a1"}]}
        mock_client.create_swarm.return_value = {
            "swarm": {"swarm_id": "swm_new1", "head_seq": 0},
            "assignment_summary": {},
            "quota_recommendations": [],
            "available_models": [],
        }
        mock_client.join_workgroup.return_value = {"swarm_id": "swm_new1", "joined_as": "win-peer", "head_seq": 1}
        session = matrix_swarm.SwarmMcpSession(mock_client)

        with mock.patch("matrix_swarm.sdk.matrix_swarm.probe_local_models", return_value=[]), mock.patch(
            "matrix_swarm.sdk.matrix_swarm.detect_git_context", return_value=("", "", "")
        ):
            session.dispatch_tool("swarm", {"action": "init", "title": "讨论群"})
            self.assertEqual(mock_client.create_swarm.call_args.kwargs["repo_root"], "")
            self.assertEqual(mock_client.create_swarm.call_args.kwargs["project"], "default")

            session.dispatch_tool("swarm", {"action": "init", "title": "空根", "repo_root": ""})
            self.assertEqual(mock_client.create_swarm.call_args.kwargs["repo_root"], "")

            session.dispatch_tool("swarm", {"action": "init", "title": "远端", "repo_root": "/home/dev/proj-x"})
            self.assertEqual(mock_client.create_swarm.call_args.kwargs["repo_root"], "/home/dev/proj-x")
            self.assertEqual(mock_client.create_swarm.call_args.kwargs["project"], "proj-x")

            session.dispatch_tool("swarm", {"action": "join", "swarm_id": "swm_new1", "repo_root": "C:\\work\\alpha\\"})
            self.assertEqual(mock_client.join_workgroup.call_args.kwargs["repo_root"], "C:\\work\\alpha\\")
            self.assertEqual(mock_client.join_workgroup.call_args.kwargs["project"], "alpha")

            session.dispatch_tool("swarm", {"action": "quotas", "repo_root": "/tmp"})
            self.assertEqual(mock_client.get_quotas.call_args.kwargs["repo_root"], "/tmp")

            # 相对路径在 init/join/quotas 三处统一规范为绝对路径（或探测到的 Git 根）
            rel_exp = os.path.abspath("sdk")
            session.dispatch_tool("swarm", {"action": "init", "title": "相对", "repo_root": "sdk"})
            self.assertEqual(mock_client.create_swarm.call_args.kwargs["repo_root"], rel_exp)
            session.dispatch_tool("swarm", {"action": "join", "swarm_id": "swm_new1", "repo_root": "sdk"})
            self.assertEqual(mock_client.join_workgroup.call_args.kwargs["repo_root"], rel_exp)
            session.dispatch_tool("swarm", {"action": "quotas", "repo_root": "sdk"})
            self.assertEqual(mock_client.get_quotas.call_args.kwargs["repo_root"], rel_exp)

    def test_worker_role_scoped_2tool_schema_and_compact_mcp_actions(self) -> None:
        mock_client = mock.MagicMock()
        mock_client.node_id = "dev-laptop"
        mock_client.hub_url = "http://127.0.0.1:18770"

        # 1. 受管后台 Worker 仅暴露 2 工具极简 Schema（体积缩减 >75%），而手动设环境变量的交互式 peer 仍保持 4 工具全集
        with mock.patch.dict(
            os.environ,
            {
                "MATRIX_SWARM_ID": "swm_tok1",
                "MATRIX_SWARM_MEMBER": "manual-peer",
                "MATRIX_SWARM_ROLE": "",
                "MATRIX_SWARM_MANAGED_WORKER": "",
            },
            clear=False,
        ):
            peer_sess = matrix_swarm.SwarmMcpSession(mock_client, agent_kind="codex")
            self.assertFalse(peer_sess.is_managed_worker_session())
            self.assertEqual(len(peer_sess.get_tools_schema()), 4)

        with mock.patch.dict(
            os.environ,
            {
                "MATRIX_SWARM_ID": "swm_tok1",
                "MATRIX_SWARM_MEMBER": "arch-astra",
                "MATRIX_SWARM_ROLE": "verifier",
                "MATRIX_SWARM_MANAGED_WORKER": "1",
            },
            clear=False,
        ):
            worker_sess = matrix_swarm.SwarmMcpSession(mock_client, agent_kind="codex")
            self.assertTrue(worker_sess.is_managed_worker_session())
            resp = matrix_swarm.handle_jsonrpc_request(worker_sess, {"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
            assert resp is not None
            w_tools = resp["result"]["tools"]
            self.assertEqual([t["name"] for t in w_tools], ["post_message", "read_board"])
            full_bytes = len(json.dumps(matrix_swarm.MCP_TOOLS_SCHEMA, ensure_ascii=False))
            worker_bytes = len(json.dumps(w_tools, ensure_ascii=False))
            self.assertLess(worker_bytes, full_bytes * 0.28)
            with self.assertRaises(PermissionError):
                worker_sess.dispatch_tool("swarm", {"action": "kill", "name": "api"})

        # 2. init 去重、status 默认 compact、batch add + wake + coordinator_epoch 透传
        mock_client.create_swarm.return_value = {
            "swarm": {"swarm_id": "swm_tok2", "head_seq": 1, "coordinator_epoch": 1},
            "assignment_summary": {
                "markdown_table": "| @coordinator |",
                "roster": [{"member": "@coordinator"}],
                "recommendations": [{"role": "author"}],
                "recommendations_markdown": "dup",
            },
            "quota_recommendations": [{"role": "author"}],
            "available_models": [{"provider": "codex"}],
        }
        mock_client.get_swarm.return_value = {
            "swarm": {"swarm_id": "swm_tok2", "head_seq": 2},
            "channels": [{"channel": "main"}],
            "members": [{"name": "coordinator", "state": "waiting"}],
            "retired_members_count": 2,
            "roster_markdown": "| @coordinator |",
            "compaction_recommended": True,
            "uncompacted_span": 40,
        }
        mock_client.add_member.return_value = {"ok": True, "posted_brief_receipts": [{"seq": 3}]}
        mock_client.member_action.return_value = {"ok": True}
        mock_client.takeover_swarm.return_value = {"ok": True, "coordinator_epoch": 2}
        mock_client.post_message.return_value = {"ok": True, "message": {"seq": 4}}

        coord_sess = matrix_swarm.SwarmMcpSession(mock_client, agent_kind="antigravity")
        with mock.patch("matrix_swarm.sdk.matrix_swarm.probe_local_models", return_value=[]), mock.patch(
            "matrix_swarm.sdk.matrix_swarm.detect_git_context", return_value=("", "", "")
        ):
            init_out = coord_sess.dispatch_tool("swarm", {"action": "init", "title": "Token Slim"})
            self.assertNotIn("available_models", init_out)
            self.assertNotIn("quota_recommendations", init_out)
            self.assertNotIn("recommendations", init_out["assignment_summary"])
            self.assertIn("markdown_table", init_out["assignment_summary"])

        st_out = coord_sess.dispatch_tool("swarm", {"action": "status"})
        self.assertTrue(mock_client.get_swarm.call_args.kwargs["compact"])
        self.assertFalse(mock_client.get_swarm.call_args.kwargs["include_retired"])
        self.assertTrue(st_out["compaction_recommended"])

        coord_sess.dispatch_tool(
            "swarm",
            {
                "action": "add",
                "members": [
                    {"name": "api", "role": "author", "owned_paths": ["hub/"], "brief": "Do hub"},
                    {"name": "verifier", "role": "verifier", "brief": "Check hub"},
                ],
            },
        )
        add_kw = mock_client.add_member.call_args.kwargs
        self.assertTrue(add_kw["compact_response"])
        self.assertEqual(len(add_kw["members"]), 2)
        self.assertEqual(add_kw["members"][0]["workspace_mode"], "worktree")
        self.assertEqual(add_kw["members"][1]["workspace_mode"], "inherit")

        coord_sess.dispatch_tool("swarm", {"action": "wake", "name": "verifier", "brief": "Recheck #3"})
        mock_client.member_action.assert_called_once_with(
            "swm_tok2",
            "verifier",
            action="wake",
            prompt="Recheck #3",
            force=False,
            reason="mcp_wake",
            coordinator_epoch=1,
        )

        # 3. 跨群接管同步更新 swarm_id 与 last_seq；替第三方 from_member 升格 pending_attach 时不篡改本会话身份；退位后所有派单携带旧代际触发拦截
        mock_client.takeover_swarm.return_value = {
            "ok": True,
            "coordinator_epoch": 2,
            "swarm": {"swarm_id": "swm_other", "head_seq": 19},
            "coordinator_presence": {"pending_attach": False},
        }
        coord_sess.dispatch_tool("swarm", {"action": "takeover", "swarm_id": "swm_other"})
        self.assertEqual(coord_sess.swarm_id, "swm_other")
        self.assertEqual(coord_sess.coordinator_epoch, 2)
        self.assertEqual(coord_sess.last_seq, 19)
        self.assertIsNone(mock_client.takeover_swarm.call_args.kwargs["from_member"])

        coord_sess.dispatch_tool("post_message", {"text": "[checkpoint] Epoch 2 verified"})
        self.assertEqual(mock_client.post_message.call_args.kwargs["coordinator_epoch"], 2)

        # join takeover_mode=never 透传
        mock_client.join_workgroup.return_value = {"swarm_id": "swm_other", "joined_as": "agy-dev-laptop", "head_seq": 20}
        coord_sess.dispatch_tool("swarm", {"action": "join", "swarm_id": "swm_other", "takeover_mode": "never"})
        self.assertEqual(mock_client.join_workgroup.call_args.kwargs["takeover_mode"], "never")
        self.assertEqual(coord_sess.member_name, "agy-dev-laptop")
        self.assertIsNone(coord_sess.coordinator_epoch)

        # 替他人 from_member="claude-mac" 发起 pending_attach 升格时不把本会话误改为 coordinator
        mock_client.takeover_swarm.return_value = {
            "ok": True,
            "coordinator_epoch": 3,
            "swarm": {"swarm_id": "swm_other", "head_seq": 21},
            "coordinator_presence": {"pending_attach": True, "pending_from": "claude-mac"},
        }
        coord_sess.dispatch_tool("swarm", {"action": "takeover", "swarm_id": "swm_other", "from_member": "claude-mac"})
        self.assertEqual(coord_sess.member_name, "agy-dev-laptop")

    def test_pooled_mcp_session_isolates_coordinator_epoch_per_swarm_id(self) -> None:
        """多子进程 MCP 池切换工作群时，旧 swarm_id 的 coordinator_epoch 绝不泄漏至新 swarm_id（防 409 COORDINATOR_EPOCH_STALE）。"""
        mock_client = mock.MagicMock()
        mock_client.node_id = "local"
        mock_client.hub_url = "http://127.0.0.1:18770"
        mock_client.get_quotas.return_value = {"accounts": [{"id": "a1"}]}
        mock_client.create_swarm.return_value = {
            "swarm": {"swarm_id": "swm_alpha", "head_seq": 0, "coordinator_epoch": 1},
            "assignment_summary": {},
        }
        mock_client.post_message.return_value = {"ok": True, "message": {"seq": 2}}
        mock_client.add_member.return_value = {"ok": True, "members": []}
        mock_client.update_swarm.return_value = {"ok": True}
        mock_client.read_board.return_value = {"head": 5, "messages": []}
        mock_client.takeover_swarm.return_value = {
            "ok": True,
            "coordinator_epoch": 3,
            "swarm": {"swarm_id": "swm_beta", "head_seq": 9},
            "coordinator_presence": {"pending_attach": False},
        }

        sess = matrix_swarm.SwarmMcpSession(mock_client, agent_kind="antigravity")
        with mock.patch("matrix_swarm.sdk.matrix_swarm.probe_local_models", return_value=[]), mock.patch(
            "matrix_swarm.sdk.matrix_swarm.detect_git_context", return_value=("", "", "")
        ):
            sess.dispatch_tool("swarm", {"action": "init", "title": "Alpha"})

        self.assertEqual(sess.swarm_id, "swm_alpha")
        self.assertEqual(sess.coordinator_epoch, 1)
        self.assertEqual(sess._epochs_by_swarm, {"swm_alpha": 1})

        # 跨群操作 swm_gamma（未缓存 epoch）：绝不携带 swm_alpha 的 epoch=1！
        sess.dispatch_tool("post_message", {"swarm_id": "swm_gamma", "text": "Hello gamma"})
        self.assertNotIn("coordinator_epoch", mock_client.post_message.call_args.kwargs)
        sess.dispatch_tool("swarm", {"action": "add", "swarm_id": "swm_gamma", "name": "api", "brief": "Work"})
        self.assertNotIn("coordinator_epoch", mock_client.add_member.call_args.kwargs)
        self.assertEqual(mock_client.add_member.call_args.kwargs["driver"], "auto")
        sess.dispatch_tool("swarm", {"action": "title", "swarm_id": "swm_gamma", "title": "New Gamma"})
        self.assertNotIn("coordinator_epoch", mock_client.update_swarm.call_args.kwargs)
        sess.dispatch_tool("read_board", {"swarm_id": "swm_gamma", "since": 0})
        self.assertNotIn("coordinator_epoch", mock_client.read_board.call_args.kwargs)

        # 接管 swm_beta -> epoch=3，同时保留 swm_alpha 的 epoch=1 互不干扰
        sess.dispatch_tool("swarm", {"action": "takeover", "swarm_id": "swm_beta"})
        self.assertEqual(sess.swarm_id, "swm_beta")
        self.assertEqual(sess.coordinator_epoch, 3)
        self.assertEqual(sess._epochs_by_swarm, {"swm_alpha": 1, "swm_beta": 3})

        # 回头向 swm_alpha 发帖时携带 swm_alpha 自己的 epoch=1；向 swm_beta 发帖携带 epoch=3
        sess.dispatch_tool("post_message", {"swarm_id": "swm_alpha", "text": "Ping alpha"})
        self.assertEqual(mock_client.post_message.call_args.kwargs["coordinator_epoch"], 1)
        sess.dispatch_tool("post_message", {"swarm_id": "swm_beta", "text": "Ping beta"})
        self.assertEqual(mock_client.post_message.call_args.kwargs["coordinator_epoch"], 3)

        # 验证 MCP swarm 工具 schema 中 driver 支持 auto/cli/paseo/attach/agy_ls 且默认 auto
        swarm_tool = next(t for t in matrix_swarm.MCP_TOOLS_SCHEMA if t["name"] == "swarm")
        drv_schema = swarm_tool["inputSchema"]["properties"]["driver"]
        self.assertEqual(drv_schema["enum"], ["auto", "cli", "paseo", "attach", "agy_ls"])
        self.assertEqual(drv_schema["default"], "auto")


if __name__ == "__main__":
    unittest.main()
