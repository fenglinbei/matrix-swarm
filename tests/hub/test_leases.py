from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any

import httpx

from matrix_swarm.hub.main import create_swarm_app
from conftest import (
    auth_headers,
    make_metrics_payload,
    make_test_settings,
    seed_test_nodes_async,
)


async def test_lease_auth_lifecycle_conflict_and_idempotency(tmp_path: Path) -> None:
    settings = make_test_settings(tmp_path)
    app = create_swarm_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        tokens = await seed_test_nodes_async(app.state.db)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            h_win = {"Authorization": f"Bearer {tokens['win']}"}
            h_jl = {"Authorization": f"Bearer {tokens['dev-laptop']}"}

            # 1. 无 token / 错 token 必须返回 401
            r_no = await client.get("/ingest/v1/leases")
            assert r_no.status_code == 401
            r_bad = await client.post(
                "/ingest/v1/leases/acquire",
                headers={"Authorization": "Bearer wrong-token"},
                json={"resource_key": "gpu:dev-laptop:0", "holder": "x"},
            )
            assert r_bad.status_code == 401

            # 2. win 申请 dev-laptop GPU 0 租约
            r_acq = await client.post(
                "/ingest/v1/leases/acquire",
                headers=h_win,
                json={
                    "resource_key": "gpu:dev-laptop:0",
                    "holder": "agy:6c4f401d@win",
                    "agent_kind": "antigravity",
                    "project": "ntl",
                    "task": "fold0 training",
                    "pid": 22334,
                    "ttl_sec": 300,
                },
            )
            assert r_acq.status_code == 200, r_acq.text
            d1 = r_acq.json()
            assert d1["ok"] is True and d1["reused"] is False
            lease_id = d1["lease"]["lease_id"]
            assert d1["lease"]["target_node"] == "dev-laptop"
            assert d1["lease"]["caller_node"] == "win"
            assert d1["lease"]["status"] == "active"

            # 3. 不同 holder 抢占同一资源 -> 409 LEASE_CONFLICT 且含原持有人详情
            r_conf = await client.post(
                "/ingest/v1/leases/acquire",
                headers=h_jl,
                json={
                    "resource_key": "gpu:dev-laptop:0",
                    "holder": "claude:9988@dev-laptop",
                    "agent_kind": "claude",
                    "task": "other exp",
                    "ttl_sec": 300,
                },
            )
            assert r_conf.status_code == 409
            detail = r_conf.json()["detail"]
            assert detail["code"] == "LEASE_CONFLICT"
            assert detail["current_lease"]["holder"] == "agy:6c4f401d@win"
            assert detail["current_lease"]["task"] == "fold0 training"

            # 4. 同 holder 再次申请 -> 幂等续期 reused=True
            r_reuse = await client.post(
                "/ingest/v1/leases/acquire",
                headers=h_win,
                json={
                    "resource_key": "gpu:dev-laptop:0",
                    "holder": "agy:6c4f401d@win",
                    "agent_kind": "antigravity",
                    "task": "fold0 training step2",
                    "ttl_sec": 600,
                },
            )
            assert r_reuse.status_code == 200
            d_re = r_reuse.json()
            assert d_re["reused"] is True
            assert d_re["lease"]["lease_id"] == lease_id
            assert d_re["lease"]["ttl_sec"] == 600
            assert d_re["lease"]["task"] == "fold0 training step2"

            # 5. 查询 & 显式 renew & 非持有人 release 拒绝 -> 持有人正常 release
            r_list = await client.get("/ingest/v1/leases?node_id=dev-laptop", headers=h_jl)
            assert r_list.status_code == 200
            assert len(r_list.json()["leases"]) == 1

            r_ren = await client.post(
                f"/ingest/v1/leases/{lease_id}/renew",
                headers=h_win,
                json={"holder": "agy:6c4f401d@win", "ttl_sec": 900},
            )
            assert r_ren.status_code == 200
            assert r_ren.json()["lease"]["ttl_sec"] == 900

            r_rel_bad = await client.post(
                f"/ingest/v1/leases/{lease_id}/release",
                headers=h_jl,
                json={"holder": "claude:9988@dev-laptop"},
            )
            assert r_rel_bad.status_code == 403

            r_rel_ok = await client.post(
                f"/ingest/v1/leases/{lease_id}/release",
                headers=h_win,
                json={"holder": "agy:6c4f401d@win", "reason": "done"},
            )
            assert r_rel_ok.status_code == 200
            assert r_rel_ok.json()["lease"]["status"] == "released"

            # 释放后他人可申请成功
            r_acq2 = await client.post(
                "/ingest/v1/leases/acquire",
                headers=h_jl,
                json={"resource_key": "gpu:dev-laptop:0", "holder": "claude:9988@dev-laptop", "ttl_sec": 120},
            )
            assert r_acq2.status_code == 200


