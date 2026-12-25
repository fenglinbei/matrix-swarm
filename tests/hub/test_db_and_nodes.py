from __future__ import annotations

import asyncio
import os
from pathlib import Path
import stat
import time

import aiosqlite
import httpx
import pytest

from matrix_swarm.hub.db import (
    SEED_NODES,
    acquire_db_write_lock,
    get_db_write_lock,
    init_db,
)
from matrix_swarm.hub.main import create_swarm_app
from matrix_swarm.hub.rollup import check_heartbeats_once, prune_old_data_once, rollup_1m_once
from conftest import (
    auth_headers,
    make_metrics_payload,
    make_test_settings,
)


async def test_seed_nodes_empty_and_sqlite_pragmas(tmp_path: Path) -> None:
    assert SEED_NODES == []
    settings = make_test_settings(tmp_path)
    db = await init_db(settings)
    try:
        # Check SQLite PRAGMAs
        async with db.execute("PRAGMA journal_mode;") as cur:
            assert (await cur.fetchone())[0].lower() == "wal"
        async with db.execute("PRAGMA auto_vacuum;") as cur:
            # 2 == INCREMENTAL
            assert int((await cur.fetchone())[0]) == 2
        async with db.execute("PRAGMA foreign_keys;") as cur:
            assert int((await cur.fetchone())[0]) == 1

        # Fresh open-source DB has ZERO pre-seeded hardcoded nodes
        async with db.execute("SELECT * FROM nodes") as cur:
            rows = await cur.fetchall()
        assert rows == []
        assert not settings.bootstrap_tokens_path.exists()
        assert not settings.local_node_token_path.exists()
    finally:
        await db.close()


async def test_auto_bootstrap_local_node_idempotent_and_token_permissions(tmp_path: Path) -> None:
    settings = make_test_settings(
        tmp_path,
        auth_mode="local",
        proxy_secret="",
        auto_bootstrap_local_node=True,
        local_node_id="local",
        local_node_name="dev-workstation",
    )
    app = create_swarm_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        async with app.state.db.execute("SELECT * FROM nodes") as cur:
            rows = await cur.fetchall()
        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == "local"
        assert row["slot_code"] == "N01"
        assert row["display_name"] == "dev-workstation"
        assert row["role"] == "workstation"
        assert row["status"] == "unknown"

        tok_path = settings.local_node_token_path
        assert tok_path.is_file()
        mode = stat.S_IMODE(os.stat(tok_path).st_mode)
        assert mode == 0o600
        local_token = tok_path.read_text(encoding="utf-8").strip()
        assert local_token.startswith("mx_") and len(local_token) == 35

        # Token authenticates /ingest/v1/metrics seamlessly
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18770") as client:
            r = await client.post(
                "/ingest/v1/metrics",
                json=make_metrics_payload(ts=int(time.time()), hostname="dev-workstation"),
                headers={"Authorization": f"Bearer {local_token}"},
            )
            assert r.status_code == 200
            assert r.json()["node_id"] == "local"

    # Re-initializing DB must be idempotent and MUST NOT overwrite local-node-token
    token_before = settings.local_node_token_path.read_text(encoding="utf-8")
    db2 = await init_db(settings)
    try:
        async with db2.execute("SELECT COUNT(*) AS cnt FROM nodes") as cur:
            assert int((await cur.fetchone())["cnt"]) == 1
    finally:
        await db2.close()
    assert settings.local_node_token_path.read_text(encoding="utf-8") == token_before


