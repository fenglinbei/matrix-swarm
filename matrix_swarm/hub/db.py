from __future__ import annotations

import asyncio
import atexit
from contextlib import asynccontextmanager
import hashlib
import hmac
import inspect
import json
import logging
import os
import platform
import secrets
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator
import aiosqlite

from .config import Settings

SEED_NODES: list[dict[str, object]] = []

SEED_RULES: list[dict[str, object]] = [
    {
        "id": "rule_disk_pct",
        "metric": "disk_pct",
        "scope_node_id": None,
        "warn_enter": 80.0,
        "warn_exit": 75.0,
        "crit_enter": 90.0,
        "crit_exit": 85.0,
        "duration_sec": 0,
        "cooldown_sec": 600,
        "enabled": 1,
    },
    {
        "id": "rule_gpu_temp_c",
        "metric": "gpu_temp_c",
        "scope_node_id": None,
        "warn_enter": 85.0,
        "warn_exit": 80.0,
        "crit_enter": 92.0,
        "crit_exit": 87.0,
        "duration_sec": 0,
        "cooldown_sec": 600,
        "enabled": 1,
    },
    {
        "id": "rule_cpu_temp_c",
        "metric": "cpu_temp_c",
        "scope_node_id": None,
        "warn_enter": 88.0,
        "warn_exit": 83.0,
        "crit_enter": 95.0,
        "crit_exit": 90.0,
        "duration_sec": 0,
        "cooldown_sec": 600,
        "enabled": 1,
    },
    {
        "id": "rule_battery_low",
        "metric": "battery_low",
        "scope_node_id": None,
        "warn_enter": 20.0,
        "warn_exit": 25.0,
        "crit_enter": 10.0,
        "crit_exit": 15.0,
        "duration_sec": 0,
        "cooldown_sec": 600,
        "enabled": 1,
    },
    {
        "id": "rule_offline",
        "metric": "offline",
        "scope_node_id": None,
        "warn_enter": None,
        "warn_exit": None,
        "crit_enter": 30.0,
        "crit_exit": 0.0,
        "duration_sec": 0,
        "cooldown_sec": 600,
        "enabled": 1,
    },
]


def generate_node_token() -> tuple[str, str, str]:
    """Generate a new mx_<32hex> token and return (plaintext, sha256_hash, prefix)."""
    token = f"mx_{secrets.token_hex(16)}"
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    token_prefix = token[:7]
    return token, token_hash, token_prefix


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def apply_pragmas(db: aiosqlite.Connection) -> None:
    """Apply SQLite performance, WAL, busy_timeout, and size-cap PRAGMAs."""
    await db.execute("PRAGMA busy_timeout=15000;")
    await db.execute("PRAGMA journal_mode=WAL;")
    await db.execute("PRAGMA synchronous=NORMAL;")
    await db.execute("PRAGMA auto_vacuum=INCREMENTAL;")
    await db.execute("PRAGMA temp_store=MEMORY;")
    await db.execute("PRAGMA cache_size=-8000;")
    await db.execute("PRAGMA foreign_keys=ON;")


