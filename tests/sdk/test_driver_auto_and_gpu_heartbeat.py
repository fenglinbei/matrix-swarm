"""driver='auto' 原生 CLI 优先、Gemini/Claude/Codex CLI 命令构造与轻量 nvidia-smi GPU 心跳上报测试。"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from matrix_swarm.hub.models import MetricsPayload
from matrix_swarm.sdk import matrix_swarmd


class TestDriverAutoAndGpuHeartbeat(unittest.TestCase):
    def test_driver_auto_prefers_native_cli_unless_paseo_live(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.node_id = "local"
        fake_client.hub_url = "http://127.0.0.1:18770"

        # 1) 本机未安装 Paseo -> driver='auto' 直走原生 cli
        with mock.patch("matrix_swarm.sdk.matrix_swarmd.discover_paseo_env", return_value=(None, {})):
            d_no_paseo = matrix_swarmd.MatrixSwarmDaemon(fake_client)
            self.assertFalse(d_no_paseo.is_paseo_ready())
            self.assertEqual(d_no_paseo.resolve_effective_driver("auto"), ("cli", False))
            self.assertEqual(d_no_paseo.resolve_effective_driver(None), ("cli", False))
            self.assertEqual(d_no_paseo.resolve_effective_driver("paseo"), ("cli", False))

        # 2) Paseo 二进制存在但守护进程未在线 -> driver='auto' 仍走原生 cli（零额外安装/启动阻塞）
        with mock.patch("matrix_swarm.sdk.matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})), \
             mock.patch("matrix_swarm.sdk.matrix_swarmd.probe_paseo_daemon_ready", return_value=False):
            d_stopped = matrix_swarmd.MatrixSwarmDaemon(fake_client)
            self.assertFalse(d_stopped.is_paseo_ready())
            self.assertEqual(d_stopped.resolve_effective_driver("auto"), ("cli", False))

        # 3) Paseo 守护在线就绪 -> driver='auto' 升级 Paseo ACP，显式 driver='cli' 仍锁定原生 CLI
        with mock.patch("matrix_swarm.sdk.matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})), \
             mock.patch("matrix_swarm.sdk.matrix_swarmd.probe_paseo_daemon_ready", return_value=True):
            d_live = matrix_swarmd.MatrixSwarmDaemon(fake_client)
            self.assertTrue(d_live.is_paseo_ready())
            self.assertEqual(d_live.resolve_effective_driver("auto"), ("paseo", True))
            self.assertEqual(d_live.resolve_effective_driver("cli"), ("cli", False))

        # 4) 实时复核回归：缓存曾为 True，执行 driver='auto' 任务瞬间 Paseo 已挂掉 -> 必须绕过 60s 缓存实时复核并无缝回退 cli！
        probe_state = {"live": True}
        with mock.patch("matrix_swarm.sdk.matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})), \
             mock.patch(
                 "matrix_swarm.sdk.matrix_swarmd.probe_paseo_daemon_ready",
                 side_effect=lambda *_a, **_kw: probe_state["live"],
             ) as probe_mock:
            d_flaky = matrix_swarmd.MatrixSwarmDaemon(fake_client)
            self.assertTrue(d_flaky.is_paseo_ready())
            self.assertEqual(probe_mock.call_count, 1)
            # 模拟 Paseo 突然掉线，仍在 60s 缓存期内
            probe_state["live"] = False
            # resolve_effective_driver("auto") 必须触发实时探活并无缝回退 DirectCliWorkerDriver ("cli", False)
            self.assertEqual(d_flaky.resolve_effective_driver("auto"), ("cli", False))
            self.assertEqual(probe_mock.call_count, 2)

    def test_direct_cli_driver_supports_gemini_cli_fallback_when_agy_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_gemini = Path(td) / "gemini"
            fake_gemini.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_gemini.chmod(0o755)
            with mock.patch(
                "matrix_swarm.sdk.matrix_swarmd.find_cli_binary",
                side_effect=lambda name: str(fake_gemini) if name == "gemini" else None,
            ):
                cmd, fam = matrix_swarmd.DirectCliWorkerDriver.build_cli_command(
                    "gemini/gemini-2.5-pro",
                    "Implement feature",
                    role="author",
                )
                self.assertEqual(fam, "gemini")
                self.assertEqual(cmd[0], str(fake_gemini))
                self.assertIn("-m", cmd)
                self.assertIn("gemini-2.5-pro", cmd)
                self.assertIn("--yolo", cmd)

                cmd_ro, _ = matrix_swarmd.DirectCliWorkerDriver.build_cli_command(
                    "gemini/gemini-2.5-flash",
                    "Review feature",
                    role="verifier",
                )
                self.assertNotIn("--yolo", cmd_ro)

    def test_probe_nvidia_gpus_parsing_and_missing_binary_silent(self) -> None:
        fake_stdout = (
            "0, NVIDIA GeForce RTX 4090, 42, 6144, 24564, 58, 215.4\n"
            "1, NVIDIA L4, [N/A], 512, 23034, 39, [Not Supported]\n"
        )
        with mock.patch(
            "matrix_swarm.sdk.matrix_swarmd.subprocess.run",
            return_value=subprocess.CompletedProcess(args=["nvidia-smi"], returncode=0, stdout=fake_stdout, stderr=""),
        ):
            gpus = matrix_swarmd.probe_nvidia_gpus()
        self.assertEqual(len(gpus), 2)
        self.assertEqual(gpus[0]["index"], 0)
        self.assertEqual(gpus[0]["name"], "NVIDIA GeForce RTX 4090")
        self.assertEqual(gpus[0]["util_pct"], 42.0)
        self.assertEqual(gpus[0]["mem_used_mb"], 6144.0)
        self.assertEqual(gpus[0]["mem_total_mb"], 24564.0)
        self.assertEqual(gpus[0]["temp_c"], 58.0)
        self.assertEqual(gpus[0]["power_w"], 215.4)
        self.assertEqual(gpus[1]["util_pct"], 0.0)
        self.assertIsNone(gpus[1]["power_w"])

        # 无 nvidia-smi 时静默返回空列表绝不报错
        with mock.patch("matrix_swarm.sdk.matrix_swarmd.subprocess.run", side_effect=FileNotFoundError("nvidia-smi")):
            self.assertEqual(matrix_swarmd.probe_nvidia_gpus(), [])

    def test_lightweight_metrics_payload_validates_against_hub_schema_and_posts(self) -> None:
        fake_stdout = "0, NVIDIA RTX 5070 Ti, 15, 2400, 16303, 49, 88.5\n"
        with mock.patch(
            "matrix_swarm.sdk.matrix_swarmd.subprocess.run",
            return_value=subprocess.CompletedProcess(args=["nvidia-smi"], returncode=0, stdout=fake_stdout, stderr=""),
        ):
            raw_payload = matrix_swarmd.collect_lightweight_metrics_payload(agent_version="0.1.0")
        validated = MetricsPayload.model_validate(raw_payload)
        self.assertEqual(len(validated.gpus), 1)
        self.assertEqual(validated.gpus[0].mem_used_mb, 2400.0)

        fake_client = mock.MagicMock()
        fake_client.node_id = "local"
        fake_client.hub_url = "http://127.0.0.1:18770"
        with mock.patch("matrix_swarm.sdk.matrix_swarmd.discover_paseo_env", return_value=(None, {})), \
             mock.patch("matrix_swarm.sdk.matrix_swarmd.probe_nvidia_gpus", return_value=raw_payload["gpus"]):
            daemon = matrix_swarmd.MatrixSwarmDaemon(fake_client)
            ok = daemon.report_host_metrics_once()
        self.assertTrue(ok)
        fake_client.request.assert_called_once()
        method, path = fake_client.request.call_args.args[:2]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/ingest/v1/metrics")
        self.assertEqual(fake_client.request.call_args.kwargs["payload"]["gpus"][0]["mem_used_mb"], 2400.0)

    def test_hub_resolved_auto_driver_reprobes_on_daemon_and_isolates_cross_driver_session(self) -> None:
        """#32-3: Hub resolves driver='auto' -> 'paseo' while ready, then Paseo stops before task poll -> daemon reprobes & falls back to CLI with isolated session."""
        import tempfile
        from pathlib import Path
        from starlette.testclient import TestClient
        from matrix_swarm.hub.config import Settings
        from matrix_swarm.hub.main import create_swarm_app
        from matrix_swarm.sdk import matrix_swarm as sdk_ms

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            repo = tmp_path / "r_auto"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo), check=True, capture_output=True)
            (repo / "a.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "a.txt"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

            cfg = Settings(
                data_dir=tmp_path / "data",
                auth_mode="local",
                auto_bootstrap_local_node=True,
                local_node_id="local",
                dev_allow_testclient=True,
                static_dir=str(tmp_path / "no_ui"),
            )
            app = create_swarm_app(cfg, enable_background_tasks=False)
            with TestClient(app) as tc:
                tok = cfg.local_node_token_path.read_text(encoding="utf-8").strip()
                client = sdk_ms.MatrixSwarmClient(hub_url="http://127.0.0.1:18770", token=tok, node_id="local")

                def _inmem_req(method: str, path: str, payload: object = None, *, query: dict | None = None, timeout: float | None = None) -> dict:
                    hdrs = {"Authorization": f"Bearer {tok}"}
                    clean_q = {k: v for k, v in (query or {}).items() if v is not None}
                    resp = tc.request(method.upper(), path, params=clean_q, json=payload, headers=hdrs)
                    self.assertLess(resp.status_code, 400, resp.text)
                    return resp.json()

                client.request = _inmem_req  # type: ignore[method-assign]
                # 1. Node initially reports Paseo ready=True on daemon/poll -> auto resolves to paseo
                client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.01, "max_tasks": 1, "paseo_ready": True})
                client.request(
                    "POST",
                    "/ingest/v1/swarm/models",
                    {
                        "replace_all": True,
                        "repos": {"demo": str(repo)},
                        "items": [
                            {"provider": "claude", "family": "claude", "driver": "paseo", "default_model": "claude-sonnet-4-6@high", "models": ["claude-sonnet-4-6@high"], "status": "available"},
                            {"provider": "claude", "family": "claude", "driver": "cli", "default_model": "claude-sonnet-4-6@high", "models": ["claude-sonnet-4-6@high"], "status": "available"},
                        ],
                    },
                )
                sw = client.create_swarm(title="Auto Cross-Layer", project="demo", repo_root=str(repo), home_node="local")["swarm"]
                sid = sw["swarm_id"]
                added = client.add_member(sid, name="ver", role="verifier", driver="auto", provider_model="claude/claude-sonnet-4-6@high", workspace_mode="inherit", brief="Check")
                self.assertEqual(added["members"][0]["driver"], "paseo")

                tasks = client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.01, "max_tasks": 5, "paseo_ready": False})["tasks"]
                self.assertEqual(len(tasks), 1)
                self.assertEqual(tasks[0]["params"]["driver"], "paseo")
                self.assertEqual(tasks[0]["params"]["requested_driver"], "auto")

                # 2. Paseo binary still exists, but Paseo service stopped (probe_paseo_daemon_ready -> False)
                probe_calls: list[str] = []

                def _probe_down(pbin: str, penv: object, timeout_sec: float = 2.5) -> bool:
                    probe_calls.append(pbin)
                    return False

                with mock.patch("matrix_swarm.sdk.matrix_swarmd.discover_paseo_env", return_value=("/usr/local/bin/paseo", {})), \
                     mock.patch("matrix_swarm.sdk.matrix_swarmd.probe_paseo_daemon_ready", side_effect=_probe_down), \
                     mock.patch.object(matrix_swarmd.DirectCliWorkerDriver, "run_turn") as mock_run_turn:
                    cli_calls: list[dict] = []

                    def _fake_cli_turn(**kw: object) -> dict:
                        cli_calls.append(dict(kw))
                        return {
                            "returncode": 0,
                            "family": "claude",
                            "driver_session_id": "cli_sid_001",
                            "summary": "ok",
                            "raw_output": "ok",
                            "quota_exhausted": False,
                            "log_tail": ["ok"],
                        }

                    mock_run_turn.side_effect = _fake_cli_turn
                    daemon = matrix_swarmd.MatrixSwarmDaemon(client)
                    # Seed a fresh (<60s) positive Paseo cache so ONLY force_probe=True will bypass cache & detect outage
                    daemon._paseo_ready_cache = (matrix_swarmd.time.monotonic(), True)
                    daemon._cleanup_state_path = tmp_path / "ledger.json"
                    # Inject a synthetic stale Paseo driver_session_id to prove cross-driver session isolation
                    tasks[0]["params"]["driver_session_id"] = "paseo-uuid-stale-999"
                    daemon.execute_task(tasks[0])

                self.assertEqual(len(probe_calls), 1)  # force_probe=True bypassed fresh positive cache!
                self.assertEqual(len(cli_calls), 1)
                self.assertIsNone(cli_calls[0].get("session_id"))

                # 3. Verify Hub recorded effective driver='cli' + new CLI session, AND a follow-up wake preserves requested_driver='auto'
                sw_after = client.get_swarm(sid, compact=True, verbose=True, member="ver")
                ver_mem = next(m for m in sw_after["members"] if m["name"] == "ver")
                self.assertEqual(ver_mem["driver"], "cli")
                self.assertEqual(ver_mem["driver_session_id"], "cli_sid_001")
                client.post_message(sid, text="@ver Follow-up wake")
                wake_tasks = client.request("POST", "/ingest/v1/swarm/daemon/poll", {"timeout_sec": 0.01, "max_tasks": 5, "paseo_ready": True})["tasks"]
                self.assertEqual(len(wake_tasks), 1)
                self.assertEqual(wake_tasks[0]["params"]["requested_driver"], "auto")


if __name__ == "__main__":
    unittest.main()