async def test_reentrant_write_lock_auto_rollback_on_outermost_exception(tmp_path: Path) -> None:
    settings = make_test_settings(tmp_path)
    db = await init_db(settings)
    try:
        # 1. Outermost exception with uncommitted write MUST auto-rollback so no orphan tx remains
        with pytest.raises(RuntimeError, match="boom-outer"):
            async with acquire_db_write_lock(db):
                await db.execute(
                    """
                    INSERT INTO nodes (
                        id, slot_code, display_name, role, os, arch,
                        token_hash, token_prefix, status, sort_order, created_at
                    ) VALUES ('ghost', 'N01', 'ghost', 'workstation', 'linux', 'x86_64', 'hash1', 'mx_1234', 'unknown', 1, 100)
                    """
                )
                assert db.in_transaction is True
                raise RuntimeError("boom-outer")

        assert db.in_transaction is False
        assert not get_db_write_lock(db).locked()
        async with db.execute("SELECT COUNT(*) AS cnt FROM nodes WHERE id = 'ghost'") as cur:
            assert int((await cur.fetchone())["cnt"]) == 0

        # 2. Inner caught exception inside reentrant lock must NOT prematurely roll back outer commit
        async with acquire_db_write_lock(db):
            await db.execute(
                """
                INSERT INTO nodes (
                    id, slot_code, display_name, role, os, arch,
                    token_hash, token_prefix, status, sort_order, created_at
                ) VALUES ('kept', 'N01', 'kept', 'workstation', 'linux', 'x86_64', 'hash2', 'mx_5678', 'unknown', 1, 100)
                """
            )
            try:
                async with acquire_db_write_lock(db):
                    raise ValueError("inner-handled")
            except ValueError:
                pass
            assert db.in_transaction is True
            await db.commit()

        async with db.execute("SELECT COUNT(*) AS cnt FROM nodes WHERE id = 'kept'") as cur:
            assert int((await cur.fetchone())["cnt"]) == 1
    finally:
        await db.close()


async def test_rollup_heartbeat_and_prune_with_write_lock_and_alert_sink(tmp_path: Path) -> None:
    sink_events: list[tuple[str, dict[str, object]]] = []

    async def capture_alert_sink(event_type: str, payload: dict[str, object]) -> list[dict[str, object]]:
        sink_events.append((event_type, payload))
        return [{"type": event_type, "node_id": payload.get("node", {}).get("id")}]  # type: ignore[union-attr]

    settings = make_test_settings(
        tmp_path,
        auto_bootstrap_local_node=True,
        local_node_id="local",
    )
    app = create_swarm_app(settings, enable_background_tasks=False, alert_sink=capture_alert_sink)

    async with app.router.lifespan_context(app):
        local_token = settings.local_node_token_path.read_text(encoding="utf-8").strip()
        base_ts = 1796572800
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.post(
                "/ingest/v1/metrics",
                json=make_metrics_payload(ts=base_ts, hostname="local"),
                headers={"Authorization": f"Bearer {local_token}"},
            )
            assert r.status_code == 200

        assert any(ev[0] == "metrics" for ev in sink_events)

        # Rollup completed minute bucket
        inserted = await rollup_1m_once(app.state.db, now=base_ts + 120)
        assert inserted == 1

        # Advance time >30s -> heartbeat check marks local offline & triggers alert_sink("node_offline")
        now_future = int(time.time()) + 60
        transitions = await check_heartbeats_once(
            app.state.db,
            app.state.hub_state,
            app.state.ws_manager,
            settings,
            now=now_future,
            swarm_bus=app.state.swarm_bus,
            lease_lock=app.state.lease_lock,
            alert_sink=app.state.alert_sink,
        )
        assert ("local", "offline") in transitions
        assert any(ev[0] == "node_offline" for ev in sink_events)

        # Prune runs cleanly under write lock
        prune_stats = await prune_old_data_once(app.state.db, now=now_future + 90000)
        assert prune_stats["metrics_raw_deleted"] >= 1