class ReentrantAsyncLock:
    """同一 asyncio.Task 内可安全重入的异步互斥锁，统一串行化跨模块共享 SQLite 连接写入，并在最外层异常退出时自动回滚未提交事务。"""

    def __init__(self, db: aiosqlite.Connection | None = None) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[object] | None = None
        self._depth = 0
        self._db: aiosqlite.Connection | None = db

    def locked(self) -> bool:
        return self._lock.locked()

    async def acquire(self) -> bool:
        cur = asyncio.current_task()
        if cur is not None and self._owner is cur:
            self._depth += 1
            return True
        await self._lock.acquire()
        self._owner = cur
        self._depth = 1
        return True

    def release(self) -> None:
        if self._depth > 1:
            self._depth -= 1
            return
        self._depth = 0
        self._owner = None
        self._lock.release()

    async def __aenter__(self) -> ReentrantAsyncLock:
        await self.acquire()
        return self

    @staticmethod
    async def _unconditional_rollback(db: aiosqlite.Connection) -> None:
        """Unconditionally enqueue a ROLLBACK onto aiosqlite's FIFO worker queue and await completion."""
        try:
            async with db.execute("ROLLBACK"):
                pass
        except Exception as rb_exc:
            if "no transaction is active" in str(rb_exc).lower():
                return
            raise

    @staticmethod
    async def _stop_and_drain_poisoned_db(
        db: aiosqlite.Connection,
        *,
        warn_after_sec: float = 5.0,
    ) -> asyncio.CancelledError | None:
        """Stop a poisoned aiosqlite connection and shield-await its stop Future until closed while the event loop is still open."""
        logger = logging.getLogger(__name__)
        captured_cancel: asyncio.CancelledError | None = None
        thr = getattr(db, "_thread", None)
        thread_already_dead = isinstance(thr, threading.Thread) and not thr.is_alive()

        close_awaitable: Any = None
        if not thread_already_dead:
            stop_fn = getattr(db, "stop", None)
            if callable(stop_fn):
                try:
                    close_awaitable = stop_fn()
                except BaseException:
                    close_awaitable = None
            else:
                close_fn = getattr(db, "close", None)
                if callable(close_fn):
                    try:
                        close_awaitable = close_fn()
                    except BaseException:
                        close_awaitable = None

        started = time.monotonic()
        warn_threshold = max(0.2, float(warn_after_sec))
        warned = False

        def _record_slow_drain_warning() -> None:
            nonlocal warned
            if warned:
                return
            warned = True
            try:
                setattr(db, "_matrix_stop_warned", True)
            except Exception:
                pass
            elapsed = time.monotonic() - started
            msg = (
                "SQLite poisoned connection stop() still draining after %.2fs "
                "(busy_timeout=15000ms); continuing to shield-wait until closed"
            )
            if logger.hasHandlers():
                logger.warning(msg, elapsed)
            else:
                logger.debug(msg, elapsed)

        if close_awaitable is not None and (
            asyncio.isfuture(close_awaitable) or inspect.isawaitable(close_awaitable)
        ):
            stop_fut = asyncio.ensure_future(close_awaitable)
            while not stop_fut.done():
                if not warned:
                    rem_warn = (started + warn_threshold) - time.monotonic()
                    if rem_warn <= 0:
                        _record_slow_drain_warning()
                        continue
                    wait_slice = rem_warn
                else:
                    wait_slice = 0.5
                try:
                    await asyncio.wait_for(asyncio.shield(stop_fut), timeout=wait_slice)
                    break
                except asyncio.TimeoutError:
                    if not warned and (time.monotonic() - started) >= warn_threshold:
                        _record_slow_drain_warning()
                    if isinstance(thr, threading.Thread) and not thr.is_alive():
                        await asyncio.sleep(0)
                        if not stop_fut.done():
                            break
                except asyncio.CancelledError as cancel_exc:
                    if captured_cancel is None:
                        captured_cancel = cancel_exc
                    if stop_fut.done():
                        break
                except BaseException:
                    break

        if isinstance(thr, threading.Thread) and thr.is_alive() and thr is not threading.current_thread():
            join_fut = asyncio.ensure_future(asyncio.to_thread(thr.join))
            while not join_fut.done():
                if not warned:
                    rem_warn = (started + warn_threshold) - time.monotonic()
                    if rem_warn <= 0:
                        _record_slow_drain_warning()
                        continue
                    wait_slice = rem_warn
                else:
                    wait_slice = 0.5
                try:
                    await asyncio.wait_for(asyncio.shield(join_fut), timeout=wait_slice)
                    break
                except asyncio.TimeoutError:
                    if not warned and (time.monotonic() - started) >= warn_threshold:
                        _record_slow_drain_warning()
                except asyncio.CancelledError as cancel_exc:
                    if captured_cancel is None:
                        captured_cancel = cancel_exc
                    if join_fut.done():
                        break
                except BaseException:
                    break
        return captured_cancel

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is not None and self._depth == 1 and self._db is not None:
            db = self._db
            rollback_task = asyncio.ensure_future(self._unconditional_rollback(db))
            pending_cancel: asyncio.CancelledError | None = None
            rollback_failed: BaseException | None = None
            try:
                while not rollback_task.done():
                    try:
                        await asyncio.shield(rollback_task)
                        break
                    except asyncio.CancelledError as cancel_exc:
                        # Keep holding the write lock until the queued ROLLBACK finishes
                        # on the SQLite worker thread unless rollback_task itself was cancelled
                        # (e.g. asyncio.run _cancel_all_tasks loop shutdown).
                        if pending_cancel is None:
                            pending_cancel = cancel_exc
                        if rollback_task.done():
                            break
                    except BaseException as rb_exc:
                        rollback_failed = rb_exc
                        break
                if rollback_task.cancelled():
                    rollback_failed = asyncio.CancelledError("rollback_task cancelled during loop shutdown")
                elif rollback_task.done():
                    rb_err = rollback_task.exception()
                    if rb_err is not None:
                        rollback_failed = rb_err
                if rollback_failed is not None:
                    # Isolate broken/unrecoverable connection and drain its stop() Future
                    # BEFORE releasing self._lock or letting the event loop close.
                    try:
                        setattr(db, "_matrix_poisoned", True)
                    except Exception:
                        pass
                    stop_cancel = await self._stop_and_drain_poisoned_db(db)
                    if pending_cancel is None and stop_cancel is not None:
                        pending_cancel = stop_cancel
            finally:
                self.release()
            if isinstance(exc, asyncio.CancelledError):
                # Return None so Python's `async with` re-raises the original CancelledError instance/args/traceback.
                return
            if pending_cancel is not None:
                raise pending_cancel
            return
        self.release()


def get_db_write_lock(db: aiosqlite.Connection) -> ReentrantAsyncLock:
    lk = getattr(db, "_matrix_swarm_write_lock", None)
    if isinstance(lk, ReentrantAsyncLock):
        if lk._db is None:
            lk._db = db
        return lk
    created = ReentrantAsyncLock(db)
    setattr(db, "_matrix_swarm_write_lock", created)
    return created


@asynccontextmanager
async def acquire_db_write_lock(db: aiosqlite.Connection) -> AsyncIterator[None]:
    lk = get_db_write_lock(db)
    async with lk:
        yield


def write_local_node_token_file(settings: Settings, token: str) -> None:
    """Atomically write <data_dir>/local-node-token with strict 0o600 permissions."""
    raw_db_str = str(settings.db_path).strip()
    is_mem_cfg = raw_db_str == ":memory:" or "mode=memory" in raw_db_str
    local_token_path = settings.local_node_token_path
    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = local_token_path.with_name(
            f".{local_token_path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
        )
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(token.strip() + "\n")
        finally:
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        os.replace(str(tmp_path), str(local_token_path))
        try:
            os.chmod(local_token_path, 0o600)
        except OSError:
            pass
    except OSError:
        if not is_mem_cfg:
            raise


def _detect_local_os() -> str:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        return "macos"
    if sys_name == "windows":
        return "windows"
    return "linux"


def _detect_local_arch() -> str:
    mach = platform.machine().lower()
    if mach in ("arm64", "aarch64"):
        return "arm64"
    return "x86_64"


def get_read_db(db: aiosqlite.Connection) -> aiosqlite.Connection:
    lk = getattr(db, "_matrix_swarm_write_lock", None)
    cur_task = asyncio.current_task()
    if isinstance(lk, ReentrantAsyncLock) and cur_task is not None and lk._owner is cur_task:
        return db
    box = getattr(db, "_matrix_read_snapshot_box", None)
    if isinstance(box, ReadSnapshotBox) and box.refs > 0:
        return box.conn
    return db