async def test_concurrent_acquire_race_only_one_wins(tmp_path: Path) -> None:
    settings = make_test_settings(tmp_path)
    app = create_swarm_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        tokens = await seed_test_nodes_async(app.state.db)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async def try_one(i: int):
                return await client.post(
                    "/ingest/v1/leases/acquire",
                    headers={"Authorization": f"Bearer {tokens['gpu-box-01']}"},
                    json={
                        "resource_key": "gpu:gpu-box-01:0",
                        "holder": f"worker-{i}@gpu-box-01",
                        "task": f"race-{i}",
                        "ttl_sec": 120,
                    },
                )

            resps = await asyncio.gather(*(try_one(i) for i in range(10)))
            codes = sorted(r.status_code for r in resps)
            assert codes == [200] + [409] * 9, codes


async def test_expired_lease_auto_reclaimed_on_acquire(tmp_path: Path) -> None:
    settings = make_test_settings(tmp_path)
    app = create_swarm_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        tokens = await seed_test_nodes_async(app.state.db)
        now = int(time.time())
        await app.state.db.execute(
            """
            INSERT INTO resource_leases (
                lease_id, resource_key, target_node, caller_node, holder,
                agent_kind, project, task, pid, status, ttl_sec,
                acquired_at, heartbeat_at, expires_at, released_at, meta_json
            ) VALUES ('lse_old_expired', 'gpu:win:0', 'win', 'win', 'old@win', 'cli', '', 'stale', 999, 'active', 60, ?, ?, ?, NULL, '{}')
            """,
            (now - 120, now - 120, now - 5),
        )
        await app.state.db.commit()

        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.post(
                "/ingest/v1/leases/acquire",
                headers={"Authorization": f"Bearer {tokens['dev-laptop']}"},
                json={"resource_key": "gpu:win:0", "holder": "new@dev-laptop", "ttl_sec": 120},
            )
            assert r.status_code == 200
            assert r.json()["lease"]["holder"] == "new@dev-laptop"

            async with app.state.db.execute(
                "SELECT status FROM resource_leases WHERE lease_id = 'lse_old_expired'"
            ) as cur:
                old_row = await cur.fetchone()
            assert old_row["status"] == "expired"