async def test_node_crud_and_token_rotation(tmp_path: Path) -> None:
    settings = make_test_settings(tmp_path)
    app = create_swarm_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # First created node receives N01 since SEED_NODES is empty
            r = await client.post(
                "/api/v1/nodes",
                headers=auth_headers(),
                json={
                    "id": "lab-gpu",
                    "display_name": "lab-gpu",
                    "role": "compute",
                    "os": "linux",
                    "arch": "x86_64",
                    "sleep_alert_hours": 12.0,
                },
            )
            assert r.status_code == 200
            created = r.json()
            old_token = created["token"]
            assert created["node"]["slot_code"] == "N01"
            assert created["node"]["sleep_alert_hours"] == 12.0

            # Duplicate ID rejected
            r = await client.post(
                "/api/v1/nodes",
                headers=auth_headers(),
                json={
                    "id": "lab-gpu",
                    "display_name": "lab-gpu",
                    "role": "compute",
                    "os": "linux",
                    "arch": "x86_64",
                },
            )
            assert r.status_code == 409

            # PATCH update
            r = await client.patch(
                "/api/v1/nodes/lab-gpu",
                headers=auth_headers(),
                json={"display_name": "Lab GPU Box", "sleep_alert_hours": None},
            )
            assert r.status_code == 200
            assert r.json()["node"]["display_name"] == "Lab GPU Box"
            assert r.json()["node"]["sleep_alert_hours"] is None

            # Rotate token -> old token rejected, new token accepted
            r = await client.post("/api/v1/nodes/lab-gpu/rotate-token", headers=auth_headers())
            assert r.status_code == 200
            new_token = r.json()["token"]
            assert new_token != old_token

            payload = make_metrics_payload(ts=1796572800, hostname="lab-gpu")
            assert (
                await client.post(
                    "/ingest/v1/metrics",
                    json=payload,
                    headers={"Authorization": f"Bearer {old_token}"},
                )
            ).status_code == 401
            assert (
                await client.post(
                    "/ingest/v1/metrics",
                    json=payload,
                    headers={"Authorization": f"Bearer {new_token}"},
                )
            ).status_code == 200

            # Delete node cascades cleanly
            r = await client.delete("/api/v1/nodes/lab-gpu", headers=auth_headers())
            assert r.status_code == 200
            listed = (await client.get("/api/v1/nodes", headers=auth_headers())).json()["nodes"]
            assert all(n["id"] != "lab-gpu" for n in listed)


async def test_cancelled_queued_write_does_not_leak_dirty_rows_to_next_writer(tmp_path: Path) -> None:
    """Regression test (#18 P1): cancelling a task after an aiosqlite write is enqueued
    (deterministically while db.in_transaction is STILL False!) MUST unconditionally enqueue ROLLBACK
    via asyncio.shield and wait for completion before releasing the write lock so the next writer
    never commits dirty cancelled rows."""
    import threading

    settings = make_test_settings(tmp_path)
    db = await init_db(settings)
    try:
        for idx in range(5):
            worker_entered = threading.Event()
            release_worker = threading.Event()

            def _pause_worker() -> None:
                worker_entered.set()
                release_worker.wait(timeout=5.0)

            # 1. Occupy aiosqlite's FIFO worker thread with a non-transactional callback so
            #    db.in_transaction is guaranteed to stay False while the INSERT sits queued behind it!
            blocker = asyncio.create_task(db._execute(_pause_worker))
            await asyncio.to_thread(worker_entered.wait, 5.0)
            assert db.in_transaction is False

            queued_ev = asyncio.Event()

            async def _cancelled_writer(i: int) -> None:
                async with acquire_db_write_lock(db):
                    insert_task = asyncio.create_task(
                        db.execute(
                            """
                            INSERT INTO nodes (
                                id, slot_code, display_name, role, os, arch,
                                token_hash, token_prefix, status, sort_order, created_at
                            ) VALUES (?, ?, ?, 'workstation', 'linux', 'x86_64', ?, 'mx_canc', 'unknown', ?, 100)
                            """,
                            (f"cancelled-{i}", f"C{i:02d}", f"cancelled-{i}", f"hash-c-{i}", 100 + i),
                        ).__aenter__()
                    )
                    # Yield so insert_task puts INSERT into aiosqlite's FIFO queue behind _pause_worker
                    await asyncio.sleep(0)
                    assert db.in_transaction is False
                    queued_ev.set()
                    await insert_task

            t_cancel = asyncio.create_task(_cancelled_writer(idx))
            await queued_ev.wait()
            # Cancel while INSERT is queued on worker thread AND db.in_transaction is STILL False!
            assert db.in_transaction is False
            t_cancel.cancel()
            # Yield once so __aexit__ runs and queues ROLLBACK behind the queued INSERT before releasing worker
            await asyncio.sleep(0.01)
            release_worker.set()
            await blocker
            with pytest.raises(asyncio.CancelledError):
                await t_cancel

            # 2. Next writer acquires lock, inserts a legitimate row, and commits
            async with acquire_db_write_lock(db):
                await db.execute(
                    """
                    INSERT INTO nodes (
                        id, slot_code, display_name, role, os, arch,
                        token_hash, token_prefix, status, sort_order, created_at
                    ) VALUES (?, ?, ?, 'workstation', 'linux', 'x86_64', ?, 'mx_kept', 'unknown', ?, 200)
                    """,
                    (f"kept-{idx}", f"K{idx:02d}", f"kept-{idx}", f"hash-k-{idx}", 200 + idx),
                )
                await db.commit()

            assert db.in_transaction is False

        # Verify via an independent SQLite connection that ZERO cancelled rows leaked
        async with aiosqlite.connect(str(settings.db_path)) as reader:
            async with reader.execute("SELECT id FROM nodes ORDER BY id") as cur:
                ids = [str(r[0]) for r in await cur.fetchall()]
        assert [x for x in ids if x.startswith("cancelled-")] == []
        assert [x for x in ids if x.startswith("kept-")] == [f"kept-{i}" for i in range(5)]
    finally:
        await db.close()