class ReadSnapshotBox:
    """引用计数只读内存快照容器：确保跨提交并发多语句 GET 在最后一个读者退出前绝不提前关闭连接。"""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn
        self.refs = 1
        self._closed = False

    def retain(self) -> aiosqlite.Connection:
        self.refs += 1
        return self.conn

    async def release(self) -> None:
        self.refs -= 1
        if self.refs <= 0 and not self._closed:
            self._closed = True
            try:
                await self.conn.close()
            except Exception:
                pass


@asynccontextmanager
async def read_db_scope(db: aiosqlite.Connection) -> AsyncIterator[aiosqlite.Connection]:
    lk = getattr(db, "_matrix_swarm_write_lock", None)
    cur_task = asyncio.current_task()
    is_owner = isinstance(lk, ReentrantAsyncLock) and cur_task is not None and lk._owner is cur_task
    box = None if is_owner else getattr(db, "_matrix_read_snapshot_box", None)
    if isinstance(box, ReadSnapshotBox) and box.refs > 0 and not box._closed:
        snap_conn = box.retain()
        try:
            yield snap_conn
        finally:
            await box.release()
    else:
        yield db


def _install_pure_memory_isolation_guards(db: aiosqlite.Connection) -> None:
    """为纯 :memory: 共享连接安装全入口写锁串行化与引用计数只读快照路由（覆盖所有跨模块读写入口）。"""
    if getattr(db, "_matrix_mem_guarded", False):
        return
    setattr(db, "_matrix_mem_guarded", True)
    lk = get_db_write_lock(db)
    orig_exec = db.execute
    orig_execmany = db.executemany
    orig_commit = db.commit

    _READ_VERBS = ("SELECT", "WITH", "EXPLAIN")
    _WRITE_VERBS = ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER", "DROP")

    def _is_owner() -> bool:
        ct = asyncio.current_task()
        return ct is not None and lk._owner is ct

    def _guarded_execute(sql: str, parameters: object = None) -> object:
        eff_params = () if parameters is None else parameters
        stripped = sql.lstrip()
        verb = stripped.split(None, 1)[0].upper() if stripped else ""
        if not _is_owner():
            box = getattr(db, "_matrix_read_snapshot_box", None)
            if verb in _READ_VERBS and isinstance(box, ReadSnapshotBox) and box.refs > 0 and not box._closed:
                snap_conn = box.retain()

                class _SnapCursorCtx:
                    def __init__(self) -> None:
                        self._ctx: Any = None
                        self._released = False

                    async def _release_once(self) -> None:
                        if not self._released:
                            self._released = True
                            await box.release()

                    def __await__(self) -> Any:
                        async def _run() -> Any:
                            try:
                                cur = await snap_conn.execute(sql, eff_params)  # type: ignore[arg-type]
                            except BaseException:
                                await self._release_once()
                                raise
                            orig_cur_close = cur.close

                            async def _wrapped_cur_close() -> None:
                                try:
                                    await orig_cur_close()
                                finally:
                                    await self._release_once()

                            cur.close = _wrapped_cur_close  # type: ignore[method-assign]
                            return cur

                        return _run().__await__()

                    async def __aenter__(self) -> Any:
                        self._ctx = snap_conn.execute(sql, eff_params)  # type: ignore[arg-type]
                        try:
                            return await self._ctx.__aenter__()
                        except BaseException:
                            await self._release_once()
                            raise

                    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> Any:
                        try:
                            return await self._ctx.__aexit__(exc_type, exc, tb)
                        finally:
                            await self._release_once()

                return _SnapCursorCtx()

            if verb in _WRITE_VERBS:
                class _LockedWriteCtx:
                    def __init__(self) -> None:
                        self._ctx: Any = None
                        self._held = False

                    def __await__(self) -> Any:
                        async def _run() -> Any:
                            async with lk:
                                return await orig_exec(sql, eff_params)  # type: ignore[arg-type]

                        return _run().__await__()

                    async def __aenter__(self) -> Any:
                        await lk.acquire()
                        self._held = True
                        try:
                            self._ctx = orig_exec(sql, eff_params)  # type: ignore[arg-type]
                            return await self._ctx.__aenter__()
                        except BaseException:
                            self._held = False
                            lk.release()
                            raise

                    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> Any:
                        try:
                            return await self._ctx.__aexit__(exc_type, exc, tb)
                        finally:
                            if self._held:
                                self._held = False
                                lk.release()

                return _LockedWriteCtx()

        return orig_exec(sql, eff_params)  # type: ignore[arg-type]

    async def _guarded_executemany(sql: str, parameters: object) -> Any:
        if not _is_owner():
            async with lk:
                return await orig_execmany(sql, parameters)  # type: ignore[arg-type]
        return await orig_execmany(sql, parameters)  # type: ignore[arg-type]

    async def _guarded_commit() -> None:
        if not _is_owner():
            async with lk:
                await orig_commit()
                return
        await orig_commit()

    db.execute = _guarded_execute  # type: ignore[method-assign]
    db.executemany = _guarded_executemany  # type: ignore[method-assign]
    db.commit = _guarded_commit  # type: ignore[method-assign]