async def test_unleased_gpu_busy_guard_pluggable_lease_guards_and_overview(tmp_path: Path) -> None:
    """Verify >= 1500 MiB UNLEASED_GPU_BUSY protection, pluggable async lease_guards, and overview states."""

    class ExternalReservationGuard:
        async def check_acquire(
            self,
            *,
            resource_key: str,
            allow_shared_gpu: bool,
            **_: Any,
        ) -> dict[str, Any] | None:
            if allow_shared_gpu:
                return None
            if resource_key == "gpu:gpu-cluster:0":
                return {
                    "code": "BOOKED_EXTERNAL",
                    "message": "gpu-cluster GPU 0 is reserved by external scheduler (owner: bob)",
                    "reservation": {"id": 1, "owner": "bob", "gpus": [0]},
                }
            return None

        async def check_overview(self, **_: Any) -> dict[str, Any]:
            return {
                "gpu_overrides": {
                    "gpu:gpu-cluster:0": {
                        "availability": "BOOKED_EXTERNAL",
                        "is_self": False,
                        "reservation": {"id": 1, "owner": "bob", "gpus": [0]},
                    },
                    "gpu:gpu-cluster:1": {
                        "availability": "BOOKED_EXTERNAL",
                        "is_self": True,
                        "reservation": {"id": 2, "owner": "alice", "gpus": [1]},
                    },
                },
                "external_reservations": {
                    "available": True,
                    "items": [{"id": 1, "owner": "bob", "gpus": [0]}],
                },
            }

    settings = make_test_settings(tmp_path)
    app = create_swarm_app(
        settings,
        enable_background_tasks=False,
        lease_guards=[ExternalReservationGuard()],
    )

    async with app.router.lifespan_context(app):
        tokens = await seed_test_nodes_async(app.state.db)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            now = int(time.time())
            # dev-laptop: GPU 0 has 6500 MiB used (unleased), GPU 1 is free
            p_jl = make_metrics_payload(ts=now, hostname="dev-laptop")
            p_jl["gpus"] = [
                {"index": 0, "vendor": "nvidia", "name": "RTX 5070 Ti", "util_pct": 85.0, "mem_used_mb": 6500.0, "mem_total_mb": 12227.0, "processes": [{"pid": 777, "name": "python"}]},
                {"index": 1, "vendor": "nvidia", "name": "RTX Free", "util_pct": 0.0, "mem_used_mb": 20.0, "mem_total_mb": 12227.0, "processes": []},
            ]
            assert (await client.post("/ingest/v1/metrics", json=p_jl, headers={"Authorization": f"Bearer {tokens['dev-laptop']}"})).status_code == 200

            # gpu-cluster: GPUs 0..3 idle (GPU 0 blocked by external guard, GPU 1 self-booked, GPU 2 & 3 free)
            p_cl = make_metrics_payload(ts=now, hostname="gpu-cluster")
            p_cl["gpus"] = [
                {"index": idx, "vendor": "nvidia", "name": "NVIDIA L20", "util_pct": 0.0, "mem_used_mb": 10.0, "mem_total_mb": 46068.0, "processes": []}
                for idx in range(4)
            ]
            assert (await client.post("/ingest/v1/metrics", json=p_cl, headers={"Authorization": f"Bearer {tokens['gpu-cluster']}"})).status_code == 200

            # 1. Unleased GPU >= 1500 MiB rejected with 409 UNLEASED_GPU_BUSY
            r_busy = await client.post(
                "/ingest/v1/leases/acquire",
                headers={"Authorization": f"Bearer {tokens['win']}"},
                json={"resource_key": "gpu:dev-laptop:0", "holder": "agy@win"},
            )
            assert r_busy.status_code == 409
            assert r_busy.json()["detail"]["code"] == "UNLEASED_GPU_BUSY"

            # allow_shared_gpu=True bypasses guard
            r_shared = await client.post(
                "/ingest/v1/leases/acquire",
                headers={"Authorization": f"Bearer {tokens['win']}"},
                json={"resource_key": "gpu:dev-laptop:0", "holder": "agy@win", "allow_shared_gpu": True, "task": "shared eval"},
            )
            assert r_shared.status_code == 200
            shared_id = r_shared.json()["lease"]["lease_id"]

            # 2. Pluggable lease_guard blocks gpu:gpu-cluster:0 with 409 BOOKED_EXTERNAL, allows GPU 1 & 2
            r_ext_block = await client.post(
                "/ingest/v1/leases/acquire",
                headers={"Authorization": f"Bearer {tokens['win']}"},
                json={"resource_key": "gpu:gpu-cluster:0", "holder": "agy@win"},
            )
            assert r_ext_block.status_code == 409
            assert r_ext_block.json()["detail"]["code"] == "BOOKED_EXTERNAL"

            r_ok = await client.post(
                "/ingest/v1/leases/acquire",
                headers={"Authorization": f"Bearer {tokens['win']}"},
                json={"resource_key": "gpu:gpu-cluster:2", "holder": "agy@win", "task": "open slot"},
            )
            assert r_ok.status_code == 200

            # 3. Overview reflects FREE / LEASED / UNLEASED_BUSY / BOOKED_EXTERNAL
            p_box = make_metrics_payload(ts=now, hostname="gpu-box-01")
            p_box["gpus"] = [
                {"index": 0, "vendor": "nvidia", "name": "RTX 2060", "util_pct": 90.0, "mem_used_mb": 4200.0, "mem_total_mb": 12288.0, "processes": []}
            ]
            assert (await client.post("/ingest/v1/metrics", json=p_box, headers={"Authorization": f"Bearer {tokens['gpu-box-01']}"})).status_code == 200

            ov_resp = await client.get("/ingest/v1/leases/overview", headers={"Authorization": f"Bearer {tokens['win']}"})
            assert ov_resp.status_code == 200
            ov = ov_resp.json()
            nmap = {n["id"]: n for n in ov["nodes"]}
            assert nmap["dev-laptop"]["gpus"][0]["availability"] == "LEASED"
            assert nmap["dev-laptop"]["gpus"][1]["availability"] == "FREE"
            assert nmap["gpu-box-01"]["gpus"][0]["availability"] == "UNLEASED_BUSY"
            assert nmap["gpu-cluster"]["gpus"][0]["availability"] == "BOOKED_EXTERNAL"
            assert nmap["gpu-cluster"]["gpus"][1]["availability"] == "FREE"
            assert nmap["gpu-cluster"]["gpus"][1]["gpubook_is_self"] is True
            assert nmap["gpu-cluster"]["gpus"][2]["availability"] == "LEASED"
            assert nmap["gpu-cluster"]["gpus"][3]["availability"] == "FREE"
            assert nmap["win"]["status"] == "unknown"

            # 4. /api/v1/leases admin routes & force release
            assert (await client.get("/api/v1/leases")).status_code == 403
            r_adm_ov = await client.get("/api/v1/leases/overview", headers=auth_headers())
            assert r_adm_ov.status_code == 200
            r_adm_list = await client.get("/api/v1/leases", headers=auth_headers())
            assert r_adm_list.status_code == 200 and len(r_adm_list.json()["leases"]) == 2

            r_adm_rel = await client.post(
                f"/api/v1/leases/{shared_id}/release",
                headers=auth_headers(),
                json={"force": True, "reason": "admin cleanup"},
            )
            assert r_adm_rel.status_code == 200
            assert r_adm_rel.json()["lease"]["status"] == "force_released"