async def test_local_node_token_sync_on_rotate_rebuild_and_startup_recovery(tmp_path: Path) -> None:
    """Verify local-node-token (0600) stays synced on rotate, delete+recreate, missing file, and hash mismatch."""
    settings = make_test_settings(
        tmp_path,
        auth_mode="local",
        proxy_secret="",
        auto_bootstrap_local_node=True,
        local_node_id="local",
        dev_allow_testclient=True,
    )
    app = create_swarm_app(settings, enable_background_tasks=False)

    async with app.router.lifespan_context(app):
        tok_path = settings.local_node_token_path
        initial_tok = tok_path.read_text(encoding="utf-8").strip()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18770") as client:
            csrf = (await client.get("/api/v1/auth/session")).json()["csrf_token"]
            hdr = {"X-Matrix-CSRF": csrf, "Origin": "http://127.0.0.1:18770"}

            # 1. Rotate local node token -> disk file updated atomically with 0600
            rot = await client.post("/api/v1/nodes/local/rotate-token", headers=hdr)
            assert rot.status_code == 200
            rotated_tok = rot.json()["token"]
            assert rotated_tok != initial_tok
            assert tok_path.read_text(encoding="utf-8").strip() == rotated_tok
            assert stat.S_IMODE(os.stat(tok_path).st_mode) == 0o600

            # Old token rejected, rotated token accepted on /ingest/v1/metrics
            payload = make_metrics_payload(ts=int(time.time()), hostname="local")
            assert (
                await client.post("/ingest/v1/metrics", json=payload, headers={"Authorization": f"Bearer {initial_tok}"})
            ).status_code == 401
            assert (
                await client.post("/ingest/v1/metrics", json=payload, headers={"Authorization": f"Bearer {rotated_tok}"})
            ).status_code == 200

            # 2. Rebuild local node (DELETE + POST) -> disk file updated to newly created token (0600)
            assert (await client.delete("/api/v1/nodes/local", headers=hdr)).status_code == 200
            recreated = await client.post(
                "/api/v1/nodes",
                headers=hdr,
                json={"id": "local", "display_name": "Rebuilt Local", "role": "workstation", "os": "linux"},
            )
            assert recreated.status_code == 200
            rebuilt_tok = recreated.json()["token"]
            assert tok_path.read_text(encoding="utf-8").strip() == rebuilt_tok
            assert stat.S_IMODE(os.stat(tok_path).st_mode) == 0o600

    # 3. Corrupt disk token (mismatch with DB token_hash) -> init_db re-mints & syncs both DB and 0600 file
    tok_path.write_text("mx_corrupted_out_of_sync_token00\n", encoding="utf-8")
    db2 = await init_db(settings)
    try:
        healed_tok = tok_path.read_text(encoding="utf-8").strip()
        assert healed_tok.startswith("mx_") and healed_tok != "mx_corrupted_out_of_sync_token00"
        assert stat.S_IMODE(os.stat(tok_path).st_mode) == 0o600
        async with db2.execute("SELECT token_hash FROM nodes WHERE id = 'local'") as cur:
            row = await cur.fetchone()
        from matrix_swarm.hub.db import hash_token

        assert row is not None and row["token_hash"] == hash_token(healed_tok)
    finally:
        await db2.close()

    # 4. Delete disk token completely -> init_db recovers by minting & syncing DB + 0600 file
    tok_path.unlink()
    assert not tok_path.exists()
    db3 = await init_db(settings)
    try:
        assert tok_path.is_file()
        recovered_tok = tok_path.read_text(encoding="utf-8").strip()
        assert recovered_tok.startswith("mx_") and recovered_tok != healed_tok
        assert stat.S_IMODE(os.stat(tok_path).st_mode) == 0o600
        async with db3.execute("SELECT token_hash FROM nodes WHERE id = 'local'") as cur:
            row = await cur.fetchone()
        from matrix_swarm.hub.db import hash_token

        assert row is not None and row["token_hash"] == hash_token(recovered_tok)
    finally:
        await db3.close()