def _cleanup_ephemeral_sqlite_files(base_path: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(f"{base_path}{suffix}")
        except OSError:
            pass


def _normalize_sqlite_connect_target(raw_target: Path | str) -> tuple[str, bool, str | None]:
    raw_str = str(raw_target).strip()
    if raw_str == ":memory:" or "mode=memory" in raw_str:
        candidates: list[str] = []
        if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK):
            candidates.append("/dev/shm")
        try:
            tmp_dir = tempfile.gettempdir()
        except OSError:
            tmp_dir = ""
        if tmp_dir and tmp_dir not in candidates:
            candidates.append(tmp_dir)
        for root_dir in candidates:
            eph_path = os.path.join(root_dir, f"matrix_mem_{os.getpid()}_{secrets.token_hex(8)}.db")
            try:
                fd = os.open(eph_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                os.close(fd)
                atexit.register(_cleanup_ephemeral_sqlite_files, eph_path)
                return eph_path, False, eph_path
            except OSError:
                continue
        return ":memory:", False, None
    if raw_str.startswith("file:"):
        return raw_str, True, None
    return raw_str, False, None


def _attach_ephemeral_close_cleanup(db: aiosqlite.Connection, eph_path: str | None) -> None:
    if not eph_path:
        return
    orig_close = db.close

    async def _close_and_unlink() -> None:
        try:
            await orig_close()
        finally:
            _cleanup_ephemeral_sqlite_files(eph_path)

    db.close = _close_and_unlink  # type: ignore[method-assign]


async def open_db(db_path: Path | str) -> aiosqlite.Connection:
    target, is_uri, eph_path = _normalize_sqlite_connect_target(db_path)
    db = await aiosqlite.connect(target, uri=is_uri)
    db.row_factory = aiosqlite.Row
    setattr(db, "_matrix_connect_target", (target, is_uri))
    get_db_write_lock(db)
    _attach_ephemeral_close_cleanup(db, eph_path)
    await apply_pragmas(db)
    if target == ":memory:":
        _install_pure_memory_isolation_guards(db)
    return db


async def init_db(settings: Settings) -> aiosqlite.Connection:
    """Initialize SQLite schema, PRAGMAs, and one-time node/rule seeds."""
    raw_db_str = str(settings.db_path).strip()
    is_mem_cfg = raw_db_str == ":memory:" or "mode=memory" in raw_db_str
    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        if not is_mem_cfg:
            raise
    target, is_uri, eph_path = _normalize_sqlite_connect_target(settings.db_path)
    db = await aiosqlite.connect(target, uri=is_uri)
    db.row_factory = aiosqlite.Row
    setattr(db, "_matrix_connect_target", (target, is_uri))
    get_db_write_lock(db)
    _attach_ephemeral_close_cleanup(db, eph_path)

    # auto_vacuum=INCREMENTAL must be configured before schema creation on new DB
    await db.execute("PRAGMA auto_vacuum=INCREMENTAL;")
    await apply_pragmas(db)

    await db.executescript(
        """
        CREATE TABLE IF NOT EXISTS nodes (
            id TEXT PRIMARY KEY,
            slot_code TEXT NOT NULL,
            display_name TEXT NOT NULL,
            role TEXT NOT NULL,
            os TEXT NOT NULL,
            arch TEXT NOT NULL,
            hostname TEXT,
            ip TEXT,
            agent_version TEXT,
            token_hash TEXT NOT NULL UNIQUE,
            token_prefix TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'unknown',
            last_seen_at INTEGER,
            last_event TEXT,
            last_event_at INTEGER,
            sleep_alert_hours REAL,
            latest_payload_json TEXT,
            sort_order INTEGER NOT NULL DEFAULT 100,
            created_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS metrics_raw (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
            ts INTEGER NOT NULL,
            cpu_pct REAL NOT NULL,
            load_1 REAL NOT NULL DEFAULT 0,
            mem_used_bytes INTEGER NOT NULL DEFAULT 0,
            mem_cached_bytes INTEGER NOT NULL DEFAULT 0,
            mem_total_bytes INTEGER NOT NULL DEFAULT 0,
            swap_used_bytes INTEGER NOT NULL DEFAULT 0,
            net_rx_bps REAL NOT NULL DEFAULT 0,
            net_tx_bps REAL NOT NULL DEFAULT 0,
            cpu_temp_c REAL,
            power_w REAL,
            battery_pct REAL,
            battery_charging INTEGER,
            gpus_json TEXT,
            disks_json TEXT,
            sensors_json TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_metrics_raw_node_ts ON metrics_raw(node_id, ts);
        CREATE INDEX IF NOT EXISTS idx_metrics_raw_ts ON metrics_raw(ts);

        CREATE TABLE IF NOT EXISTS metrics_1m (
            node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
            ts INTEGER NOT NULL,
            cpu_avg REAL NOT NULL,
            cpu_min REAL NOT NULL,
            cpu_max REAL NOT NULL,
            load_1_avg REAL NOT NULL DEFAULT 0,
            mem_used_avg INTEGER NOT NULL DEFAULT 0,
            mem_cached_avg INTEGER NOT NULL DEFAULT 0,
            mem_total INTEGER NOT NULL DEFAULT 0,
            swap_used_avg INTEGER NOT NULL DEFAULT 0,
            net_rx_avg REAL NOT NULL DEFAULT 0,
            net_tx_avg REAL NOT NULL DEFAULT 0,
            cpu_temp_avg REAL,
            power_w_avg REAL,
            battery_pct_avg REAL,
            battery_charging INTEGER,
            gpus_json TEXT,
            disks_json TEXT,
            PRIMARY KEY (node_id, ts)
        );

        CREATE INDEX IF NOT EXISTS idx_metrics_1m_ts ON metrics_1m(ts);

        CREATE TABLE IF NOT EXISTS node_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
            status TEXT NOT NULL,
            event TEXT,
            reason TEXT,
            ts INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_node_events_node_ts ON node_events(node_id, ts);

        CREATE TABLE IF NOT EXISTS alert_rules (
            id TEXT PRIMARY KEY,
            metric TEXT NOT NULL,
            scope_node_id TEXT,
            warn_enter REAL,
            warn_exit REAL,
            crit_enter REAL,
            crit_exit REAL,
            duration_sec INTEGER NOT NULL DEFAULT 0,
            cooldown_sec INTEGER NOT NULL DEFAULT 600,
            enabled INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS alert_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
            rule_id TEXT NOT NULL,
            metric TEXT NOT NULL,
            severity TEXT NOT NULL,
            status TEXT NOT NULL,
            message TEXT NOT NULL,
            current_value REAL,
            threshold_value REAL,
            started_at INTEGER NOT NULL,
            resolved_at INTEGER,
            acked_at INTEGER,
            silenced_until INTEGER,
            last_notified_at INTEGER
        );

        CREATE INDEX IF NOT EXISTS idx_alert_events_status ON alert_events(status, started_at);
        CREATE INDEX IF NOT EXISTS idx_alert_events_node ON alert_events(node_id, started_at);

        CREATE TABLE IF NOT EXISTS webhooks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            preset TEXT NOT NULL DEFAULT 'generic',
            url TEXT NOT NULL,
            method TEXT NOT NULL DEFAULT 'POST',
            headers_json TEXT NOT NULL DEFAULT '{}',
            body_template TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            notify_on_recovery INTEGER NOT NULL DEFAULT 1,
            last_status INTEGER,
            last_latency_ms INTEGER,
            created_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS runs (
            run_key TEXT PRIMARY KEY,
            node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
            project TEXT NOT NULL DEFAULT '',
            series TEXT NOT NULL DEFAULT '',
            run_id TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'running',
            step INTEGER NOT NULL DEFAULT 0,
            total_steps INTEGER,
            epoch REAL,
            summary_json TEXT NOT NULL DEFAULT '{}',
            config_json TEXT NOT NULL DEFAULT '{}',
            pid INTEGER,
            command TEXT,
            cwd TEXT,
            log_path TEXT,
            has_logs INTEGER NOT NULL DEFAULT 0,
            has_metrics INTEGER NOT NULL DEFAULT 0,
            started_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_runs_node_status ON runs(node_id, status);

        CREATE TABLE IF NOT EXISTS run_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_key TEXT NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE,
            step INTEGER NOT NULL DEFAULT 0,
            epoch REAL,
            ts INTEGER NOT NULL,
            metrics_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE INDEX IF NOT EXISTS idx_run_metrics_key_ts ON run_metrics(run_key, ts);

        CREATE TABLE IF NOT EXISTS run_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_key TEXT NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE,
            ts INTEGER NOT NULL,
            stream TEXT NOT NULL DEFAULT 'stdout',
            line TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_run_logs_key_id ON run_logs(run_key, id);

        CREATE TABLE IF NOT EXISTS agent_commands (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_type TEXT NOT NULL,
            node_id TEXT,
            action TEXT NOT NULL,
            params_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending',
            actor_email TEXT NOT NULL,
            result_json TEXT,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            finished_at INTEGER,
            expires_at INTEGER
        );

        CREATE INDEX IF NOT EXISTS idx_agent_commands_node_status_exp ON agent_commands(node_id, status, expires_at);
        CREATE INDEX IF NOT EXISTS idx_agent_commands_created ON agent_commands(created_at);

        CREATE TABLE IF NOT EXISTS resource_leases (
            lease_id TEXT PRIMARY KEY,
            resource_key TEXT NOT NULL,
            target_node TEXT NOT NULL,
            caller_node TEXT NOT NULL,
            holder TEXT NOT NULL,
            agent_kind TEXT NOT NULL DEFAULT 'cli',
            project TEXT NOT NULL DEFAULT '',
            task TEXT NOT NULL DEFAULT '',
            pid INTEGER,
            status TEXT NOT NULL DEFAULT 'active',
            ttl_sec INTEGER NOT NULL DEFAULT 1800,
            acquired_at INTEGER NOT NULL,
            heartbeat_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            released_at INTEGER,
            meta_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE INDEX IF NOT EXISTS idx_resource_leases_active ON resource_leases(resource_key, status, expires_at);
        CREATE INDEX IF NOT EXISTS idx_resource_leases_target ON resource_leases(target_node, status);

        CREATE TABLE IF NOT EXISTS lease_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lease_id TEXT NOT NULL,
            resource_key TEXT NOT NULL,
            action TEXT NOT NULL,
            actor TEXT NOT NULL,
            detail_json TEXT NOT NULL DEFAULT '{}',
            ts INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_lease_events_lease_ts ON lease_events(lease_id, ts);

        CREATE TABLE IF NOT EXISTS proxy_quotas (
            node_id TEXT PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE,
            label TEXT NOT NULL DEFAULT '',
            provider TEXT NOT NULL DEFAULT '',
            monthly_quota_bytes INTEGER NOT NULL,
            billing_mode TEXT NOT NULL DEFAULT 'bidirectional',
            reset_day INTEGER NOT NULL DEFAULT 1,
            cycle_start_date TEXT NOT NULL DEFAULT '',
            warn_pct REAL NOT NULL DEFAULT 80.0,
            crit_pct REAL NOT NULL DEFAULT 90.0,
            enabled INTEGER NOT NULL DEFAULT 1,
            updated_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS proxy_traffic_snapshots (
            node_id TEXT PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE,
            interface_name TEXT NOT NULL DEFAULT '',
            reported_at INTEGER NOT NULL,
            vnstat_updated_at INTEGER,
            total_rx_bytes INTEGER NOT NULL DEFAULT 0,
            total_tx_bytes INTEGER NOT NULL DEFAULT 0,
            daily_json TEXT NOT NULL DEFAULT '[]',
            clients_daily_json TEXT NOT NULL DEFAULT '{}',
            xray_meta_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS proxy_subscriptions_cache (
            sub_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'standby',
            provider TEXT NOT NULL DEFAULT '',
            host_masked TEXT NOT NULL DEFAULT '',
            upload_bytes INTEGER NOT NULL DEFAULT 0,
            download_bytes INTEGER NOT NULL DEFAULT 0,
            total_bytes INTEGER NOT NULL DEFAULT 0,
            expire_ts INTEGER,
            reset_day INTEGER,
            warn_pct REAL NOT NULL DEFAULT 80.0,
            crit_pct REAL NOT NULL DEFAULT 90.0,
            ok INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            fetched_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS swarms (
            swarm_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            project TEXT NOT NULL,
            repo_root TEXT NOT NULL DEFAULT '',
            home_node TEXT NOT NULL,
            base_branch TEXT NOT NULL DEFAULT '',
            base_commit TEXT NOT NULL DEFAULT '',
            merge_policy TEXT NOT NULL DEFAULT 'coordinator',
            model_routing TEXT NOT NULL DEFAULT 'hetero-review',
            status TEXT NOT NULL DEFAULT 'active',
            head_seq INTEGER NOT NULL DEFAULT 0,
            compact_seq INTEGER NOT NULL DEFAULT 0,
            coordinator_epoch INTEGER NOT NULL DEFAULT 1,
            last_activity_at INTEGER NOT NULL,
            last_stall_seq INTEGER NOT NULL DEFAULT 0,
            created_by TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            closed_at INTEGER
        );

        CREATE INDEX IF NOT EXISTS idx_swarms_status_updated ON swarms(status, last_activity_at DESC);

        CREATE TABLE IF NOT EXISTS swarm_node_models (
            node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
            provider TEXT NOT NULL,
            family TEXT NOT NULL,
            driver TEXT NOT NULL,
            default_model TEXT NOT NULL DEFAULT '',
            models_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'available',
            quota_note TEXT,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (node_id, provider, driver)
        );

        CREATE TABLE IF NOT EXISTS swarm_channels (
            swarm_id TEXT NOT NULL REFERENCES swarms(swarm_id) ON DELETE CASCADE,
            channel TEXT NOT NULL,
            topic TEXT NOT NULL DEFAULT '',
            archived INTEGER NOT NULL DEFAULT 0,
            created_by TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY (swarm_id, channel)
        );

        CREATE TABLE IF NOT EXISTS swarm_members (
            swarm_id TEXT NOT NULL REFERENCES swarms(swarm_id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            node_id TEXT NOT NULL,
            agent_kind TEXT NOT NULL,
            driver TEXT NOT NULL DEFAULT 'attach',
            provider_model TEXT NOT NULL DEFAULT '',
            model_family TEXT NOT NULL DEFAULT 'other',
            role TEXT NOT NULL DEFAULT 'author',
            workspace_mode TEXT NOT NULL DEFAULT 'inherit',
            worktree_path TEXT,
            branch_name TEXT,
            base_commit TEXT,
            head_commit TEXT,
            merged_commit TEXT,
            owned_paths_json TEXT NOT NULL DEFAULT '[]',
            channels_json TEXT NOT NULL DEFAULT '["main"]',
            lease_ids_json TEXT NOT NULL DEFAULT '[]',
            driver_session_id TEXT,
            state TEXT NOT NULL DEFAULT 'waiting',
            block_reason TEXT,
            last_seen_seq INTEGER NOT NULL DEFAULT 0,
            heartbeat_at INTEGER NOT NULL,
            diff_stat_json TEXT,
            diff_patch TEXT,
            diff_out_of_scope_json TEXT,
            log_tail_json TEXT,
            active_task_id TEXT,
            task_epoch INTEGER NOT NULL DEFAULT 0,
            added_by TEXT NOT NULL DEFAULT 'coordinator',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (swarm_id, name)
        );

        CREATE INDEX IF NOT EXISTS idx_swarm_members_node_state ON swarm_members(node_id, state);

        CREATE TABLE IF NOT EXISTS swarm_messages (
            swarm_id TEXT NOT NULL REFERENCES swarms(swarm_id) ON DELETE CASCADE,
            seq INTEGER NOT NULL,
            channel TEXT NOT NULL DEFAULT 'main',
            author TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'post',
            tag TEXT,
            mentions_json TEXT NOT NULL DEFAULT '[]',
            refs_json TEXT NOT NULL DEFAULT '[]',
            body TEXT NOT NULL,
            meta_json TEXT NOT NULL DEFAULT '{}',
            created_at INTEGER NOT NULL,
            PRIMARY KEY (swarm_id, seq)
        );

        CREATE INDEX IF NOT EXISTS idx_swarm_messages_channel_seq ON swarm_messages(swarm_id, channel, seq);

        CREATE TABLE IF NOT EXISTS swarm_tasks (
            task_id TEXT PRIMARY KEY,
            swarm_id TEXT NOT NULL REFERENCES swarms(swarm_id) ON DELETE CASCADE,
            target_node TEXT NOT NULL,
            member_name TEXT NOT NULL,
            action TEXT NOT NULL,
            params_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'queued',
            task_seq INTEGER NOT NULL DEFAULT 0,
            result_json TEXT,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            finished_at INTEGER,
            expires_at INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_swarm_tasks_node_status ON swarm_tasks(target_node, status, created_at);

        CREATE TABLE IF NOT EXISTS swarm_daemon_heartbeats (
            node_id TEXT PRIMARY KEY,
            last_poll_at INTEGER NOT NULL,
            paseo_ready INTEGER NOT NULL DEFAULT 0,
            local_repos_json TEXT NOT NULL DEFAULT '[]',
            version TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS ai_quota_accounts (
            account_id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            family TEXT NOT NULL DEFAULT 'other',
            label TEXT NOT NULL,
            plan TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'ready',
            effective_remaining_pct REAL,
            nearest_reset_at INTEGER,
            windows_json TEXT NOT NULL DEFAULT '[]',
            balances_json TEXT NOT NULL DEFAULT '[]',
            daily_json TEXT NOT NULL DEFAULT '[]',
            lifetime_tokens INTEGER,
            default_enabled INTEGER NOT NULL DEFAULT 1,
            source TEXT NOT NULL DEFAULT '',
            checked_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_ai_quota_accounts_provider ON ai_quota_accounts(provider, state);

        CREATE TABLE IF NOT EXISTS ai_quota_node_bindings (
            node_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            account_id TEXT NOT NULL REFERENCES ai_quota_accounts(account_id) ON DELETE CASCADE,
            paseo_ready INTEGER NOT NULL DEFAULT 0,
            cli_ready INTEGER NOT NULL DEFAULT 1,
            node_state TEXT NOT NULL DEFAULT 'ready',
            note TEXT,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (node_id, provider)
        );

        CREATE INDEX IF NOT EXISTS idx_ai_quota_bindings_account ON ai_quota_node_bindings(account_id);
        """
    )

    # 在线平滑迁移：为旧库自动补齐 compact_seq、coordinator_epoch 以及席位级任务递增代际归属列 (active_task_id / task_epoch / task_seq)
    async with db.execute("PRAGMA table_info(swarms)") as cur:
        swarm_cols = {str(r["name"]) for r in await cur.fetchall()}
    if "compact_seq" not in swarm_cols:
        await db.execute("ALTER TABLE swarms ADD COLUMN compact_seq INTEGER NOT NULL DEFAULT 0")
    if "coordinator_epoch" not in swarm_cols:
        await db.execute("ALTER TABLE swarms ADD COLUMN coordinator_epoch INTEGER NOT NULL DEFAULT 1")

    async with db.execute("PRAGMA table_info(swarm_members)") as cur:
        member_cols = {str(r["name"]) for r in await cur.fetchall()}
    if "active_task_id" not in member_cols:
        await db.execute("ALTER TABLE swarm_members ADD COLUMN active_task_id TEXT")
    if "task_epoch" not in member_cols:
        await db.execute("ALTER TABLE swarm_members ADD COLUMN task_epoch INTEGER NOT NULL DEFAULT 0")

    async with db.execute("PRAGMA table_info(swarm_tasks)") as cur:
        task_cols = {str(r["name"]) for r in await cur.fetchall()}
    if "task_seq" not in task_cols:
        await db.execute("ALTER TABLE swarm_tasks ADD COLUMN task_seq INTEGER NOT NULL DEFAULT 0")

    # 在线热迁移回填：对旧库尚未分配 task_seq 或存在在途任务的席位，按全历史入库 rowid 确定唯一最新有效代际并退役所有落后于最新代际的 queued/running 任务
    mig_now = int(time.time())
    async with db.execute(
        """
        SELECT DISTINCT swarm_id, member_name
        FROM swarm_tasks
        WHERE action IN ('spawn_worker', 'wake_worker', 'switch_model', 'stop_worker', 'kill_worker', 'refresh_diff')
          AND (task_seq = 0 OR status IN ('queued', 'running'))
        """
    ) as cur_tm:
        mig_pairs = [(str(r["swarm_id"]), str(r["member_name"])) for r in await cur_tm.fetchall()]

    for m_sid, m_name in mig_pairs:
        async with db.execute(
            "SELECT task_epoch, active_task_id FROM swarm_members WHERE swarm_id = ? AND name = ?",
            (m_sid, m_name),
        ) as cur_mm:
            mm_row = await cur_mm.fetchone()
        if mm_row is None:
            continue
        cur_ep = int(mm_row["task_epoch"] or 0)
        cur_act_val = mm_row["active_task_id"]
        async with db.execute(
            """
            SELECT rowid, task_id, action, status, task_seq
            FROM swarm_tasks
            WHERE swarm_id = ? AND member_name = ?
              AND action IN ('spawn_worker', 'wake_worker', 'switch_model', 'stop_worker', 'kill_worker', 'refresh_diff')
            ORDER BY rowid ASC
            """,
            (m_sid, m_name),
        ) as cur_tl:
            tl_rows = await cur_tl.fetchall()
        seq_counter = 0
        assigned_rows: list[tuple[int, str, str, str]] = []
        for tr in tl_rows:
            t_act = str(tr["action"] or "")
            t_id_str = str(tr["task_id"])
            t_st_str = str(tr["status"] or "")
            ex_seq = int(tr["task_seq"] or 0)
            if t_act == "refresh_diff":
                eff_s = ex_seq if ex_seq > 0 else seq_counter
                if ex_seq != eff_s:
                    await db.execute(
                        "UPDATE swarm_tasks SET task_seq = ? WHERE task_id = ?",
                        (eff_s, t_id_str),
                    )
                assigned_rows.append((eff_s, t_id_str, t_act, t_st_str))
            else:
                if ex_seq > seq_counter:
                    seq_counter = ex_seq
                else:
                    seq_counter += 1
                    if ex_seq != seq_counter:
                        await db.execute(
                            "UPDATE swarm_tasks SET task_seq = ? WHERE task_id = ?",
                            (seq_counter, t_id_str),
                        )
                assigned_rows.append((seq_counter, t_id_str, t_act, t_st_str))

        lifecycle_rows = [item for item in assigned_rows if item[2] != "refresh_diff"]
        if lifecycle_rows:
            max_seq, latest_tid, latest_act, latest_st = lifecycle_rows[-1]
            eff_epoch = max(cur_ep, max_seq)
            if eff_epoch > max_seq:
                eff_active_tid = str(cur_act_val) if (cur_act_val and str(cur_act_val) == latest_tid) else None
            elif latest_act in ("stop_worker", "kill_worker") and latest_st == "succeeded":
                eff_active_tid = None
            else:
                eff_active_tid = latest_tid
            await db.execute(
                "UPDATE swarm_members SET active_task_id = ?, task_epoch = ? WHERE swarm_id = ? AND name = ?",
                (eff_active_tid, eff_epoch, m_sid, m_name),
            )
            # 退役所有落后于全历史最新代际（或已被新代取代）的旧 queued / running 任务，绝不让旧 running 轮次重新绑定 active_task_id
            for s_no, t_id, t_act, t_st in assigned_rows:
                if t_st not in ("queued", "running"):
                    continue
                is_superseded_row = (
                    (s_no < eff_epoch)
                    if t_act == "refresh_diff"
                    else (s_no < eff_epoch or t_id != (eff_active_tid or ""))
                )
                if is_superseded_row:
                    await db.execute(
                        """
                        UPDATE swarm_tasks
                        SET status = 'expired',
                            finished_at = COALESCE(finished_at, ?),
                            result_json = COALESCE(result_json, '{"superseded_on_migration":true}')
                        WHERE task_id = ?
                        """,
                        (mig_now, t_id),
                    )
        elif assigned_rows:
            # 仅有 refresh_diff 任务时补齐当前代际并退役落后于 cur_ep 的旧在途刷新任务
            for s_no, t_id, _t_act, t_st in assigned_rows:
                if t_st in ("queued", "running") and s_no < cur_ep:
                    await db.execute(
                        """
                        UPDATE swarm_tasks
                        SET status = 'expired',
                            finished_at = COALESCE(finished_at, ?),
                            result_json = COALESCE(result_json, '{"superseded_on_migration":true}')
                        WHERE task_id = ?
                        """,
                        (mig_now, t_id),
                    )

    # Deduplicate any historical concurrent active alerts before enforcing uniqueness
    await db.execute(
        """
        DELETE FROM alert_events
        WHERE status != 'resolved'
          AND id NOT IN (
              SELECT MAX(id)
              FROM alert_events
              WHERE status != 'resolved'
              GROUP BY node_id, metric
          )
        """
    )
    await db.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_events_active_node_metric
        ON alert_events(node_id, metric)
        WHERE status != 'resolved'
        """
    )

    now = int(time.time())
    async with db.execute("SELECT COUNT(*) AS cnt FROM nodes") as cur:
        row = await cur.fetchone()
        node_count = int(row["cnt"]) if row else 0

    if node_count == 0 and SEED_NODES:
        bootstrap_tokens: dict[str, str] = {}
        for node in SEED_NODES:
            token, token_hash, token_prefix = generate_node_token()
            bootstrap_tokens[str(node["id"])] = token
            await db.execute(
                """
                INSERT INTO nodes (
                    id, slot_code, display_name, role, os, arch,
                    token_hash, token_prefix, status, sort_order, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unknown', ?, ?)
                """,
                (
                    node["id"],
                    node["slot_code"],
                    node["display_name"],
                    node["role"],
                    node["os"],
                    node["arch"],
                    token_hash,
                    token_prefix,
                    node["sort_order"],
                    now,
                ),
            )

        # Write initial plaintext token map once with 0600 permissions
        tokens_path = settings.bootstrap_tokens_path
        try:
            fd = os.open(str(tokens_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(bootstrap_tokens, fh, indent=2)
                    fh.write("\n")
            finally:
                os.chmod(tokens_path, 0o600)
        except OSError:
            if not is_mem_cfg:
                raise

    if settings.auto_bootstrap_local_node:
        local_id = (settings.local_node_id or "local").strip() or "local"
        async with db.execute("SELECT id, token_hash FROM nodes WHERE id = ?", (local_id,)) as cur:
            existing_local = await cur.fetchone()
        if existing_local is None:
            async with db.execute("SELECT MAX(sort_order) AS max_ord, COUNT(*) AS cnt FROM nodes") as cur:
                meta = await cur.fetchone()
            next_ord = int((meta["max_ord"] or 0) + 1) if meta else 1
            next_slot_num = int((meta["cnt"] or 0) + 1) if meta else 1
            slot_code = f"N{next_slot_num:02d}"
            display_name = (settings.local_node_name or "").strip() or socket.gethostname() or local_id
            token, token_hash, token_prefix = generate_node_token()
            await db.execute(
                """
                INSERT INTO nodes (
                    id, slot_code, display_name, role, os, arch,
                    token_hash, token_prefix, status, sort_order, created_at
                ) VALUES (?, ?, ?, 'workstation', ?, ?, ?, ?, 'unknown', ?, ?)
                """,
                (
                    local_id,
                    slot_code,
                    display_name,
                    _detect_local_os(),
                    _detect_local_arch(),
                    token_hash,
                    token_prefix,
                    next_ord,
                    now,
                ),
            )
            write_local_node_token_file(settings, token)
        else:
            disk_token = ""
            try:
                if settings.local_node_token_path.is_file():
                    disk_token = settings.local_node_token_path.read_text(encoding="utf-8").strip()
            except OSError:
                disk_token = ""
            db_hash = str(existing_local["token_hash"] or "")
            token_matches = bool(
                disk_token
                and db_hash
                and hmac.compare_digest(hash_token(disk_token), db_hash)
            )
            if not token_matches:
                token, token_hash, token_prefix = generate_node_token()
                await db.execute(
                    "UPDATE nodes SET token_hash = ?, token_prefix = ? WHERE id = ?",
                    (token_hash, token_prefix, local_id),
                )
                write_local_node_token_file(settings, token)
            elif not platform.system().lower().startswith("win"):
                try:
                    os.chmod(settings.local_node_token_path, 0o600)
                except OSError:
                    pass

    async with db.execute("SELECT COUNT(*) AS cnt FROM alert_rules") as cur:
        row = await cur.fetchone()
        rule_count = int(row["cnt"]) if row else 0

    if rule_count == 0:
        for rule in SEED_RULES:
            await db.execute(
                """
                INSERT INTO alert_rules (
                    id, metric, scope_node_id, warn_enter, warn_exit,
                    crit_enter, crit_exit, duration_sec, cooldown_sec, enabled
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rule["id"],
                    rule["metric"],
                    rule["scope_node_id"],
                    rule["warn_enter"],
                    rule["warn_exit"],
                    rule["crit_enter"],
                    rule["crit_exit"],
                    rule["duration_sec"],
                    rule["cooldown_sec"],
                    rule["enabled"],
                ),
            )

    await db.commit()
    setattr(db, "_matrix_settings", settings)
    if target == ":memory:":
        _install_pure_memory_isolation_guards(db)
    return db