async def test_callable_async_lease_guard_blocks_custom_resource(tmp_path: Path) -> None:
    """Verify simple async function callback works as a lease_guard for custom:* resources too."""

    async def maintenance_guard(resource_key: str, holder: str) -> dict[str, Any] | None:
        if resource_key == "custom:local:maint-window":
            return {"code": "MAINTENANCE_LOCK", "message": f"Blocked for {holder}"}
        return None

    settings = make_test_settings(tmp_path, auto_bootstrap_local_node=True, local_node_id="local")
    app = create_swarm_app(settings, enable_background_tasks=False, lease_guards=[maintenance_guard])

    async with app.router.lifespan_context(app):
        tok = settings.local_node_token_path.read_text(encoding="utf-8").strip()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_blk = await client.post(
                "/ingest/v1/leases/acquire",
                headers={"Authorization": f"Bearer {tok}"},
                json={"resource_key": "custom:local:maint-window", "holder": "worker@local"},
            )
            assert r_blk.status_code == 409
            assert r_blk.json()["detail"]["code"] == "MAINTENANCE_LOCK"

            r_ok = await client.post(
                "/ingest/v1/leases/acquire",
                headers={"Authorization": f"Bearer {tok}"},
                json={"resource_key": "custom:local:normal-slot", "holder": "worker@local"},
            )
            assert r_ok.status_code == 200