def test_event_loop_shutdown_while_rollback_in_flight_never_hangs(tmp_path: Path) -> None:
    """#32-1 & #35: asyncio.run shutdown while INSERT/ROLLBACK in flight awaits stop() Future cleanly (0 stderr, connection closed, surviving process acquires BEGIN IMMEDIATE write lock)."""
    import subprocess
    import sys

    db_file = tmp_path / "shutdown_rb.db"
    script = f"""
import asyncio, json, sqlite3, threading, time
from pathlib import Path
from matrix_swarm.hub.config import Settings
from matrix_swarm.hub.db import init_db, acquire_db_write_lock

KEPT_DBS = []

async def run_once(round_idx: int) -> None:
    cfg = Settings(data_dir=Path({str(tmp_path / "d")!r}), db_path=Path({str(db_file)!r}))
    db = await init_db(cfg)
    KEPT_DBS.append(db)
    insert_entered = threading.Event()

    def _slow_trace(sql: str) -> None:
        up = sql.strip().upper()
        if up.startswith("INSERT INTO NODES") and f"'n_cancel_{{round_idx}}'" in sql:
            insert_entered.set()
            time.sleep(0.15)
        elif up.startswith("ROLLBACK"):
            time.sleep(0.05)

    await db._execute(db._conn.set_trace_callback, _slow_trace)

    async def _cancelled_writer() -> None:
        async with acquire_db_write_lock(db):
            await db.execute(
                f"INSERT INTO nodes (id, slot_code, display_name, role, os, arch, token_hash, token_prefix, status, sort_order, created_at) "
                f"VALUES ('n_cancel_{{round_idx}}', 'NC{{round_idx}}', 'nc', 'workstation', 'linux', 'x86_64', 'h_{{round_idx}}', 'mx_c', 'unknown', 1, 1)"
            )

    t = asyncio.create_task(_cancelled_writer())
    while not insert_entered.wait(timeout=0.005):
        await asyncio.sleep(0.005)
    # Cancel writer while INSERT is mid-flight (150ms), let __aexit__ enqueue ROLLBACK, then return from asyncio.run!
    t.cancel("shutdown-cancel")
    await asyncio.sleep(0.01)

for r in range(3):
    asyncio.run(run_once(r))
    kept = KEPT_DBS[-1]
    assert getattr(kept, "_matrix_poisoned", False) is True
    assert kept._running is False
    assert kept._connection is None
    assert kept._tx.empty() is True
    assert not kept._thread.is_alive()

    # Surviving process still holds `kept` reference; a second connection MUST immediately acquire BEGIN IMMEDIATE!
    conn2 = sqlite3.connect(str({str(db_file)!r}), timeout=0.1, isolation_level=None)
    try:
        conn2.execute("BEGIN IMMEDIATE")
        dirty = conn2.execute("SELECT COUNT(*) FROM nodes WHERE id LIKE 'n_cancel_%'").fetchone()[0]
        assert dirty == 0, f"Dirty uncommitted row leaked: {{dirty}}"
        conn2.execute(
            f"INSERT INTO nodes (id, slot_code, display_name, role, os, arch, token_hash, token_prefix, status, sort_order, created_at) "
            f"VALUES ('n_ok_{{r}}', 'OK{{r}}', 'ok', 'workstation', 'linux', 'x86_64', 'hok_{{r}}', 'mx_o', 'online', 1, 1)"
        )
        conn2.execute("COMMIT")
    finally:
        conn2.close()

print(json.dumps({{"rounds": len(KEPT_DBS), "ok": True}}))
"""
    proc = subprocess.run(
        [sys.executable, "-W", "error::ResourceWarning", "-c", script],
        capture_output=True,
        text=True,
        timeout=8.0,
    )
    assert proc.returncode == 0, f"Shutdown failed: rc={proc.returncode} stdout={proc.stdout} stderr={proc.stderr}"
    assert proc.stderr.strip() == "", f"Unexpected worker-thread stderr during shutdown: {proc.stderr}"
    assert '"rounds": 3' in proc.stdout


