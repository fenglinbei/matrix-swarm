"""matrix_lease CLI 完整单元测试（基于标准库 http.server，兼容 Python 3.8+）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import http.server
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SDK_DIR = REPO_ROOT / "matrix_swarm" / "sdk"

from matrix_swarm.sdk import matrix_lease  # noqa: E402


class _MockLeaseHubHandler(http.server.BaseHTTPRequestHandler):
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
        auth = self.headers.get("Authorization", "")
        with self.server.lock:  # type: ignore[attr-defined]
            self.server.requests.append(("GET", parsed.path, parsed.query, auth, {}))  # type: ignore[attr-defined]
            leases = list(self.server.leases.values())  # type: ignore[attr-defined]

        if parsed.path == "/ingest/v1/leases/overview":
            self._send_json(
                200,
                {
                    "server_time": int(time.time()),
                    "active_leases": [l for l in leases if l["status"] == "active"],
                    "nodes": [
                        {
                            "id": "dev-laptop",
                            "slot_code": "N03",
                            "display_name": "Workstation GPU",
                            "role": "workstation",
                            "status": "online",
                            "cpu_pct": 12.5,
                            "mem_used_gb": 16.0,
                            "mem_total_gb": 64.0,
                            "gpus": [
                                {
                                    "index": 0,
                                    "resource_key": "gpu:dev-laptop:0",
                                    "name": "RTX 5070 Ti",
                                    "mem_used_mb": 120.0,
                                    "mem_total_mb": 16303.0,
                                    "availability": "FREE",
                                    "lease": None,
                                    "gpubook_reservation": None,
                                }
                            ],
                            "node_leases": [l for l in leases if l["status"] == "active" and l["target_node"] == "dev-laptop"],
                            "active_runs": [],
                        }
                    ],
                    "colab_summary": {"available": True, "ccu": {"balance": 120.5, "burn_rate_per_hour": 3.0}, "active_sessions": []},
                    "external_reservations": {"available": True, "items": []},
                },
            )
            return

        if parsed.path == "/ingest/v1/leases":
            self._send_json(200, {"server_time": int(time.time()), "leases": leases})
            return

        self._send_json(404, {"detail": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        parsed = urllib.parse.urlparse(self.path)
        auth = self.headers.get("Authorization", "")

        with self.server.lock:  # type: ignore[attr-defined]
            self.server.requests.append(("POST", parsed.path, "", auth, payload))  # type: ignore[attr-defined]

            if parsed.path == "/ingest/v1/leases/acquire":
                rkey = payload["resource_key"]
                holder = payload["holder"]
                ttl = int(payload.get("ttl_sec", 1800))
                now = int(time.time())
                for lse in self.server.leases.values():  # type: ignore[attr-defined]
                    if lse["status"] == "active" and lse["resource_key"] == rkey:
                        if lse["holder"] != holder:
                            self._send_json(
                                409,
                                {
                                    "detail": {
                                        "code": "LEASE_CONFLICT",
                                        "message": f"{rkey} 已被 {lse['holder']} 占用",
                                        "current_lease": lse,
                                    }
                                },
                            )
                            return
                        lse["ttl_sec"] = ttl
                        lse["expires_at"] = now + ttl
                        lse["remaining_sec"] = ttl
                        self._send_json(200, {"ok": True, "reused": True, "lease": lse})
                        return

                self.server.seq += 1  # type: ignore[attr-defined]
                lid = f"lse_test_{self.server.seq}"  # type: ignore[attr-defined]
                tnode = payload.get("target_node") or (rkey.split(":")[1] if ":" in rkey else "unknown")
                rec = {
                    "lease_id": lid,
                    "resource_key": rkey,
                    "target_node": tnode,
                    "caller_node": "win",
                    "holder": holder,
                    "agent_kind": payload.get("agent_kind", "cli"),
                    "project": payload.get("project", ""),
                    "task": payload.get("task", ""),
                    "pid": payload.get("pid"),
                    "status": "active",
                    "ttl_sec": ttl,
                    "acquired_at": now,
                    "heartbeat_at": now,
                    "expires_at": now + ttl,
                    "released_at": None,
                    "remaining_sec": ttl,
                    "meta": payload.get("meta") or {},
                }
                self.server.leases[lid] = rec  # type: ignore[attr-defined]
                self._send_json(200, {"ok": True, "reused": False, "lease": rec})
                return

            if parsed.path.startswith("/ingest/v1/leases/") and parsed.path.endswith("/renew"):
                lid = parsed.path.split("/")[4]
                lse = self.server.leases.get(lid)  # type: ignore[attr-defined]
                if not lse:
                    self._send_json(404, {"detail": "Lease not found"})
                    return
                now = int(time.time())
                ttl = int(payload.get("ttl_sec") or lse["ttl_sec"])
                lse["heartbeat_at"] = now
                lse["ttl_sec"] = ttl
                lse["expires_at"] = now + ttl
                lse["remaining_sec"] = ttl
                self._send_json(200, {"ok": True, "lease": lse})
                return

            if parsed.path.startswith("/ingest/v1/leases/") and parsed.path.endswith("/release"):
                lid = parsed.path.split("/")[4]
                lse = self.server.leases.get(lid)  # type: ignore[attr-defined]
                if not lse:
                    self._send_json(404, {"detail": "Lease not found"})
                    return
                now = int(time.time())
                lse["status"] = "released"
                lse["released_at"] = now
                lse["remaining_sec"] = 0
                self._send_json(200, {"ok": True, "lease": lse})
                return

        self._send_json(404, {"detail": "not found"})


class _MockLeaseHubServer(http.server.ThreadingHTTPServer):
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list = []
        self.leases: dict = {}
        self.seq = 0
        super().__init__(("127.0.0.1", 0), _MockLeaseHubHandler)


class TestMatrixLeaseCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.server = _MockLeaseHubServer()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.hub_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)

    def test_discover_config_toml_with_hostname_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.toml"
            cfg.write_text(
                '# comment\nhub_url = "http://127.0.0.1:18770/"\n'
                'token = "mx_abc_123"\n'
                'hostname_override = "Win" # inline\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                hub, tok, node = matrix_lease.discover_config(config_paths=[cfg])
                self.assertEqual(hub, "http://127.0.0.1:18770")
                self.assertEqual(tok, "mx_abc_123")
                self.assertEqual(node, "win")

    def test_default_config_paths_on_darwin(self) -> None:
        with mock.patch("matrix_lease.sys.platform", "darwin"):
            paths = matrix_lease.default_config_paths()
            self.assertEqual(
                paths,
                [
                    Path.home() / ".config" / "matrix-agent" / "config.toml",
                    Path.home() / "Library" / "Application Support" / "matrix-agent" / "config.toml",
                    Path("/etc/matrix-agent/config.toml"),
                ],
            )

    def test_detect_agent_identity(self) -> None:
        h, k = matrix_lease.detect_agent_identity(
            local_node="dev-laptop",
            environ={"ANTIGRAVITY_CONVERSATION_ID": "6c4f401d-d8a9-470c"},
        )
        self.assertEqual(k, "antigravity")
        self.assertEqual(h, "antigravity:dev-laptop:6c4f401d")

        h2, k2 = matrix_lease.detect_agent_identity(
            local_node="gpu-cluster",
            environ={"CLAUDE_SESSION_ID": "abcdef123456"},
        )
        self.assertEqual(k2, "claude")
        self.assertEqual(h2, "claude:gpu-cluster:abcdef12")

        h3, k3 = matrix_lease.detect_agent_identity(
            local_node="win",
            environ={"CODEX_THREAD_ID": "9988776655"},
        )
        self.assertEqual(k3, "codex")
        self.assertEqual(h3, "codex:win:99887766")

    def test_direct_bypasses_broken_proxy(self) -> None:
        # 即使环境设置了一个无效代理，直连优先级应保证请求直接成功命中 127.0.0.1
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1"}):
            client = matrix_lease.HubClient(self.hub_url, "mx_tok")
            data = client.request_json("GET", "/ingest/v1/leases/overview")
            self.assertIn("nodes", data)
            self.assertEqual(data["nodes"][0]["id"], "dev-laptop")

    def test_cli_overview_acquire_conflict_renew_release(self) -> None:
        out_buf = io.StringIO()
        with mock.patch("sys.stdout", out_buf):
            rc = matrix_lease.main(
                ["overview", "--hub-url", self.hub_url, "--token", "mx_tok", "--node-id", "win"]
            )
        self.assertEqual(rc, 0)
        self.assertIn("gpu:dev-laptop:0 [FREE]", out_buf.getvalue())

        # 验证公共参数放在子命令前同样生效（如 --json overview）
        ov_front_buf = io.StringIO()
        with mock.patch("sys.stdout", ov_front_buf):
            rc_front = matrix_lease.main(
                ["--json", "--hub-url", self.hub_url, "--token", "mx_tok", "--node-id", "win", "overview"]
            )
        self.assertEqual(rc_front, 0)
        self.assertIn("nodes", json.loads(ov_front_buf.getvalue()))

        # Holder A 抢锁（跳过本地 nvidia-smi 以确保隔离）
        acq_buf = io.StringIO()
        with mock.patch("sys.stdout", acq_buf):
            rc_a = matrix_lease.main(
                [
                    "acquire",
                    "gpu:dev-laptop:0",
                    "--holder",
                    "agent-A",
                    "--task",
                    "train",
                    "--json",
                    "--hub-url",
                    self.hub_url,
                    "--token",
                    "mx_tok",
                    "--node-id",
                    "win",
                ]
            )
        self.assertEqual(rc_a, 0)
        lid = json.loads(acq_buf.getvalue())["lease"]["lease_id"]

        # Holder B 抢同一张卡 -> 必须返回 RC=2
        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            rc_b = matrix_lease.main(
                [
                    "acquire",
                    "gpu:dev-laptop:0",
                    "--holder",
                    "agent-B",
                    "--json",
                    "--hub-url",
                    self.hub_url,
                    "--token",
                    "mx_tok",
                    "--node-id",
                    "win",
                ]
            )
        self.assertEqual(rc_b, 2)
        self.assertEqual(json.loads(err_buf.getvalue())["code"], "LEASE_CONFLICT")

        # List & Renew & Release
        list_buf = io.StringIO()
        with mock.patch("sys.stdout", list_buf):
            self.assertEqual(
                matrix_lease.main(["list", "--json", "--hub-url", self.hub_url, "--token", "mx_tok"]),
                0,
            )
        self.assertEqual(len(json.loads(list_buf.getvalue())["leases"]), 1)

        ren_buf = io.StringIO()
        with mock.patch("sys.stdout", ren_buf):
            self.assertEqual(
                matrix_lease.main(
                    ["renew", lid, "--holder", "agent-A", "--ttl", "3600", "--hub-url", self.hub_url, "--token", "mx_tok"]
                ),
                0,
            )
        self.assertIn("[RENEWED]", ren_buf.getvalue())

        rel_buf = io.StringIO()
        with mock.patch("sys.stdout", rel_buf):
            self.assertEqual(
                matrix_lease.main(
                    ["release", lid, "--holder", "agent-A", "--reason", "done", "--hub-url", self.hub_url, "--token", "mx_tok"]
                ),
                0,
            )
        self.assertIn("[RELEASED]", rel_buf.getvalue())

    def test_local_nvidia_smi_guard_blocks_before_hub(self) -> None:
        fake_smi = mock.Mock(returncode=0, stdout="0, 4200, 16303, NVIDIA GeForce RTX 5070 Ti\n")
        err_buf = io.StringIO()
        with mock.patch("matrix_lease.subprocess.run", return_value=fake_smi), mock.patch("sys.stderr", err_buf):
            rc = matrix_lease.main(
                [
                    "acquire",
                    "gpu:dev-laptop:0",
                    "--holder",
                    "agent-x",
                    "--hub-url",
                    self.hub_url,
                    "--token",
                    "mx_tok",
                    "--node-id",
                    "dev-laptop",
                ]
            )
        self.assertEqual(rc, 3)
        self.assertIn("LOCAL_GPU_BUSY", err_buf.getvalue())
        # 本地拦截后绝不能发请求给 Hub
        with self.server.lock:
            self.assertEqual(len(self.server.requests), 0)

    def test_local_external_booking_guard(self) -> None:
        self.assertEqual(matrix_lease.DEFAULT_EXTERNAL_SELF_OWNERS, ())
        now = datetime.now(timezone.utc)
        active_start = (now - timedelta(hours=1)).isoformat()
        active_end = (now + timedelta(hours=2)).isoformat()
        future_start = (now + timedelta(hours=4)).isoformat()
        future_end = (now + timedelta(hours=8)).isoformat()

        class _BookingHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                body = json.dumps(
                    {
                        "reservations": [
                            {"id": 1, "owner": "bob", "gpus": [0, 1], "start": active_start, "end": active_end, "status": "active"},
                            {"id": 2, "owner": "carol", "gpus": [2], "start": future_start, "end": future_end, "status": "active"},
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _BookingHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            booking_url = f"http://127.0.0.1:{srv.server_port}/api/resources"
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                rc_hit = matrix_lease.main(
                    [
                        "acquire",
                        "gpu:gpu-cluster:0",
                        "--holder",
                        "agent-cluster",
                        "--external-booking-url",
                        booking_url,
                        "--hub-url",
                        self.hub_url,
                        "--token",
                        "mx_tok",
                        "--node-id",
                        "gpu-cluster",
                    ]
                )
            self.assertEqual(rc_hit, 4)
            self.assertIn("LOCAL_EXTERNAL_BOOKING_RESERVED", err_buf.getvalue())

            # GPU 2 是未来预约，不应被当前时间窗口拦截，应顺利向 Hub 申请成功
            out_buf = io.StringIO()
            with mock.patch("sys.stdout", out_buf):
                rc_ok = matrix_lease.main(
                    [
                        "acquire",
                        "gpu:gpu-cluster:2",
                        "--holder",
                        "agent-cluster",
                        "--external-booking-url",
                        booking_url,
                        "--hub-url",
                        self.hub_url,
                        "--token",
                        "mx_tok",
                        "--node-id",
                        "gpu-cluster",
                    ]
                )
            self.assertEqual(rc_ok, 0)
            self.assertIn("[ACQUIRED]", out_buf.getvalue())
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)

    def test_run_subcommand_heartbeat_and_auto_release(self) -> None:
        # 1. 运行一个持续 0.4s 并输出环境变量检查的子进程，heartbeat 设为 0.15s 确保触发 renew
        proc = subprocess.run(
            [
                sys.executable,
                str(SDK_DIR / "matrix_lease.py"),
                "run",
                "gpu:gpu-box-01:0",
                "--holder",
                "runner-1",
                "--ttl",
                "120",
                "--heartbeat-sec",
                "0.15",
                "--skip-local-checks",
                "--hub-url",
                self.hub_url,
                "--token",
                "mx_tok",
                "--node-id",
                "win",
                "--",
                sys.executable,
                "-c",
                "import os, time; assert os.environ.get('MATRIX_LEASE_ID'); time.sleep(0.42)",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

        with self.server.lock:
            paths = [p for m, p, _, _, _ in self.server.requests if m == "POST"]
            lse = next(iter(self.server.leases.values()))

        self.assertIn("/ingest/v1/leases/acquire", paths)
        self.assertTrue(any(p.endswith("/renew") for p in paths), msg=f"paths={paths}")
        self.assertTrue(any(p.endswith("/release") for p in paths), msg=f"paths={paths}")
        self.assertEqual(lse["status"], "released")

    def test_run_conflict_never_starts_child(self) -> None:
        # 先占用 colab:ccd-n2-a
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(
                matrix_lease.main(
                    ["acquire", "colab:ccd-n2-a", "--holder", "holder-1", "--hub-url", self.hub_url, "--token", "mx_tok"]
                ),
                0,
            )

        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "should_not_exist.txt"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SDK_DIR / "matrix_lease.py"),
                    "run",
                    "colab:ccd-n2-a",
                    "--holder",
                    "holder-2",
                    "--hub-url",
                    self.hub_url,
                    "--token",
                    "mx_tok",
                    "--",
                    sys.executable,
                    "-c",
                    f"from pathlib import Path; Path(r'{marker}').write_text('ran')",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertFalse(marker.exists())

    def test_local_external_booking_self_owner_exemption(self) -> None:
        now = datetime.now(timezone.utc)
        active_start = (now - timedelta(hours=1)).isoformat()
        active_end = (now + timedelta(hours=2)).isoformat()

        class _SelfBookingHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                body = json.dumps(
                    {
                        "reservations": [
                            {"id": 1, "owner": "bob", "gpus": [0], "start": active_start, "end": active_end, "status": "active"},
                            {"id": 2, "owner": "alice", "gpus": [1], "start": active_start, "end": active_end, "status": "active"},
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SelfBookingHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            booking_url = f"http://127.0.0.1:{srv.server_port}/api/resources"

            # 1. 默认无自豁免：他人与本人预约均拦截，验证零硬编码姓名豁免
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf), mock.patch.dict(
                os.environ, {"MATRIX_EXTERNAL_BOOKING_URL": booking_url}, clear=False
            ):
                os.environ.pop("MATRIX_EXTERNAL_SELF_OWNERS", None)
                rc_ext = matrix_lease.main(
                    [
                        "acquire",
                        "gpu:gpu-cluster:0",
                        "--holder",
                        "agent-cluster",
                        "--hub-url",
                        self.hub_url,
                        "--token",
                        "mx_tok",
                        "--node-id",
                        "gpu-cluster",
                    ]
                )
            self.assertEqual(rc_ext, 4)
            self.assertIn("LOCAL_EXTERNAL_BOOKING_RESERVED", err_buf.getvalue())
            with self.server.lock:
                self.assertEqual(len(self.server.requests), 0)

            # 2. 显式通过 --external-self-owners alice 配置己方预约豁免后放行
            out_buf = io.StringIO()
            with mock.patch("sys.stdout", out_buf):
                rc_self = matrix_lease.main(
                    [
                        "acquire",
                        "gpu:gpu-cluster:1",
                        "--holder",
                        "agent-cluster",
                        "--external-booking-url",
                        booking_url,
                        "--external-self-owners",
                        "alice",
                        "--hub-url",
                        self.hub_url,
                        "--token",
                        "mx_tok",
                        "--node-id",
                        "gpu-cluster",
                    ]
                )
            self.assertEqual(rc_self, 0)
            self.assertIn("[ACQUIRED]", out_buf.getvalue())

            # 3. 显式传 --external-self-owners "" 禁用豁免时再次拦截为 RC=4
            err_buf_2 = io.StringIO()
            with mock.patch("sys.stderr", err_buf_2):
                rc_disabled = matrix_lease.main(
                    [
                        "acquire",
                        "gpu:gpu-cluster:1",
                        "--holder",
                        "agent-cluster",
                        "--external-booking-url",
                        booking_url,
                        "--external-self-owners",
                        "",
                        "--hub-url",
                        self.hub_url,
                        "--token",
                        "mx_tok",
                        "--node-id",
                        "gpu-cluster",
                    ]
                )
            self.assertEqual(rc_disabled, 4)
            self.assertIn("LOCAL_EXTERNAL_BOOKING_RESERVED", err_buf_2.getvalue())
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