@pytest.mark.asyncio
async def test_repeated_cancel_during_stop_future_preserves_cancel_semantics_and_holds_lock_until_closed(
    tmp_path: Path,
) -> None:
    """#35: Repeated cancellation while stop() Future drains must wait for stop completion before releasing lock and preserve original CancelledError."""
    import sqlite3
    import threading
    import time
    from matrix_swarm.hub.config import Settings
    from matrix_swarm.hub.db import acquire_db_write_lock, get_db_write_lock, init_db

    db_file = tmp_path / "repeat_cancel.db"
    cfg = Settings(data_dir=tmp_path / "d2", db_path=db_file)
    db = await init_db(cfg)
    lk = get_db_write_lock(db)
    insert_entered = threading.Event()

    def _slow_insert_trace(sql: str) -> None:
        if sql.strip().upper().startswith("INSERT INTO NODES") and "'n_rep'" in sql:
            insert_entered.set()
            time.sleep(0.16)

    await db._execute(db._conn.set_trace_callback, _slow_insert_trace)

    async def _writer() -> None:
        async with acquire_db_write_lock(db):
            await db.execute(
                "INSERT INTO nodes (id, slot_code, display_name, role, os, arch, token_hash, token_prefix, status, sort_order, created_at) "
                "VALUES ('n_rep', 'NR1', 'nr', 'workstation', 'linux', 'x86_64', 'h_rep', 'mx_r', 'unknown', 1, 1)"
            )

    writer_task = asyncio.create_task(_writer())
    while not insert_entered.wait(timeout=0.005):
        await asyncio.sleep(0.005)

    # First cancellation (triggers __aexit__ -> rollback_task)
    writer_task.cancel("primary-cancel-token")
    await asyncio.sleep(0.01)
    assert lk.locked() is True

    # Cancel rollback & fire repeated cancellations on writer_task while SQLite worker is still inside 160ms trace
    for other_t in asyncio.all_tasks():
        if other_t is not asyncio.current_task() and other_t is not writer_task:
            if "_unconditional_rollback" in repr(other_t.get_coro()):
                other_t.cancel("rollback-cancelled")
    await asyncio.sleep(0.01)
    writer_task.cancel("secondary-cancel-1")
    await asyncio.sleep(0.01)
    writer_task.cancel("secondary-cancel-2")
    # Lock MUST still be held while the 160ms SQLite trace + stop() Future are finishing!
    assert lk.locked() is True

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await writer_task

    assert "primary-cancel-token" in str(exc_info.value)
    assert lk.locked() is False
    assert getattr(db, "_matrix_poisoned", False) is True
    assert db._connection is None
    assert db._tx.empty() is True

    conn2 = sqlite3.connect(str(db_file), timeout=0.1, isolation_level=None)
    try:
        conn2.execute("BEGIN IMMEDIATE")
        assert conn2.execute("SELECT COUNT(*) FROM nodes WHERE id = 'n_rep'").fetchone()[0] == 0
        conn2.execute("COMMIT")
    finally:
        conn2.close()


def test_external_write_lock_exceeding_5s_drains_stop_future_completely_before_loop_close(
    tmp_path: Path,
) -> None:
    """#38: External BEGIN IMMEDIATE write lock held >5s (5.6s < busy_timeout=15s) warns at 5s and keeps shield-waiting stop() Future until closed."""
    import subprocess
    import sys

    db_file = tmp_path / "long_lock_rb.db"
    script = f"""
import asyncio, json, sqlite3, threading, time
from pathlib import Path
from matrix_swarm.hub.config import Settings
from matrix_swarm.hub.db import init_db, acquire_db_write_lock

KEPT_DBS = []
ext_locked = threading.Event()
hub_insert_started = threading.Event()
ext_released = threading.Event()

def _external_lock_holder() -> None:
    ext = sqlite3.connect(str({str(db_file)!r}), timeout=5.0, isolation_level=None)
    try:
        ext.execute("PRAGMA journal_mode=WAL;")
        ext.execute("BEGIN IMMEDIATE")
        ext_locked.set()
        hub_insert_started.wait(timeout=5.0)
        time.sleep(5.6)
        ext.execute("ROLLBACK")
    finally:
        ext.close()
        ext_released.set()

async def run_long_lock() -> None:
    cfg = Settings(data_dir=Path({str(tmp_path / "d_long")!r}), db_path=Path({str(db_file)!r}))
    db = await init_db(cfg)
    KEPT_DBS.append(db)

    def _trace(sql: str) -> None:
        if sql.strip().upper().startswith("INSERT INTO NODES") and "'n_long'" in sql:
            hub_insert_started.set()

    await db._execute(db._conn.set_trace_callback, _trace)

    holder_thr = threading.Thread(target=_external_lock_holder, daemon=True)
    holder_thr.start()
    while not ext_locked.wait(timeout=0.005):
        await asyncio.sleep(0.005)

    async def _blocked_writer() -> None:
        async with acquire_db_write_lock(db):
            await db.execute(
                "INSERT INTO nodes (id, slot_code, display_name, role, os, arch, token_hash, token_prefix, status, sort_order, created_at) "
                "VALUES ('n_long', 'NL1', 'nl', 'workstation', 'linux', 'x86_64', 'h_long', 'mx_l', 'unknown', 1, 1)"
            )

    t = asyncio.create_task(_blocked_writer())
    while not hub_insert_started.wait(timeout=0.005):
        await asyncio.sleep(0.005)
    t.cancel("cancel-under-long-external-lock")
    await asyncio.sleep(0.02)
    # Return from main coroutine while external lock still has ~5.58s remaining (>5s warning threshold)!

asyncio.run(run_long_lock())
assert ext_released.wait(timeout=1.0)
kept = KEPT_DBS[-1]
assert getattr(kept, "_matrix_poisoned", False) is True
assert getattr(kept, "_matrix_stop_warned", False) is True
assert kept._running is False
assert kept._connection is None
assert kept._tx.empty() is True
assert not kept._thread.is_alive()

conn2 = sqlite3.connect(str({str(db_file)!r}), timeout=0.1, isolation_level=None)
try:
    conn2.execute("BEGIN IMMEDIATE")
    dirty = conn2.execute("SELECT COUNT(*) FROM nodes WHERE id = 'n_long'").fetchone()[0]
    assert dirty == 0
    conn2.execute(
        "INSERT INTO nodes (id, slot_code, display_name, role, os, arch, token_hash, token_prefix, status, sort_order, created_at) "
        "VALUES ('n_after_long', 'NAL', 'nal', 'workstation', 'linux', 'x86_64', 'h_nal', 'mx_n', 'online', 1, 1)"
    )
    conn2.execute("COMMIT")
finally:
    conn2.close()

print(json.dumps({{"ok": True, "warned": True}}))
"""
    proc = subprocess.run(
        [sys.executable, "-W", "error::ResourceWarning", "-c", script],
        capture_output=True,
        text=True,
        timeout=18.0,
    )
    assert proc.returncode == 0, f"Long-lock shutdown failed: rc={proc.returncode} stdout={proc.stdout} stderr={proc.stderr}"
    assert proc.stderr.strip() == "", f"Unexpected stderr: {proc.stderr}"
    assert '"warned": true' in proc.stdout



