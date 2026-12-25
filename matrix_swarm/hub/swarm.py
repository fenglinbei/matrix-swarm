"""Matrix Swarm 跨会话、跨模型（Gemini/Claude/Codex）与跨主机协同编排引擎。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
import re
import time
from typing import Any, AsyncIterator, Sequence
from uuid import uuid4

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from .ai_quotas import (
    CRIT_REMAINING_PCT,
    DAEMON_ONLINE_TTL_SEC,
    build_subagent_recommendations,
    canonicalize_provider,
    format_reset_countdown_zh,
    get_node_provider_quota_guard,
)
from .auth import require_agent_node, require_proxy_user
from .db import ReadSnapshotBox, ReentrantAsyncLock, get_db_write_lock, get_read_db, read_db_scope
from .leases import (
    acquire_lease_impl,
    acquire_lease_on_conn,
    evaluate_lease_guards,
    get_lease_lock,
    release_leases_for_holder,
    release_leases_on_conn,
    renew_leases_for_holder,
)
from .model_policy import (
    CORE_MODEL_PROVIDERS,
    ModelPolicyError,
    OPUS56_LLM_RESEARCH_WARNING,
    ROLE_MODEL_PRESETS,
    apply_effort_override_to_preset,
    catalog_supports_model,
    check_keyword_model_guards,
    detect_llm_research_keyword,
    ensure_model_allowed_by_guards,
    filter_and_expand_catalog_models,
    get_blocked_models_for_text,
    get_opus56_warning,
    get_role_model_presets,
    normalize_reasoning_tier,
    resolve_explicit_model_spec,
    use_models_config_for_db,
)
from .models import (
    AgentKind,
    LeaseAcquireRequest,
    NodeModelCatalogItemIn,
    NodeModelCatalogSyncRequest,
    SwarmArtifactPushRequest,
    SwarmChannelOpRequest,
    SwarmCompactRequest,
    SwarmCoordinatorTakeoverRequest,
    SwarmCreateRequest,
    SwarmDaemonPollRequest,
    SwarmMemberActionRequest,
    SwarmMemberAddRequest,
    SwarmMemberBatchItem,
    SwarmMemberUpdateRequest,
    SwarmModelFamily,
    SwarmPostRequest,
    SwarmTaskProgressRequest,
    SwarmTaskResultRequest,
    SwarmUpdateRequest,
    SwarmWaitRequest,
    SwarmWorkgroupJoinRequest,
    normalize_swarm_owned_path,
    validate_swarm_identifier,
)
from .ws import ConnectionManager

STALL_THRESHOLD_SEC = 90
WORKER_HEARTBEAT_TIMEOUT_SEC = 180
DEFAULT_TASK_TTL_SEC = 1200
COORDINATOR_ACTIVE_TTL_SEC = 600
MAX_DIFF_PATCH_BYTES = 65536
MAX_LOG_TAIL_LINES = 60
MAX_LOG_TAIL_BYTES = 16384
DEFAULT_READ_MAX_BYTES = 24576
DEFAULT_TAIL_KEEP_COUNT = 15

_CHANNEL_MENTION_RE = re.compile(r"(?:^|(?<=\s)|(?<=[(\[{,;]))@#([a-z0-9][a-z0-9_-]{0,23})\b")
_USER_MENTION_RE = re.compile(r"(?:^|(?<=\s)|(?<=[(\[{,;]))@([a-z0-9][a-z0-9_-]{0,23})\b")
_SEQ_REF_RE = re.compile(r"(?:^|(?<=\s)|(?<=[(\[{,;]))#(\d+)\b")
_TAG_RE = re.compile(r"\[(checkpoint|done|stall|out-of-scope|quota|blocked|merged|epoch)\]", re.IGNORECASE)
_SENSITIVE_PATH_RE = re.compile(
    r"(?i)(^|/)(\.env(\..+)?|auth\.json|.*credentials.*|.*secret.*|id_rsa|id_ed25519)$|\.(key|pem|pfx)$"
)

ingest_swarm_router = APIRouter(prefix="/ingest/v1/swarm", tags=["swarm-ingest"])
api_swarm_router = APIRouter(prefix="/api/v1/swarm", tags=["swarm-api"])


class SwarmEventBus:
    """无锁竞争的代际事件唤醒总线：支持 #seq 黑板长轮询唤醒与节点守护进程任务秒级下发。"""

    def __init__(self) -> None:
        self._swarm_events: dict[str, asyncio.Event] = {}
        self._node_events: dict[str, asyncio.Event] = {}
        self._quota_refresh_nodes: set[str] = set()
        self._active_waiters: dict[tuple[str, str, int], int] = {}
        self._member_create_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.write_lock: ReentrantAsyncLock | asyncio.Lock = ReentrantAsyncLock()

    def get_member_create_lock(self, swarm_id: str, member_name: str) -> asyncio.Lock:
        key = (swarm_id, member_name)
        lk = self._member_create_locks.get(key)
        if lk is None:
            lk = asyncio.Lock()
            self._member_create_locks[key] = lk
        return lk

    def enter_wait(self, swarm_id: str, member_name: str, epoch: int = 0) -> None:
        key = (swarm_id, member_name, int(epoch))
        self._active_waiters[key] = self._active_waiters.get(key, 0) + 1

    def leave_wait(self, swarm_id: str, member_name: str, epoch: int = 0) -> None:
        key = (swarm_id, member_name, int(epoch))
        rem = self._active_waiters.get(key, 0) - 1
        if rem <= 0:
            self._active_waiters.pop(key, None)
        else:
            self._active_waiters[key] = rem

    def has_active_waiter(self, swarm_id: str, member_name: str, epoch: int | None = None) -> bool:
        if epoch is not None:
            return self._active_waiters.get((swarm_id, member_name, int(epoch)), 0) > 0
        return any(
            cnt > 0
            for (sid, mname, _ep), cnt in self._active_waiters.items()
            if sid == swarm_id and mname == member_name
        )

    def request_quota_refresh(self, node_ids: list[str]) -> None:
        for nid in node_ids:
            clean = (nid or "").strip()
            if clean:
                self._quota_refresh_nodes.add(clean)
                self.notify_node(clean)

    def pop_quota_refresh(self, node_id: str) -> bool:
        if node_id in self._quota_refresh_nodes:
            self._quota_refresh_nodes.discard(node_id)
            return True
        return False

    def get_swarm_event(self, swarm_id: str) -> asyncio.Event:
        ev = self._swarm_events.get(swarm_id)
        if ev is None:
            ev = asyncio.Event()
            self._swarm_events[swarm_id] = ev
        return ev

    def notify_swarm(self, swarm_id: str) -> None:
        old = self._swarm_events.pop(swarm_id, None)
        if old is not None:
            old.set()
        self._swarm_events[swarm_id] = asyncio.Event()

    def get_node_event(self, node_id: str) -> asyncio.Event:
        ev = self._node_events.get(node_id)
        if ev is None:
            ev = asyncio.Event()
            self._node_events[node_id] = ev
        return ev

    def notify_node(self, node_id: str) -> None:
        old = self._node_events.pop(node_id, None)
        if old is not None:
            old.set()
        self._node_events[node_id] = asyncio.Event()


def _resolve_write_lock(
    db: aiosqlite.Connection,
    bus: SwarmEventBus | None = None,
) -> ReentrantAsyncLock | asyncio.Lock:
    """确保同一 SQLite 连接上的所有跨模块写入与 Swarm 事务共享同一把写锁。"""
    db_lk = get_db_write_lock(db)
    if bus is not None:
        bus.write_lock = db_lk
    return db_lk


async def _backup_sqlite_with_retry(src_db: aiosqlite.Connection, dst_db: aiosqlite.Connection) -> None:
    last_exc: Exception | None = None
    for attempt in range(200):
        try:
            await src_db.backup(dst_db)
            return
        except Exception as exc:
            last_exc = exc
            if "in use" in str(exc).lower() or "locked" in str(exc).lower():
                await asyncio.sleep(0.005 if attempt < 40 else 0.01)
                continue
            raise
    if last_exc is not None:
        raise last_exc


@asynccontextmanager
async def _isolated_tx_conn(db: aiosqlite.Connection) -> AsyncIterator[aiosqlite.Connection]:
    """为多语句原子写入提供事务隔离：
    1) 文件 / tmpfs WAL 模式：打开独立 SQLite 事务连接（BEGIN IMMEDIATE），彻底隔离并发 GET 与其他连接提交；
    2) 纯只读沙盒下的匿名 :memory: 模式：不执行整库回写覆盖（避免抹掉并发其他表记录），而是在全模块共享写锁保护下，
       向只读快照连接单向导出已提交视图供并发 GET 无脏读查询，本连接直接以 SAVEPOINT 原子提交或回滚。
    """
    target_meta = getattr(db, "_matrix_connect_target", None)
    db_file = ""
    is_uri = False
    if isinstance(target_meta, tuple) and len(target_meta) == 2:
        db_file = str(target_meta[0] or "")
        is_uri = bool(target_meta[1])
    else:
        try:
            async with db.execute("PRAGMA database_list") as cur_dl:
                for r in await cur_dl.fetchall():
                    if str(r[1]) == "main":
                        db_file = str(r[2] or "")
                        is_uri = db_file.startswith("file:")
                        break
        except Exception:
            db_file = ""

    if db_file and db_file != ":memory:" and "mode=memory" not in db_file:
        tx_db = await aiosqlite.connect(
            db_file,
            uri=is_uri,
            isolation_level=None,
        )
        tx_db.row_factory = aiosqlite.Row
        try:
            await tx_db.execute("PRAGMA foreign_keys = ON;")
            await tx_db.execute("PRAGMA busy_timeout = 15000;")
            await tx_db.execute("BEGIN IMMEDIATE;")
            try:
                yield tx_db
                await _await_uninterruptible(tx_db.execute("COMMIT;"))
            except BaseException:
                async def _rb_file() -> None:
                    try:
                        await tx_db.execute("ROLLBACK;")
                    except Exception:
                        pass

                await _await_uninterruptible(_rb_file())
                raise
        finally:
            await _await_uninterruptible(tx_db.close())
    else:
        prev_depth = int(getattr(db, "_matrix_read_snapshot_depth", 0))
        if prev_depth == 0:
            if db.in_transaction:
                await db.commit()
            created_snap = await aiosqlite.connect(":memory:")
            created_snap.row_factory = aiosqlite.Row
            await _backup_sqlite_with_retry(db, created_snap)
            setattr(db, "_matrix_read_snapshot_box", ReadSnapshotBox(created_snap))
        setattr(db, "_matrix_read_snapshot_depth", prev_depth + 1)
        sp_name = f"sp_{uuid4().hex[:12]}"
        await db.execute(f"SAVEPOINT {sp_name}")
        try:
            yield db
            await _await_uninterruptible(db.execute(f"RELEASE SAVEPOINT {sp_name}"))
            if prev_depth == 0 and db.in_transaction:
                await _await_uninterruptible(db.commit())
        except BaseException:
            async def _rb_sp() -> None:
                try:
                    await db.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    await db.execute(f"RELEASE SAVEPOINT {sp_name}")
                except Exception:
                    if prev_depth == 0:
                        try:
                            if db.in_transaction:
                                await db.rollback()
                        except Exception:
                            pass

            await _await_uninterruptible(_rb_sp())
            raise
        finally:
            new_depth = max(0, int(getattr(db, "_matrix_read_snapshot_depth", 1)) - 1)
            setattr(db, "_matrix_read_snapshot_depth", new_depth)
            if new_depth == 0:
                box_to_rel = getattr(db, "_matrix_read_snapshot_box", None)
                setattr(db, "_matrix_read_snapshot_box", None)
                if isinstance(box_to_rel, ReadSnapshotBox):
                    await _await_uninterruptible(box_to_rel.release())


@asynccontextmanager
async def _savepoint_tx(db: aiosqlite.Connection) -> AsyncIterator[aiosqlite.Connection]:
    """统一委托至独立 SQLite 事务连接，杜绝共享连接跨模块 commit 提前提交或破坏 SAVEPOINT。"""
    async with _isolated_tx_conn(db) as tx_db:
        yield tx_db


async def _execute_promoted_claim_tx(
    db: aiosqlite.Connection,
    *,
    swarm_id: str,
    peer_name: str,
    epoch: int,
    now: int,
    min_last_seen_seq: int | None = None,
) -> None:
    """在独立隔离事务内原子完成总控认领（coordinator -> claimed_by 与旧席位 -> promoted_claimed），任一步异常全量回滚。"""
    async with _isolated_tx_conn(db) as tx_db:
        if min_last_seen_seq is not None:
            await tx_db.execute(
                """
                UPDATE swarm_members
                SET added_by = ?,
                    heartbeat_at = ?,
                    updated_at = ?,
                    last_seen_seq = MAX(last_seen_seq, ?)
                WHERE swarm_id = ? AND name = 'coordinator'
                """,
                (f"claimed_by:{peer_name}:{epoch}", now, now, min_last_seen_seq, swarm_id),
            )
        else:
            await tx_db.execute(
                """
                UPDATE swarm_members
                SET added_by = ?,
                    heartbeat_at = ?,
                    updated_at = ?
                WHERE swarm_id = ? AND name = 'coordinator'
                """,
                (f"claimed_by:{peer_name}:{epoch}", now, now, swarm_id),
            )
        await tx_db.execute(
            "UPDATE swarm_members SET added_by = ?, updated_at = ? WHERE swarm_id = ? AND name = ?",
            (f"promoted_claimed:{epoch}", now, swarm_id, peer_name),
        )


async def _await_uninterruptible(coro: Any) -> Any:
    """不可中断等待：确保租约获取+登记或回滚释放在遭遇一次或多次外部取消时仍完整落盘后再向上传播 CancelledError。"""
    task = asyncio.create_task(coro)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled or task.cancelled():
        if not task.cancelled():
            _ = task.exception()
        raise asyncio.CancelledError()
    return task.result()


async def _release_unbound_member_leases(
    db: aiosqlite.Connection,
    *,
    lease_lock: asyncio.Lock,
    bus: SwarmEventBus,
    swarm_id: str,
    member_name: str,
    candidate_lease_ids: list[str],
    now: int,
) -> None:
    """仅回收本次新建且尚未绑定到已落盘成员记录的租约（严守 lease_lock -> bus.write_lock 锁序，绝不误释放并发成功方的租约）。"""
    if not candidate_lease_ids:
        return
    async with lease_lock:
        async with bus.write_lock:
            bound_ids: set[str] = set()
            async with db.execute(
                "SELECT lease_ids_json FROM swarm_members WHERE swarm_id = ? AND name = ?",
                (swarm_id, member_name),
            ) as cur_b:
                b_row = await cur_b.fetchone()
                if b_row is not None:
                    bound_ids = {str(x) for x in _safe_json_loads(b_row["lease_ids_json"], [])}
            to_release = [lid for lid in candidate_lease_ids if lid not in bound_ids]
            if not to_release:
                return
            for lid in to_release:
                await db.execute(
                    "UPDATE resource_leases SET status = 'released', released_at = ? WHERE lease_id = ? AND status = 'active'",
                    (now, lid),
                )
            await db.commit()


def get_swarm_bus(request: Request) -> SwarmEventBus:
    bus = getattr(request.app.state, "swarm_bus", None)
    if bus is None:
        bus = SwarmEventBus()
        request.app.state.swarm_bus = bus
    db = getattr(request.app.state, "db", None)
    if db is not None:
        setattr(db, "_matrix_swarm_write_lock", bus.write_lock)
    return bus


def infer_model_family(provider_or_model: str, agent_kind: str | None = None) -> SwarmModelFamily:
    """根据 provider/model 字符串或 agent_kind 识别模型家族（gemini / claude / codex / other）。"""
    token = f"{provider_or_model or ''} {agent_kind or ''}".lower()
    if any(k in token for k in ("claude", "anthropic", "sonnet", "opus", "fable", "haiku")):
        return "claude"
    if any(
        k in token
        for k in (
            "codex",
            "openai",
            "gpt-",
            "gpt4",
            "gpt5",
            "gpt6",
            "o1",
            "o3",
            "o4",
            "astra",
            "sol",
            "terra",
            "luna",
        )
    ):
        return "codex"
    if any(
        k in token
        for k in ("antigravity", "gemini", "neon", "carbon", "hydrogen", "helium", "agy")
    ):
        return "gemini"
    return "other"


def family_to_agent_kind(family: SwarmModelFamily, fallback: AgentKind = "cli") -> AgentKind:
    if family == "gemini":
        return "antigravity"
    if family == "claude":
        return "claude"
    if family == "codex":
        return "codex"
    return fallback


ROLE_DISPLAY_LABELS: dict[str, str] = {
    "coordinator": "总控协调 (Coordinator)",
    "author": "主执行 (Primary Executor)",
    "sub-author": "副执行 (Secondary Executor)",
    "researcher": "调研探索 (Researcher)",
    "verifier": "主代码审查 (Code Verifier)",
    "visual-verifier": "主视觉审查 (Visual Verifier)",
}

COMPACTION_RECOMMEND_SPAN = 35
UNCOMPACTED_WORKER_TAIL_LIMIT = 24
COMPACT_MEMBER_PAGE_LIMIT = 10
_NON_AUTO_WAKE_BLOCKS = frozenset({"quota", "out_of_scope", "decision", "merge_review"})
_COLD_RESPAWN_VERIFIER_RE = re.compile(
    r"^(?:re-([a-z0-9][a-z0-9_-]*)|([a-z0-9][a-z0-9_-]*?)-(?:r|v|rev|round)\d+)$"
)


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    try:
        return int(float(str(val).strip()))
    except (ValueError, TypeError):
        return default


def _is_monitor_stall_msg(msg: dict[str, Any]) -> bool:
    return str(msg.get("kind") or "") == "stall" and str(msg.get("author") or "") == "monitor"


def _can_auto_wake_member(
    state_val: str,
    block_val: Any,
    *,
    allow_transient_error: bool,
) -> tuple[bool, bool]:
    """统一门铃与热复用唤醒准入判定：返回 (can_wake, should_clear_error_block)。

    严格拦截任何带 quota / out_of_scope / decision / merge_review 的成员（即便其 state 为 waiting/stopped），
    且在 state == 'blocked' 时仅自动自愈明确的瞬态 block_reason == 'error'。
    """
    s = str(state_val or "").strip()
    b = str(block_val or "").strip()
    if b in _NON_AUTO_WAKE_BLOCKS:
        return False, False
    if b == "error":
        if allow_transient_error and s in ("waiting", "stopped", "blocked"):
            return True, True
        return False, False
    if b:
        return False, False
    if s in ("waiting", "stopped"):
        return True, False
    return False, False


_TURN_TIMEOUT_PARAM_KEYS: tuple[str, ...] = ("timeout_sec", "max_timeout_sec", "idle_timeout_sec")


def _extract_timeout_overrides(obj: Any) -> dict[str, float]:
    out: dict[str, float] = {}
    for k in _TURN_TIMEOUT_PARAM_KEYS:
        val = obj.get(k) if isinstance(obj, dict) else getattr(obj, k, None)
        if val is not None and not isinstance(val, bool):
            out[k] = float(val)
    return out


async def _resolve_member_timeout_params(
    db: aiosqlite.Connection,
    swarm_id: str,
    member_name: str,
    explicit_overrides: dict[str, float] | None = None,
) -> dict[str, float]:
    """继承成员最近一次 spawn/wake 登记的超时覆盖参数，并叠加当次显式覆盖（新 wall 覆盖自动替换旧 wall 键）。"""
    inherited: dict[str, float] = {}
    async with db.execute(
        """
        SELECT params_json FROM swarm_tasks
        WHERE swarm_id = ? AND member_name = ? AND action IN ('spawn_worker', 'wake_worker')
        ORDER BY created_at DESC, rowid DESC
        LIMIT 1
        """,
        (swarm_id, member_name),
    ) as cur_to:
        t_row = await cur_to.fetchone()
    if t_row is not None:
        prev_p = _safe_json_loads(t_row["params_json"], {})
        if isinstance(prev_p, dict):
            inherited = _extract_timeout_overrides(prev_p)
    if explicit_overrides:
        if "timeout_sec" in explicit_overrides and "max_timeout_sec" not in explicit_overrides:
            inherited.pop("max_timeout_sec", None)
        elif "max_timeout_sec" in explicit_overrides and "timeout_sec" not in explicit_overrides:
            inherited.pop("timeout_sec", None)
        inherited.update(explicit_overrides)
    return inherited


async def _resolve_member_requested_driver(
    db: aiosqlite.Connection,
    swarm_id: str,
    member_name: str,
    fallback_driver: str,
) -> str:
    """保留成员创建时的原始 `driver='auto'` 意图，供守护进程在每次 spawn/wake/switch_model 前实时探活复核。"""
    async with db.execute(
        """
        SELECT params_json FROM swarm_tasks
        WHERE swarm_id = ? AND member_name = ? AND action IN ('spawn_worker', 'wake_worker', 'switch_model')
        ORDER BY created_at DESC, rowid DESC
        LIMIT 1
        """,
        (swarm_id, member_name),
    ) as cur_rd:
        t_row = await cur_rd.fetchone()
    if t_row is not None:
        prev_p = _safe_json_loads(t_row["params_json"], {})
        if isinstance(prev_p, dict):
            req_d = str(prev_p.get("requested_driver") or "").strip().lower()
            if req_d in ("auto", "paseo", "cli", "attach", "agy_ls"):
                return req_d
    return str(fallback_driver or "auto").strip().lower() or "auto"


def _build_wake_task_params(
    mem: dict[str, Any] | aiosqlite.Row,
    swarm_row: aiosqlite.Row | dict[str, Any],
    *,
    since_seq: int,
    trigger_seq: int,
    channel: str,
    author: str,
    timeout_overrides: dict[str, float] | None = None,
    requested_driver: str | None = None,
) -> dict[str, Any]:
    md = dict(mem)
    sd = dict(swarm_row)
    owned = md.get("owned_paths")
    if owned is None:
        owned = _safe_json_loads(md.get("owned_paths_json"), [])
    rec_drv = str(md.get("driver") or "paseo")
    params_out: dict[str, Any] = {
        "since_seq": int(since_seq),
        "trigger_seq": int(trigger_seq),
        "channel": channel,
        "author": author,
        "role": str(md.get("role") or ""),
        "workspace_mode": str(md.get("workspace_mode") or "inherit"),
        "owned_paths": list(owned or []),
        "branch_name": md.get("branch_name"),
        "driver": rec_drv,
        "requested_driver": str(requested_driver or rec_drv),
        "provider_model": str(md.get("provider_model") or ""),
        "driver_session_id": md.get("driver_session_id"),
        "worktree_path": md.get("worktree_path"),
        "repo_root": str(sd.get("repo_root") or ""),
        "base_commit": str(sd.get("base_commit") or ""),
        "base_branch": str(sd.get("base_branch") or ""),
        "home_node": str(sd.get("home_node") or ""),
    }
    if timeout_overrides:
        for k in _TURN_TIMEOUT_PARAM_KEYS:
            if timeout_overrides.get(k) is not None:
                params_out[k] = float(timeout_overrides[k])
    return params_out


def _build_compaction_advisory(head_seq: int, compact_seq: int) -> dict[str, Any]:
    """当未压缩楼层跨度达到阈值时生成主控滑动压缩提醒，防止长 Loop 上下文膨胀。"""
    if head_seq <= 0:
        return {}
    base = max(1, int(compact_seq))
    span = max(0, int(head_seq) - base)
    if span < COMPACTION_RECOMMEND_SPAN:
        return {}
    return {
        "compaction_recommended": True,
        "uncompacted_span": span,
        "compaction_hint": (
            f"黑板自 #{base} 起已累计 {span} 条未归档楼层；建议在当前阶段边界调用 "
            "swarm(action='compact', summary='...') 推进基线水位，确保冷读取体积 < 12 KiB。"
        ),
    }


def build_assignment_summary(
    swarm_dict: dict[str, Any],
    members: list[dict[str, Any]],
    *,
    recommendations: list[dict[str, Any]] | None = None,
    recommendations_markdown: str = "",
    quota_notes_by_np: dict[tuple[str, str], str] | None = None,
) -> dict[str, Any]:
    """生成供主控在启动/扩容时必须向用户清晰展示的指派汇总表、实时剩余额度与四角色智能分配建议。"""
    live_members = [m for m in members if m.get("state") != "killed"]
    lines = [
        f"### Matrix Swarm 指派清单 — {swarm_dict.get('title')} (`{swarm_dict.get('swarm_id')}`)",
        "",
        "| 成员 | 角色定位 | 节点 / 驱动 | 指派模型 / 额度状态 | 选型来源 | 负责切片 / 隔离模式 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    has_code_verifier = False
    has_visual_verifier = False
    roster_items: list[dict[str, Any]] = []
    qmap = quota_notes_by_np or {}

    for m in live_members:
        role = str(m.get("role") or "author")
        if role == "verifier":
            has_code_verifier = True
        elif role == "visual-verifier":
            has_visual_verifier = True
        role_label = ROLE_DISPLAY_LABELS.get(role, role)
        owned = [str(p) for p in (m.get("owned_paths") or [])]
        if owned:
            clipped_owned = [
                (p if len(p) <= 48 else f"{p[:22]}...{p[-20:]}")
                for p in owned[:3]
            ]
            if len(owned) > 3:
                clipped_owned.append(f"+{len(owned) - 3} more")
            scope_str = ", ".join(clipped_owned)
        else:
            scope_str = "全局编排" if role == "coordinator" else "只读共享 (inherit)"
        ws_str = str(m.get("workspace_mode") or "inherit")
        src = str(m.get("selection_source") or ("主会话" if role == "coordinator" else "默认角色分工"))
        pm = str(m.get("provider_model") or m.get("agent_kind") or "")
        prov_key = canonicalize_provider(pm.split("/", 1)[0] if "/" in pm else str(m.get("agent_kind") or ""))
        nid = str(m.get("node_id") or "")
        q_note = qmap.get((nid, prov_key), "")
        pm_cell = f"`{pm}` ({q_note})" if q_note else f"`{pm}`"
        node_drv = f"`{nid}` ({m.get('driver')})"
        lines.append(
            f"| `@{m.get('name')}` | {role_label} | {node_drv} | {pm_cell} | {src} | `{ws_str}` · {scope_str} |"
        )
        roster_items.append(
            {
                "member": f"@{m.get('name')}",
                "role": role,
                "role_label": role_label,
                "node_id": nid,
                "driver": m.get("driver"),
                "provider_model": pm,
                "quota_note": q_note or None,
                "selection_source": src,
                "owned_paths": owned,
                "workspace_mode": ws_str,
            }
        )

    lazy_plan: list[str] = []
    if not has_code_verifier:
        lazy_plan.append(
            "主代码审查 (`verifier` -> 默认 `codex/gpt-6.3-astra@max`)：待执行者发出首个 `[checkpoint]` / `[done]` 时按需拉起，避免空等导致 Prompt Cache TTL 过期。"
        )
    if not has_visual_verifier:
        lazy_plan.append(
            "主视觉审查 (`visual-verifier` -> 默认 `claude/claude-opus-5-6@max`；若涉大模型研究自动改派 `claude-opus-5-5@max`)：涉及前端/UI 变更时在构建就绪后按需拉起。"
        )
    opus56_notice = get_opus56_warning()
    lazy_plan.append(opus56_notice)
    if lazy_plan:
        lines.append("")
        lines.append("**后续按需唤醒计划与合规提醒（防缓存 TTL 过期 & Opus 5.6 大模型研究禁用）**：")
        for lp in lazy_plan:
            lines.append(f"- {lp}")

    roster_markdown = "\n".join(lines)
    full_lines = list(lines)
    if recommendations_markdown:
        full_lines.append("")
        full_lines.append(recommendations_markdown)

    return {
        "default_role_presets": {
            "author (主执行)": "antigravity/gemini-4-neon-xhigh (备选: Carbon high -> 6.3 Astra max -> Opus 5.6 max)",
            "sub-author (副执行)": "antigravity/gemini-helium-xhigh (备选: Carbon high -> 6.3 Astra max -> Opus 5.6 max)",
            "verifier (主代码审查)": "codex/gpt-6.3-astra@max (备选: Opus 5.6 max -> Neon xhigh -> Carbon high)",
            "visual-verifier (主视觉审查)": "claude/claude-opus-5-6@max (大模型研究自动改用 Opus 5.5 max; 备选: Neon xhigh -> Carbon high -> 6.3 Astra max)",
        },
        "opus56_compliance_notice": opus56_notice,
        "roster": roster_items,
        "lazy_verifier_plan": lazy_plan,
        "recommendations": recommendations or [],
        "recommendations_markdown": recommendations_markdown,
        "roster_markdown": roster_markdown,
        "markdown_table": "\n".join(full_lines),
        "reporting_requirement": (
            "【启动汇报要求】请在回复用户时首先展示上述本次 Swarm 的成员分工、运行节点、指派模型与剩余额度、"
            "基于实时可用性与额度的子代理分配建议，以及审查员延迟拉起计划，并附上看板链接。"
        ),
    }


def paths_overlap(path_a: str, path_b: str) -> bool:
    """判断两个归一化仓库相对路径是否存在目录树前缀重叠。"""
    if path_a == "." or path_b == ".":
        return True
    return (
        path_a == path_b
        or path_a.startswith(f"{path_b}/")
        or path_b.startswith(f"{path_a}/")
    )


def path_within_owned(owned_paths: list[str], file_path: str) -> bool:
    """检查单个变更文件是否处于成员声明的 owned_paths 范围内。"""
    try:
        norm = normalize_swarm_owned_path(file_path)
    except ValueError:
        return False
    for owned in owned_paths:
        if owned == "." or norm == owned or norm.startswith(f"{owned}/"):
            return True
    return False


def is_sensitive_path(file_path: str) -> bool:
    cleaned = file_path.strip().replace("\\", "/")
    return bool(_SENSITIVE_PATH_RE.search(cleaned))


def redact_sensitive_diff(diff_patch: str) -> str:
    """防御性脱敏：剥离 unified diff 中命中密钥/凭证文件名的 hunk 内容。"""
    if not diff_patch:
        return ""
    lines = diff_patch.splitlines()
    out: list[str] = []
    skip_current_file = False
    for line in lines:
        if line.startswith("diff --git "):
            skip_current_file = False
            parts = line.split()
            for token in parts[2:]:
                stripped = token[2:] if token.startswith(("a/", "b/")) else token
                if is_sensitive_path(stripped):
                    skip_current_file = True
                    out.append(line)
                    out.append("--- [REDACTED SENSITIVE FILE DIFF] ---")
                    break
            if skip_current_file:
                continue
        elif skip_current_file:
            continue
        out.append(line)
    joined = "\n".join(out)
    encoded = joined.encode("utf-8", errors="replace")
    if len(encoded) > MAX_DIFF_PATCH_BYTES:
        joined = encoded[:MAX_DIFF_PATCH_BYTES].decode("utf-8", errors="ignore")
    return joined


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
        return parsed if type(parsed) is type(default) else default
    except (ValueError, TypeError):
        return default


def _serialize_swarm_row(row: aiosqlite.Row | dict[str, Any]) -> dict[str, Any]:
    row_dict = dict(row)
    return {
        "swarm_id": str(row_dict["swarm_id"]),
        "title": str(row_dict["title"]),
        "project": str(row_dict["project"]),
        "repo_root": str(row_dict["repo_root"] or ""),
        "home_node": str(row_dict["home_node"]),
        "base_branch": str(row_dict["base_branch"] or ""),
        "base_commit": str(row_dict["base_commit"] or ""),
        "merge_policy": str(row_dict["merge_policy"]),
        "model_routing": str(row_dict["model_routing"]),
        "status": str(row_dict["status"]),
        "head_seq": int(row_dict["head_seq"]),
        "compact_seq": int(row_dict.get("compact_seq") or 0),
        "coordinator_epoch": int(row_dict.get("coordinator_epoch") or 1),
        "last_activity_at": int(row_dict["last_activity_at"]),
        "last_stall_seq": int(row["last_stall_seq"]),
        "created_by": str(row["created_by"]),
        "created_at": int(row["created_at"]),
        "closed_at": row["closed_at"],
    }


def _serialize_channel_row(row: aiosqlite.Row | dict[str, Any]) -> dict[str, Any]:
    return {
        "swarm_id": str(row["swarm_id"]),
        "channel": str(row["channel"]),
        "topic": str(row["topic"] or ""),
        "archived": bool(row["archived"]),
        "created_by": str(row["created_by"]),
        "created_at": int(row["created_at"]),
    }


def _serialize_member_row(
    row: aiosqlite.Row | dict[str, Any],
    *,
    include_patch: bool = True,
    compact: bool = False,
) -> dict[str, Any]:
    diff_patch = str(row["diff_patch"] or "")
    raw_stat = _safe_json_loads(row["diff_stat_json"], {})
    out_of_scope = _safe_json_loads(row["diff_out_of_scope_json"], [])
    raw_logs = _safe_json_loads(row["log_tail_json"], [])
    owned_list = _safe_json_loads(row["owned_paths_json"], [])
    state_val = str(row["state"])
    block_val = row["block_reason"]

    if compact:
        changed = raw_stat.get("changed_files") if isinstance(raw_stat, dict) else None
        changed_list = [str(f) for f in (changed or []) if f]
        files_cnt = len(changed_list) or _safe_int((raw_stat or {}).get("files_changed"), 0)
        compact_stat: dict[str, Any] = {
            "files_count": files_cnt,
            "insertions": _safe_int((raw_stat or {}).get("insertions"), 0),
            "deletions": _safe_int((raw_stat or {}).get("deletions"), 0),
        }
        if changed_list:
            compact_stat["sample_files"] = changed_list[:6]
            if len(changed_list) > 6:
                compact_stat["truncated_files"] = len(changed_list) - 6
        eff_logs = [str(ln)[:160] for ln in raw_logs[-3:]] if (state_val == "blocked" or block_val) else []
        compact_out: dict[str, Any] = {
            "name": str(row["name"]),
            "role": str(row["role"]),
            "node_id": str(row["node_id"]),
            "driver": str(row["driver"]),
            "provider_model": str(row["provider_model"] or ""),
            "workspace_mode": str(row["workspace_mode"]),
            "owned_paths": owned_list[:4],
            "state": state_val,
            "block_reason": block_val,
            "active_task_id": row["active_task_id"],
            "task_epoch": _safe_int(dict(row).get("task_epoch"), 0),
            "last_seen_seq": _safe_int(row["last_seen_seq"], 0),
            "has_diff": bool(diff_patch),
            "diff_stat": compact_stat,
            "log_tail": eff_logs,
        }
        if len(owned_list) > 4:
            compact_out["owned_paths_more"] = len(owned_list) - 4
        if out_of_scope:
            compact_out["out_of_scope_files"] = out_of_scope[:5]
        return compact_out

    norm_stat = dict(raw_stat) if isinstance(raw_stat, dict) else {}
    if norm_stat:
        cf = norm_stat.get("changed_files")
        cf_len = len(cf) if isinstance(cf, list) else 0
        if "files_count" not in norm_stat or norm_stat.get("files_count") is None:
            norm_stat["files_count"] = _safe_int(norm_stat.get("files_changed"), cf_len) or cf_len
        if "files_changed" not in norm_stat or norm_stat.get("files_changed") is None:
            norm_stat["files_changed"] = norm_stat["files_count"]

    out = {
        "swarm_id": str(row["swarm_id"]),
        "name": str(row["name"]),
        "node_id": str(row["node_id"]),
        "agent_kind": str(row["agent_kind"]),
        "driver": str(row["driver"]),
        "provider_model": str(row["provider_model"] or ""),
        "model_family": str(row["model_family"] or "other"),
        "role": str(row["role"]),
        "workspace_mode": str(row["workspace_mode"]),
        "worktree_path": row["worktree_path"],
        "branch_name": row["branch_name"],
        "base_commit": row["base_commit"],
        "head_commit": row["head_commit"],
        "merged_commit": row["merged_commit"],
        "owned_paths": owned_list,
        "channels": _safe_json_loads(row["channels_json"], ["main"]),
        "lease_ids": _safe_json_loads(row["lease_ids_json"], []),
        "driver_session_id": row["driver_session_id"],
        "state": state_val,
        "block_reason": block_val,
        "last_seen_seq": _safe_int(row["last_seen_seq"], 0),
        "heartbeat_at": _safe_int(row["heartbeat_at"], 0),
        "diff_stat": norm_stat,
        "has_diff": bool(diff_patch),
        "out_of_scope_files": out_of_scope,
        "log_tail": raw_logs,
        "active_task_id": dict(row).get("active_task_id"),
        "task_epoch": _safe_int(dict(row).get("task_epoch"), 0),
        "added_by": str(row["added_by"] or "coordinator"),
        "created_at": _safe_int(row["created_at"], 0),
        "updated_at": _safe_int(row["updated_at"], 0),
    }
    if include_patch:
        out["diff_patch"] = diff_patch
    return out


def _serialize_message_row(row: aiosqlite.Row | dict[str, Any]) -> dict[str, Any]:
    return {
        "swarm_id": str(row["swarm_id"]),
        "seq": int(row["seq"]),
        "channel": str(row["channel"]),
        "author": str(row["author"]),
        "kind": str(row["kind"]),
        "tag": row["tag"],
        "mentions": _safe_json_loads(row["mentions_json"], []),
        "refs": _safe_json_loads(row["refs_json"], []),
        "body": str(row["body"]),
        "meta": _safe_json_loads(row["meta_json"], {}),
        "created_at": int(row["created_at"]),
    }


def _serialize_task_row(row: aiosqlite.Row | dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": str(row["task_id"]),
        "swarm_id": str(row["swarm_id"]),
        "target_node": str(row["target_node"]),
        "member_name": str(row["member_name"]),
        "action": str(row["action"]),
        "params": _safe_json_loads(row["params_json"], {}),
        "status": str(row["status"]),
        "task_seq": _safe_int(dict(row).get("task_seq"), 0),
        "result": _safe_json_loads(row["result_json"], {}),
        "created_at": int(row["created_at"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "expires_at": int(row["expires_at"]),
    }


def _serialize_catalog_row(row: aiosqlite.Row | dict[str, Any]) -> dict[str, Any] | None:
    prov = canonicalize_provider(str(row["provider"]))
    raw_models = _safe_json_loads(row["models_json"], [])
    clean_default, clean_models = filter_and_expand_catalog_models(
        prov,
        raw_models,
        str(row["default_model"] or ""),
    )
    if prov in CORE_MODEL_PROVIDERS and not clean_models:
        return None
    return {
        "node_id": str(row["node_id"]),
        "provider": prov,
        "family": str(row["family"]),
        "driver": str(row["driver"]),
        "default_model": clean_default,
        "models": clean_models,
        "status": str(row["status"]),
        "quota_note": row["quota_note"],
        "updated_at": int(row["updated_at"]),
    }


async def _broadcast_swarm_event(
    ws_manager: ConnectionManager | None,
    *,
    event: str,
    swarm_id: str,
    data: dict[str, Any],
    now: int | None = None,
) -> None:
    if ws_manager is None:
        return
    await ws_manager.broadcast(
        {
            "type": "swarm_event",
            "event": event,
            "swarm_id": swarm_id,
            "server_time": int(time.time()) if now is None else now,
            "data": data,
        }
    )


async def get_swarm_cluster_counts(db: aiosqlite.Connection) -> tuple[int, int, int]:
    """统计活跃 Swarm 数、正在执行 Turn 的成员数、以及处于阻塞态待处置的成员数。"""
    async with db.execute(
        "SELECT COUNT(*) AS cnt FROM swarms WHERE status = 'active'"
    ) as cur:
        r1 = await cur.fetchone()
    active_swarms = int(r1["cnt"]) if r1 else 0

    async with db.execute(
        """
        SELECT
            SUM(CASE WHEN m.state IN ('spawning', 'working', 'merging') THEN 1 ELSE 0 END) AS working_cnt,
            SUM(CASE WHEN m.state = 'blocked' OR m.block_reason IS NOT NULL THEN 1 ELSE 0 END) AS blocked_cnt
        FROM swarm_members m
        JOIN swarms s ON s.swarm_id = m.swarm_id
        WHERE s.status = 'active' AND m.state != 'killed'
        """
    ) as cur:
        r2 = await cur.fetchone()

    working_agents = int(r2["working_cnt"] or 0) if r2 else 0
    blocked_alerts = int(r2["blocked_cnt"] or 0) if r2 else 0
    return active_swarms, working_agents, blocked_alerts


async def _require_swarm_row(db: aiosqlite.Connection, swarm_id: str) -> aiosqlite.Row:
    async with db.execute("SELECT * FROM swarms WHERE swarm_id = ?", (swarm_id,)) as cur:
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Swarm not found")
    return row


async def list_model_catalog_impl(
    db: aiosqlite.Connection,
    *,
    node_id: str | None = None,
) -> list[dict[str, Any]]:
    with use_models_config_for_db(db):
        async with read_db_scope(db) as rdb:
            if node_id:
                async with rdb.execute(
                    """
                    SELECT * FROM swarm_node_models
                    WHERE node_id = ?
                    ORDER BY CASE status WHEN 'available' THEN 0 WHEN 'quota_exhausted' THEN 1 ELSE 2 END,
                             provider ASC
                    """,
                    (node_id.strip(),),
                ) as cur:
                    rows = await cur.fetchall()
            else:
                async with rdb.execute(
                    """
                    SELECT * FROM swarm_node_models
                    ORDER BY node_id ASC,
                             CASE status WHEN 'available' THEN 0 WHEN 'quota_exhausted' THEN 1 ELSE 2 END,
                             provider ASC
                    """
                ) as cur:
                    rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = _serialize_catalog_row(r)
            if item is not None:
                out.append(item)
        return out


_LEGACY_MODEL_TOKENS = (
    "gpt-5.4",
    "o3",
    "gpt-6-astra",
    "gpt-5.6-luna",
    "claude-sonnet-4-5",
    "claude-opus-4-6",
    "claude-opus-4-8",
    "gemini-neon",
)
_FRONTIER_MODEL_TOKENS = ("6.3-astra", "opus-5-6", "opus-5-5", "gemini-4-neon", "gemini-4-carbon", "gemini-helium")


def _looks_legacy_catalog(models: list[str]) -> bool:
    joined = " ".join(models).lower()
    has_legacy = any(t == m.lower() for m in models for t in _LEGACY_MODEL_TOKENS)
    has_frontier = any(ft in joined for ft in _FRONTIER_MODEL_TOKENS)
    return has_legacy and not has_frontier


def _looks_frontier_catalog(models: list[str]) -> bool:
    joined = " ".join(models).lower()
    return any(ft in joined for ft in _FRONTIER_MODEL_TOKENS)


async def sync_node_model_catalog(
    db: aiosqlite.Connection,
    *,
    node_id: str,
    items: list[NodeModelCatalogItemIn],
    replace_all: bool = False,
    now: int | None = None,
) -> list[dict[str, Any]]:
    current = int(time.time()) if now is None else now
    async with db.execute("SELECT id FROM nodes WHERE id = ?", (node_id,)) as cur:
        if await cur.fetchone() is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown node {node_id}")

    async with db.execute(
        "SELECT provider, driver, default_model, models_json, status, quota_note, updated_at FROM swarm_node_models WHERE node_id = ?",
        (node_id,),
    ) as cur:
        existing_map = {
            (str(r["provider"]), str(r["driver"])): dict(r)
            for r in await cur.fetchall()
        }

    if replace_all:
        # 仅当新请求并非旧版遗留 MCP 兜底列表时才执行全表清理
        if not any(_looks_legacy_catalog(it.models) for it in items):
            await db.execute("DELETE FROM swarm_node_models WHERE node_id = ?", (node_id,))

    for item in items:
        prov = canonicalize_provider(item.provider)
        fam = item.family or infer_model_family(f"{prov} {item.default_model} {' '.join(item.models)}")
        default_m = item.default_model.strip() or (item.models[0].strip() if item.models else "default")
        clean_models = list(dict.fromkeys(m.strip() for m in item.models if m.strip()))
        if default_m and default_m not in clean_models:
            clean_models.insert(0, default_m)

        # 防止长生命周期未重启的旧 MCP 进程或旧 Paseo 缓存用停用列表覆盖已有的五模型目录
        prev_row = existing_map.get((prov, item.driver))
        if prev_row is not None and _looks_legacy_catalog(clean_models):
            prev_models = _safe_json_loads(prev_row["models_json"], [])
            if _looks_frontier_catalog(prev_models) and (current - int(prev_row["updated_at"] or 0)) < 86400:
                clean_models = prev_models
                default_m = str(prev_row["default_model"] or default_m)

        # 严格按策略过滤并展开推理挡位；若该核心提供商在本节点无任何白名单模型，从可用目录移除
        with use_models_config_for_db(db):
            default_m, clean_models = filter_and_expand_catalog_models(prov, clean_models, default_m)
        if prov in CORE_MODEL_PROVIDERS and not clean_models:
            await db.execute(
                "DELETE FROM swarm_node_models WHERE node_id = ? AND provider = ? AND driver = ?",
                (node_id, prov, item.driver),
            )
            continue

        # 对接实时 AI 额度守卫：防止二进制存活探测将 <3% 或 paused 节点错误重置回 available
        eff_status = item.status
        eff_note = item.quota_note
        if item.driver != "attach":
            q_guard = await get_node_provider_quota_guard(db, node_id=node_id, provider=prov, model_id=default_m)
            if q_guard is not None:
                if q_guard["exhausted"]:
                    eff_status = "quota_exhausted"
                if not eff_note:
                    pct_s = f"剩余 {q_guard['remaining_pct']:.1f}%" if q_guard["remaining_pct"] is not None else ""
                    eff_note = " · ".join(p for p in (q_guard["label"], "暂停" if q_guard["paused"] else pct_s) if p)[:240] or None

        await db.execute(
            """
            INSERT INTO swarm_node_models (
                node_id, provider, family, driver, default_model,
                models_json, status, quota_note, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(node_id, provider, driver) DO UPDATE SET
                family = excluded.family,
                default_model = excluded.default_model,
                models_json = excluded.models_json,
                status = excluded.status,
                quota_note = COALESCE(excluded.quota_note, swarm_node_models.quota_note),
                updated_at = excluded.updated_at
            """,
            (
                node_id,
                prov,
                fam,
                item.driver,
                default_m,
                json.dumps(clean_models, ensure_ascii=False),
                eff_status,
                eff_note,
                current,
            ),
        )
    await db.commit()
    return await list_model_catalog_impl(db, node_id=node_id)


async def resolve_member_model(
    db: aiosqlite.Connection,
    *,
    swarm_row: aiosqlite.Row,
    target_node: str,
    role: str,
    driver: str,
    requested_provider_model: str,
    requested_agent_kind: AgentKind | None,
    reasoning_effort: str | None = None,
    brief_text: str = "",
    force: bool = False,
) -> tuple[str, SwarmModelFamily, AgentKind, str, str]:
    """按 显式指定(含推理挡位与大模型研究 Opus 5.6 禁用保护) > 四角色五系列高强度分工 > uniform 解析模型与最佳驱动。

    返回: (provider_model, model_family, agent_kind, resolved_driver, selection_source)
    """
    with use_models_config_for_db(db):
        return await _resolve_member_model_scoped(
            db,
            swarm_row=swarm_row,
            target_node=target_node,
            role=role,
            driver=driver,
            requested_provider_model=requested_provider_model,
            requested_agent_kind=requested_agent_kind,
            reasoning_effort=reasoning_effort,
            brief_text=brief_text,
            force=force,
        )


async def _resolve_member_model_scoped(
    db: aiosqlite.Connection,
    *,
    swarm_row: aiosqlite.Row,
    target_node: str,
    role: str,
    driver: str,
    requested_provider_model: str,
    requested_agent_kind: AgentKind | None,
    reasoning_effort: str | None = None,
    brief_text: str = "",
    force: bool = False,
) -> tuple[str, SwarmModelFamily, AgentKind, str, str]:
    try:
        validated_effort = normalize_reasoning_tier(reasoning_effort)
    except ModelPolicyError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": exc.code, "message": exc.message},
        ) from exc

    goal_body = ""
    async with db.execute(
        "SELECT body FROM swarm_messages WHERE swarm_id = ? AND seq = 1",
        (str(swarm_row["swarm_id"]),),
    ) as cur:
        g_row = await cur.fetchone()
        if g_row is not None:
            goal_body = str(g_row["body"] or "")

    context_text = f"{swarm_row['title']} {swarm_row['project']} {goal_body} {brief_text}"
    llm_kw = detect_llm_research_keyword(context_text)
    triggered_guards = get_blocked_models_for_text(context_text)
    blocked_model_tokens = {
        b.lower()
        for g in triggered_guards
        for b in (g.get("blocked_base_models") or [])
    }

    now_hb = int(time.time())
    async with db.execute(
        "SELECT paseo_ready, last_poll_at FROM swarm_daemon_heartbeats WHERE node_id = ?",
        (target_node,),
    ) as cur_hb:
        hb_row = await cur_hb.fetchone()
    node_paseo_ready = bool(
        hb_row is not None
        and bool(hb_row["paseo_ready"])
        and (now_hb - int(hb_row["last_poll_at"] or 0)) <= DAEMON_ONLINE_TTL_SEC
    )

    catalog = await list_model_catalog_impl(db, node_id=target_node)
    available_catalog = [c for c in catalog if c["status"] == "available"]
    # driver='auto'：仅当目标节点 paseo_ready=True 且心跳在 DAEMON_ONLINE_TTL_SEC(120s) 内时优先选 paseo，否则原生 CLI 优先（无 CLI 时才看 attach）
    if driver == "auto":
        if node_paseo_ready:
            bg_available = [c for c in available_catalog if c["driver"] in ("paseo", "cli", "agy_ls")]
        else:
            bg_available = [c for c in available_catalog if c["driver"] in ("cli", "agy_ls")]
            if not bg_available:
                bg_available = [c for c in available_catalog if c["driver"] == "attach"]
    else:
        bg_available = [c for c in available_catalog if c["driver"] in ("paseo", "cli", "agy_ls")]

    def _raise_model_policy_409(exc: ModelPolicyError) -> None:
        gh = exc.guard_hit
        if gh is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": gh["code"],
                    "guard_id": gh["guard_id"],
                    "message": exc.message,
                    "detected_keyword": gh["detected_keyword"],
                    "suggested_models": gh["suggested_models"],
                    "available_models": bg_available or available_catalog,
                },
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": exc.code,
                "message": exc.message,
                "available_models": bg_available or available_catalog,
            },
        ) from exc

    def _enforce_final_guard(
        resolved_pm: str,
        fam: SwarmModelFamily,
        ak: AgentKind,
        eff_drv: str,
        src_note: str,
    ) -> tuple[str, SwarmModelFamily, AgentKind, str, str]:
        try:
            ensure_model_allowed_by_guards(context_text, resolved_pm, force=force)
        except ModelPolicyError as exc:
            _raise_model_policy_409(exc)
        return resolved_pm, fam, ak, eff_drv, src_note

    def _is_candidate_blocked(pm: str) -> bool:
        return (not force) and (check_keyword_model_guards(context_text, pm) is not None)

    def _pick_first_allowed_from_pool(
        pool: list[dict[str, Any]],
        requested_drv: str,
    ) -> tuple[dict[str, Any], str] | None:
        if not pool:
            return None
        preferred = _pick_driver_for_entry(pool, requested_drv)
        ordered = [preferred, *[c for c in pool if c is not preferred]]
        for entry in ordered:
            prov = str(entry["provider"])
            raw_cands: list[str] = []
            def_m = str(entry.get("default_model") or "").strip()
            if def_m:
                raw_cands.append(def_m)
            for cm in entry.get("models") or []:
                cm_s = str(cm).strip()
                if cm_s and cm_s not in raw_cands:
                    raw_cands.append(cm_s)
            if not raw_cands:
                raw_cands.append("default")
            for cand_m in raw_cands:
                full_pm = cand_m if "/" in cand_m else f"{prov}/{cand_m}"
                eff_pm, _ = apply_effort_override_to_preset(full_pm, validated_effort)
                if not _is_candidate_blocked(eff_pm):
                    return entry, eff_pm
        return None

    def _raise_all_candidates_blocked_409(pool: list[dict[str, Any]], fallback_models: list[str] | None = None) -> None:
        probe_models: list[str] = []
        for entry in pool:
            prov = str(entry["provider"])
            def_m = str(entry.get("default_model") or "").strip()
            if def_m:
                probe_models.append(def_m if "/" in def_m else f"{prov}/{def_m}")
            for cm in entry.get("models") or []:
                cm_s = str(cm).strip()
                if cm_s:
                    probe_models.append(cm_s if "/" in cm_s else f"{prov}/{cm_s}")
        for fm in fallback_models or []:
            if fm:
                probe_models.append(fm)
        for pm in probe_models:
            try:
                ensure_model_allowed_by_guards(context_text, pm, force=False)
            except ModelPolicyError as exc:
                _raise_model_policy_409(exc)
        if triggered_guards:
            g0 = triggered_guards[0]
            blocked_desc = ", ".join(g0.get("blocked_base_models") or []) or "candidate model"
            exc = ModelPolicyError(
                str(g0["code"]),
                (
                    f"合规保护拦截（{g0['guard_id']}）：检测到命中关键词 {g0['detected_keyword']!r}，"
                    f"所有可用候选模型均被守卫禁用（{blocked_desc}）！{g0.get('warning') or ''}"
                ),
                guard_hit={
                    "guard_id": g0["guard_id"],
                    "code": g0["code"],
                    "detected_keyword": g0["detected_keyword"],
                    "blocked_model": blocked_desc,
                    "fallback_base_model": g0.get("fallback_base_model"),
                    "warning": g0.get("warning") or "",
                    "suggested_models": [g0["fallback_base_model"]] if g0.get("fallback_base_model") else [],
                },
            )
            _raise_model_policy_409(exc)

    def _pick_driver_for_entry(entries: list[dict[str, Any]], requested_drv: str) -> dict[str, Any]:
        if requested_drv == "attach":
            att = [e for e in entries if e["driver"] == "attach"]
            return att[0] if att else entries[0]
        if requested_drv == "auto":
            if node_paseo_ready:
                paseo_drv = [e for e in entries if e["driver"] == "paseo"]
                if paseo_drv:
                    return paseo_drv[0]
            cli_drv = [e for e in entries if e["driver"] in ("cli", "agy_ls")]
            if cli_drv:
                return cli_drv[0]
            att_drv = [e for e in entries if e["driver"] == "attach"]
            if att_drv:
                return att_drv[0]
            return entries[0]
        # 显式指定驱动时优先匹配；若请求 paseo 但该 Provider 仅支持 cli（如 agy CLI），自动对齐为 cli！
        exact_drv = [e for e in entries if e["driver"] == requested_drv]
        if exact_drv:
            return exact_drv[0]
        paseo_drv = [e for e in entries if e["driver"] == "paseo"]
        if paseo_drv:
            return paseo_drv[0]
        cli_drv = [e for e in entries if e["driver"] in ("cli", "agy_ls")]
        if cli_drv:
            return cli_drv[0]
        return entries[0]

    def _resolve_fallback_driver(pref_prov: str, requested_drv: str) -> str:
        if requested_drv == "auto":
            if node_paseo_ready and pref_prov != "antigravity":
                return "paseo"
            return "cli"
        if pref_prov == "antigravity" and requested_drv == "paseo":
            return "cli"
        return requested_drv

    async with db.execute(
        "SELECT name, role, provider_model, model_family, agent_kind, state FROM swarm_members WHERE swarm_id = ? AND state != 'killed'",
        (str(swarm_row["swarm_id"]),),
    ) as cur:
        active_members = await cur.fetchall()

    coord_row = next((m for m in active_members if str(m["name"]) == "coordinator"), None)
    coord_family: SwarmModelFamily = (
        str(coord_row["model_family"])  # type: ignore[assignment]
        if coord_row and str(coord_row["model_family"]) in ("gemini", "claude", "codex", "other")
        else "gemini"
    )
    coord_model = str(coord_row["provider_model"] or "") if coord_row else ""

    raw_explicit = (requested_provider_model or "").strip()
    if raw_explicit:
        try:
            policy_resolved = resolve_explicit_model_spec(raw_explicit, reasoning_effort=validated_effort)
        except ModelPolicyError as exc:
            code_status = (
                status.HTTP_400_BAD_REQUEST
                if exc.code == "INVALID_REASONING_EFFORT"
                else status.HTTP_409_CONFLICT
            )
            raise HTTPException(
                status_code=code_status,
                detail={
                    "code": exc.code,
                    "message": exc.message,
                    "available_models": bg_available or available_catalog,
                },
            ) from exc

        if policy_resolved is not None:
            prov_part, model_part, base_key, policy_fam, _tier = policy_resolved
            try:
                ensure_model_allowed_by_guards(context_text, base_key, force=force)
            except ModelPolicyError as exc:
                _raise_model_policy_409(exc)
            explicit = f"{prov_part}/{model_part}"
        else:
            explicit = raw_explicit
            prov_part = explicit.split("/", 1)[0].strip().lower()
            model_part = explicit.split("/", 1)[1].strip() if "/" in explicit else ""
            policy_fam = infer_model_family(explicit, requested_agent_kind)
            try:
                ensure_model_allowed_by_guards(context_text, explicit, force=force)
            except ModelPolicyError as exc:
                _raise_model_policy_409(exc)

        if catalog and driver != "attach":
            matched_prov = [
                c
                for c in catalog
                if c["provider"] == prov_part
                or explicit.lower() in [m.lower() for m in c["models"]]
                or c["family"] == prov_part
            ]
            if matched_prov:
                avail_match = [
                    c
                    for c in matched_prov
                    if c["status"] == "available"
                    and (c["driver"] != "attach" or driver == "auto")
                    and (not model_part or catalog_supports_model(c["models"], explicit))
                ]
                if driver == "auto" and not node_paseo_ready:
                    non_paseo = [c for c in avail_match if c["driver"] != "paseo"]
                    if non_paseo:
                        avail_match = non_paseo
                if not avail_match:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "MODEL_UNAVAILABLE",
                            "message": f"节点 {target_node} 上的后台模型 {explicit} 当前不可用或配额已耗尽",
                            "available_models": bg_available or available_catalog,
                        },
                    )
                chosen = _pick_driver_for_entry(avail_match, driver)
                chosen_drv = str(chosen["driver"])
                if driver == "auto" and chosen_drv == "paseo" and not node_paseo_ready:
                    chosen_drv = "cli"
                resolved_pm = (
                    f"{chosen['provider']}/{model_part}"
                    if model_part
                    else f"{chosen['provider']}/{chosen['default_model'] or 'default'}"
                )
                fam: SwarmModelFamily = chosen["family"]
                ak = requested_agent_kind or family_to_agent_kind(fam)
                return _enforce_final_guard(resolved_pm, fam, ak, chosen_drv, "手动指定")
            else:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "MODEL_UNAVAILABLE",
                        "message": f"节点 {target_node} 未发现已就绪的后台模型 {explicit}",
                        "available_models": bg_available or available_catalog,
                    },
                )

        ak = requested_agent_kind or family_to_agent_kind(policy_fam)
        return _enforce_final_guard(
            explicit,
            policy_fam,
            ak,
            _resolve_fallback_driver(prov_part, driver),
            "手动指定",
        )

    # Attach 交互会话未传 provider_model 时按角色预设或 agent_kind 标记
    if driver == "attach" and requested_agent_kind:
        fam = infer_model_family("", requested_agent_kind)
        return _enforce_final_guard(
            f"{requested_agent_kind}/interactive",
            fam,
            requested_agent_kind,
            "attach",
            "交互会话挂载",
        )

    routing = str(swarm_row["model_routing"] or "hetero-review")

    if routing == "uniform":
        pool_u = bg_available if driver != "attach" else available_catalog
        same_fam = [c for c in pool_u if c["family"] == coord_family]
        if same_fam:
            picked_u = _pick_first_allowed_from_pool(same_fam, driver)
            if picked_u is None:
                _raise_all_candidates_blocked_409(same_fam)
            assert picked_u is not None
            c, eff_u_pm = picked_u
            eff_u_drv = str(c["driver"]) if driver != "attach" else "attach"
            if driver == "auto" and eff_u_drv == "paseo" and not node_paseo_ready:
                eff_u_drv = "cli"
            return _enforce_final_guard(
                eff_u_pm,
                c["family"],
                requested_agent_kind or family_to_agent_kind(c["family"]),
                eff_u_drv,
                "uniform 同家族继承",
            )
        if coord_model:
            eff_c_pm, _ = apply_effort_override_to_preset(coord_model, validated_effort)
            c_prov = coord_model.split("/", 1)[0].strip().lower() if "/" in coord_model else ""
            return _enforce_final_guard(
                eff_c_pm,
                coord_family,
                requested_agent_kind or family_to_agent_kind(coord_family),
                _resolve_fallback_driver(c_prov, driver),
                "uniform 同家族继承",
            )

    # 默认 hetero-review：按 models.yaml 四角色异构分工匹配目标节点实际可用目录（命中 keyword_model_guards 严格剔除受限模型，绝不回填）
    active_presets_map = get_role_model_presets()
    raw_presets = active_presets_map.get(role) or active_presets_map.get("author") or ROLE_MODEL_PRESETS["author"]
    if not force:
        presets = [
            item
            for item in raw_presets
            if not _is_candidate_blocked(f"{item[0]}/{item[1]}")
            and not any(bt in item[1].lower() or bt in f"{item[0]}/{item[1]}".lower() for bt in blocked_model_tokens)
        ]
    else:
        presets = list(raw_presets)
    opus56_skipped_for_llm = bool(llm_kw and not force and len(presets) < len(raw_presets))
    guard_skipped_any = bool(not force and len(presets) < len(raw_presets))
    role_short = ROLE_DISPLAY_LABELS.get(role, role).split(" ", 1)[0]
    candidate_pool = bg_available if driver != "attach" else available_catalog

    # 若是代码审查员 (verifier)，检查活跃执行者是否已经全部占用了某个家族，优先确保跨家族避嫌
    author_families: set[str] = {
        str(m["model_family"])
        for m in active_members
        if str(m["role"]) in ("author", "sub-author") and str(m["model_family"]) != "other"
    }

    if candidate_pool:
        for idx, (pref_prov, pref_model, pref_fam) in enumerate(presets):
            if (
                role == "verifier"
                and author_families == {pref_fam}
                and any(c["family"] != pref_fam for c in candidate_pool)
            ):
                continue
            matching_entries = [
                c
                for c in candidate_pool
                if (c["provider"] == pref_prov or c["family"] == pref_fam)
                and (not c.get("models") or catalog_supports_model(c["models"], f"{pref_prov}/{pref_model}"))
            ]
            if not matching_entries:
                continue
            chosen = _pick_driver_for_entry(matching_entries, driver)
            eff_full_pm, _ = apply_effort_override_to_preset(
                f"{chosen['provider']}/{pref_model}",
                validated_effort,
            )
            if _is_candidate_blocked(eff_full_pm):
                continue
            eff_drv = "attach" if driver == "attach" else str(chosen["driver"])
            if driver == "auto" and eff_drv == "paseo" and not node_paseo_ready:
                eff_drv = "cli"
            if opus56_skipped_for_llm and ("opus-5-5" in eff_full_pm or role == "visual-verifier"):
                src_note = f"大模型研究避让 Opus 5.6 ({llm_kw})"
            elif guard_skipped_any and idx == 0:
                kw_note = triggered_guards[0]["detected_keyword"] if triggered_guards else ""
                src_note = f"关键词合规守卫避让 ({kw_note})"
            elif validated_effort:
                src_note = f"默认分工+指定挡位 ({role_short}@{validated_effort})"
            elif idx == 0 or (idx == 1 and "opus-5-5" in pref_model and raw_presets and "opus-5-6" in raw_presets[0][1]):
                src_note = f"默认分工 ({role_short})"
            else:
                src_note = f"节点适配回退 ({role_short})"
            return _enforce_final_guard(
                eff_full_pm,
                chosen["family"],
                requested_agent_kind or family_to_agent_kind(chosen["family"]),
                eff_drv,
                src_note,
            )

        # 兜底：从目标节点可用目录中严格挑选首个未命中 keyword_model_guards 的模型；若全部被守卫拦截则抛出 409！
        picked_fb = _pick_first_allowed_from_pool(candidate_pool, driver)
        if picked_fb is None:
            _raise_all_candidates_blocked_409(candidate_pool)
        assert picked_fb is not None
        c, fb_pm = picked_fb
        fam = c["family"]
        fb_drv = "attach" if driver == "attach" else str(c["driver"])
        if driver == "auto" and fb_drv == "paseo" and not node_paseo_ready:
            fb_drv = "cli"
        return _enforce_final_guard(
            fb_pm,
            fam,
            requested_agent_kind or family_to_agent_kind(fam),
            fb_drv,
            f"节点可用兜底 ({role_short})",
        )

    # 若节点已上报后台模型目录，但所有后台候选均处于 quota_exhausted / unavailable，严禁穿透派单！
    bg_reported = [c for c in catalog if c["driver"] != "attach"]
    if driver != "attach" and bg_reported and not candidate_pool:
        if driver == "auto" and not node_paseo_ready:
            # 节点仅上报了 paseo 目录（且未开启 paseo_ready）时，若存在可用的 paseo 目录项则无缝降级原生 cli 驱动（仍受 keyword_model_guards 约束）
            avail_paseo = [c for c in available_catalog if c["driver"] == "paseo"]
            if avail_paseo:
                for idx, (pref_prov, pref_model, pref_fam) in enumerate(presets):
                    matching_p = [
                        c
                        for c in avail_paseo
                        if (c["provider"] == pref_prov or c["family"] == pref_fam)
                        and (not c.get("models") or catalog_supports_model(c["models"], f"{pref_prov}/{pref_model}"))
                    ]
                    if matching_p:
                        chosen = matching_p[0]
                        eff_full_pm, _ = apply_effort_override_to_preset(
                            f"{chosen['provider']}/{pref_model}",
                            validated_effort,
                        )
                        if _is_candidate_blocked(eff_full_pm):
                            continue
                        return _enforce_final_guard(
                            eff_full_pm,
                            chosen["family"],
                            requested_agent_kind or family_to_agent_kind(chosen["family"]),
                            "cli",
                            f"原生 CLI 自动对齐 ({role_short})",
                        )
                picked_p = _pick_first_allowed_from_pool(avail_paseo, "cli")
                if picked_p is None:
                    _raise_all_candidates_blocked_409(avail_paseo)
                assert picked_p is not None
                chosen, fb_pm = picked_p
                return _enforce_final_guard(
                    fb_pm,
                    chosen["family"],
                    requested_agent_kind or family_to_agent_kind(chosen["family"]),
                    "cli",
                    f"原生 CLI 自动对齐 ({role_short})",
                )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "QUOTA_EXHAUSTED_ALL_CANDIDATES",
                "message": f"节点 {target_node} 上已注册的所有后台白名单模型当前均处于配额保护/耗尽状态，已拦截派单",
                "node_id": target_node,
            },
        )

    # 节点尚未上报目录时直接采用四角色首选预设（全部被守卫拦截则 409），driver='auto' 默认原生 cli（仅 paseo_ready=True 且未过期时选 paseo）
    if not presets:
        _raise_all_candidates_blocked_409([], [f"{p}/{m}" for p, m, _ in raw_presets])
    pref_prov, pref_model, pref_fam = presets[0]
    if role == "verifier" and author_families == {pref_fam} and len(presets) > 1:
        pref_prov, pref_model, pref_fam = presets[1]
    eff_drv = _resolve_fallback_driver(pref_prov, driver)
    final_pm, _ = apply_effort_override_to_preset(f"{pref_prov}/{pref_model}", validated_effort)
    return _enforce_final_guard(
        final_pm,
        pref_fam,
        requested_agent_kind or family_to_agent_kind(pref_fam),
        eff_drv,
        f"默认分工 ({role_short})" if not validated_effort else f"默认分工+指定挡位 ({role_short}@{validated_effort})",
    )


async def _check_owned_paths_conflict(
    db: aiosqlite.Connection,
    *,
    swarm_row: aiosqlite.Row,
    target_node: str,
    candidate_name: str,
    owned_paths: list[str],
) -> None:
    if not owned_paths:
        return

    swarm_id = str(swarm_row["swarm_id"])
    repo_root = str(swarm_row["repo_root"] or "").strip()

    # 检查同 Swarm 以及同节点同 repo_root 下其他活跃 Swarm 的活跃成员路径锁
    if repo_root:
        async with db.execute(
            """
            SELECT m.swarm_id, m.name, m.owned_paths_json
            FROM swarm_members m
            JOIN swarms s ON s.swarm_id = m.swarm_id
            WHERE s.status = 'active'
              AND m.state != 'killed'
              AND (m.swarm_id = ? OR (s.repo_root = ? AND m.node_id = ?))
            """,
            (swarm_id, repo_root, target_node),
        ) as cur:
            rows = await cur.fetchall()
    else:
        async with db.execute(
            """
            SELECT swarm_id, name, owned_paths_json
            FROM swarm_members
            WHERE swarm_id = ? AND state != 'killed'
            """,
            (swarm_id,),
        ) as cur:
            rows = await cur.fetchall()

    for r in rows:
        if str(r["swarm_id"]) == swarm_id and str(r["name"]) == candidate_name:
            continue
        existing_paths: list[str] = _safe_json_loads(r["owned_paths_json"], [])
        for cand in owned_paths:
            for exist in existing_paths:
                if paths_overlap(cand, exist):
                    owner_label = (
                        f"@{r['name']}"
                        if str(r["swarm_id"]) == swarm_id
                        else f"{r['swarm_id']}:@{r['name']}"
                    )
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "PATH_OWNERSHIP_CONFLICT",
                            "message": (
                                f"路径 {cand!r} 与活跃成员 {owner_label} 持有的 {exist!r} 存在重叠，请拆分不相交切片"
                            ),
                            "RequestedPath": cand,
                            "ConflictingPath": exist,
                            "Owner": owner_label,
                        },
                    )


async def _enqueue_swarm_task(
    db: aiosqlite.Connection,
    bus: SwarmEventBus,
    *,
    swarm_id: str,
    target_node: str,
    member_name: str,
    action: str,
    params: dict[str, Any],
    now: int,
    ttl_sec: int = DEFAULT_TASK_TTL_SEC,
    notify_immediately: bool = True,
) -> dict[str, Any]:
    task_id = f"swt_{uuid4().hex[:14]}"
    eff_params = dict(params)
    eff_ttl = int(ttl_sec)
    if action in ("spawn_worker", "wake_worker"):
        req_wall = eff_params.get("max_timeout_sec") or eff_params.get("timeout_sec") or eff_params.get("idle_timeout_sec")
        if req_wall is not None and not isinstance(req_wall, bool):
            try:
                eff_ttl = max(eff_ttl, min(86400, int(float(req_wall)) + 300))
            except (TypeError, ValueError):
                pass
    expires_at = now + eff_ttl
    task_seq = 0

    if action in ("spawn_worker", "wake_worker", "switch_model", "stop_worker", "kill_worker"):
        async with db.execute(
            "SELECT task_epoch, provider_model, agent_kind FROM swarm_members WHERE swarm_id = ? AND name = ?",
            (swarm_id, member_name),
        ) as cur_me:
            me_row = await cur_me.fetchone()
        prev_ep = int(me_row["task_epoch"] or 0) if me_row is not None else 0
        task_seq = prev_ep + 1
        # 入队新代际生命周期任务时，立即退休该席位此前尚未被认领的旧代 queued 任务（含 refresh_diff），仅保留唯一最新有效代际
        await db.execute(
            """
            UPDATE swarm_tasks
            SET status = 'expired',
                finished_at = COALESCE(finished_at, ?),
                result_json = COALESCE(result_json, '{"superseded":true}')
            WHERE swarm_id = ? AND member_name = ?
              AND status = 'queued'
              AND (
                  action IN ('spawn_worker', 'wake_worker', 'switch_model', 'stop_worker', 'refresh_diff')
                  OR ? = 'kill_worker'
              )
            """,
            (now, swarm_id, member_name, action),
        )
        if me_row is not None:
            if action in ("spawn_worker", "wake_worker", "switch_model"):
                eff_params.setdefault("_task_provider_model", str(me_row["provider_model"] or eff_params.get("provider_model") or ""))
                eff_params.setdefault("_task_agent_kind", str(me_row["agent_kind"] or eff_params.get("agent_kind") or ""))
            await db.execute(
                "UPDATE swarm_members SET active_task_id = ?, task_epoch = ? WHERE swarm_id = ? AND name = ?",
                (task_id, task_seq, swarm_id, member_name),
            )
    elif action == "refresh_diff":
        async with db.execute(
            "SELECT task_epoch FROM swarm_members WHERE swarm_id = ? AND name = ?",
            (swarm_id, member_name),
        ) as cur_rd:
            rd_row = await cur_rd.fetchone()
        task_seq = int(rd_row["task_epoch"] or 0) if rd_row is not None else 0
        await db.execute(
            """
            UPDATE swarm_tasks
            SET status = 'expired',
                finished_at = COALESCE(finished_at, ?),
                result_json = COALESCE(result_json, '{"superseded":true}')
            WHERE swarm_id = ? AND member_name = ?
              AND status = 'queued' AND action = 'refresh_diff'
            """,
            (now, swarm_id, member_name),
        )

    await db.execute(
        """
        INSERT INTO swarm_tasks (
            task_id, swarm_id, target_node, member_name, action,
            params_json, status, task_seq, result_json, created_at, started_at, finished_at, expires_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, NULL, ?, NULL, NULL, ?)
        """,
        (
            task_id,
            swarm_id,
            target_node,
            member_name,
            action,
            json.dumps(eff_params, ensure_ascii=False),
            task_seq,
            now,
            expires_at,
        ),
    )
    if notify_immediately:
        bus.notify_node(target_node)
    return {
        "task_id": task_id,
        "swarm_id": swarm_id,
        "target_node": target_node,
        "member_name": member_name,
        "action": action,
        "params": eff_params,
        "status": "queued",
        "task_seq": task_seq,
        "created_at": now,
        "expires_at": expires_at,
    }


def parse_board_message(
    text: str,
    *,
    author: str,
    members: list[dict[str, Any]],
    channels_map: dict[str, dict[str, Any]],
) -> tuple[list[str], list[int], str | None]:
    """解析消息中的 @name / @prefix / @all / @#channel 门铃目标、#seq 引用与动作标签。"""
    channel_mentions = _CHANNEL_MENTION_RE.findall(text)
    if "main" in channel_mentions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="禁止使用 @#main 唤醒全员，请显式使用 @all",
        )

    raw_user_mentions = _USER_MENTION_RE.findall(text)
    refs = sorted({int(m) for m in _SEQ_REF_RE.findall(text) if int(m) > 0})
    tag_match = _TAG_RE.search(text)
    tag = f"[{tag_match.group(1).lower()}]" if tag_match else None

    live_members = [m for m in members if m["state"] != "killed"]
    live_names = {m["name"] for m in live_members}
    targets: list[str] = []

    def _add_target(name: str) -> None:
        if name != author and name in live_names and name not in targets:
            targets.append(name)

    if "all" in raw_user_mentions:
        for m in live_members:
            _add_target(m["name"])

    for ch_name in channel_mentions:
        ch_info = channels_map.get(ch_name)
        if not ch_info or ch_info.get("archived"):
            continue
        _add_target("coordinator")
        for m in live_members:
            if ch_name in m.get("channels", []):
                _add_target(m["name"])

    for token in raw_user_mentions:
        if token == "all":
            continue
        if token in live_names:
            _add_target(token)
        prefix_re = re.compile(rf"^{re.escape(token)}-\d+$")
        for m in live_members:
            if prefix_re.fullmatch(m["name"]):
                _add_target(m["name"])

    return targets, refs, tag


def compute_coordinator_presence(
    swarm_row: aiosqlite.Row | dict[str, Any],
    coord_row: aiosqlite.Row | dict[str, Any] | None,
    bus: SwarmEventBus | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """计算当前工作群总控 (@coordinator) 的在线状态（长轮询监听中 / 10m 内活跃 / 已超时失联）与防脑裂代际。"""
    current = int(time.time()) if now is None else now
    s_dict = dict(swarm_row)
    c_dict = dict(coord_row) if coord_row is not None else None
    sid = str(s_dict["swarm_id"])
    epoch = int(s_dict.get("coordinator_epoch") or 1)
    listening = bool(bus is not None and bus.has_active_waiter(sid, "coordinator", epoch))
    hb = int(c_dict.get("heartbeat_at") or 0) if c_dict is not None else 0
    idle_sec = max(0, current - hb) if hb > 0 else 999999
    is_online = bool(listening or idle_sec < COORDINATOR_ACTIVE_TTL_SEC)
    added_tag = str(c_dict.get("added_by") or "") if c_dict is not None else ""
    pending_from: str | None = None
    if added_tag.startswith("pending_takeover:"):
        t_parts = added_tag.split(":")
        if len(t_parts) >= 2 and t_parts[1]:
            tag_ep = int(t_parts[2]) if len(t_parts) >= 3 and t_parts[2].isdigit() else epoch
            if tag_ep == epoch:
                pending_from = t_parts[1]
    pending_attach = bool(pending_from and not listening and is_online)
    presence_status = (
        "listening"
        if listening
        else ("pending_attach" if pending_attach else ("recent" if is_online else "stale"))
    )
    return {
        "epoch": epoch,
        "status": presence_status,
        "is_online": is_online,
        "listening": listening,
        "pending_attach": pending_attach,
        "pending_from": pending_from,
        "heartbeat_at": hb,
        "idle_sec": idle_sec,
        "active_ttl_sec": COORDINATOR_ACTIVE_TTL_SEC,
        "node_id": str(c_dict["node_id"]) if c_dict else str(s_dict.get("home_node") or ""),
        "agent_kind": str(c_dict["agent_kind"]) if c_dict else "antigravity",
        "provider_model": str(c_dict.get("provider_model") or "") if c_dict else "",
    }


def _verify_coordinator_epoch(
    swarm_row: aiosqlite.Row | dict[str, Any],
    author_or_member: str,
    provided_epoch: int | None,
    *,
    require_when_taken_over: bool = False,
) -> None:
    """防止已被接管的旧总控会话（或未携带获授代际的旧客户端）复活后继续以 @coordinator 身份写入或误关群。"""
    if author_or_member != "coordinator":
        return
    current_epoch = int(dict(swarm_row).get("coordinator_epoch") or 1)
    if provided_epoch is None:
        if require_when_taken_over and current_epoch >= 2:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "COORDINATOR_EPOCH_STALE",
                    "message": (
                        f"防脑裂护栏拦截：当前工作群已发生过总控移交（最新为 epoch #{current_epoch}），"
                        "以 @coordinator 身份发帖或归档必须携带匹配的 coordinator_epoch。"
                        "请调用 swarm(action='join') 重新同步身份，或调用 swarm(action='takeover', force=true) 重新接管。"
                    ),
                    "provided_epoch": None,
                    "current_epoch": current_epoch,
                },
            )
        return
    if int(provided_epoch) != current_epoch:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "COORDINATOR_EPOCH_STALE",
                "message": (
                    f"防脑裂护栏拦截：本会话持有的总控代际 (epoch #{provided_epoch}) 已过期"
                    f"（当前最新总控为 epoch #{current_epoch}）。请调用 swarm(action='join') 重新同步对等身份，"
                    "或确认需重新接管时调用 swarm(action='takeover', force=true)。"
                ),
                "provided_epoch": int(provided_epoch),
                "current_epoch": current_epoch,
            },
        )


async def append_board_message(
    db: aiosqlite.Connection,
    bus: SwarmEventBus,
    ws_manager: ConnectionManager | None,
    *,
    swarm_id: str,
    channel: str,
    author: str,
    text: str,
    kind: str = "post",
    meta: dict[str, Any] | None = None,
    now: int | None = None,
    lease_lock: asyncio.Lock | None = None,
    coordinator_epoch: int | None = None,
    require_epoch_when_taken_over: bool = False,
    explicit_mentions: list[str] | None = None,
    wake_report: dict[str, Any] | None = None,
    wake_param_overrides: dict[str, dict[str, float]] | None = None,
    task_id: str | None = None,
    _tx_db: aiosqlite.Connection | None = None,
    _deferred_side_effects: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """在 write_lock 保护下原子分配递增 #seq、解析 @mention 门铃、唤醒挂起成员并广播 WebSocket。"""
    current = int(time.time()) if now is None else now
    body_bytes = text.encode("utf-8")
    if len(body_bytes) > 32768:
        raise HTTPException(
            status_code=413,
            detail="单条黑板消息不能超过 32 KiB，请写入文件并在帖中贴路径或引用 #seq",
        )

    closeout_swarm = False
    post_entered_merge_review = False
    transitioned_merge_review_member: dict[str, Any] | None = None
    nodes_to_notify: set[str] = set()

    async def _exec_in_tx(eff_db: aiosqlite.Connection) -> dict[str, Any]:
        nonlocal closeout_swarm, post_entered_merge_review, transitioned_merge_review_member, current
        if now is None:
            current = int(time.time())
        swarm_row = await _require_swarm_row(eff_db, swarm_id)
        _verify_coordinator_epoch(
            swarm_row,
            author,
            coordinator_epoch,
            require_when_taken_over=require_epoch_when_taken_over,
        )

        async with eff_db.execute(
            "SELECT * FROM swarm_channels WHERE swarm_id = ?", (swarm_id,)
        ) as cur:
            ch_rows = await cur.fetchall()
        channels_map = {str(r["channel"]): _serialize_channel_row(r) for r in ch_rows}

        if channel not in channels_map:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"频道 #{channel} 不存在",
            )
        if channels_map[channel]["archived"]:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"频道 #{channel} 已归档，不可继续发帖",
            )

        async with eff_db.execute(
            "SELECT * FROM swarm_members WHERE swarm_id = ?", (swarm_id,)
        ) as cur:
            mem_rows = await cur.fetchall()
        members = [_serialize_member_row(r, include_patch=False) for r in mem_rows]
        member_by_name = {m["name"]: m for m in members}

        if task_id:
            a_mem = member_by_name.get(author)
            if a_mem is None or str(a_mem.get("state") or "") in ("stopped", "killed"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": "TASK_SUPERSEDED", "message": f"Member @{author} is no longer active for task {task_id}"},
                )
            cur_act_post = a_mem.get("active_task_id")
            cur_ep_post = int(a_mem.get("task_epoch") or 0)
            async with eff_db.execute(
                "SELECT status, expires_at, task_seq FROM swarm_tasks WHERE task_id = ? AND swarm_id = ? AND member_name = ?",
                (task_id, swarm_id, author),
            ) as cur_pt:
                pt_row = await cur_pt.fetchone()
            if (
                pt_row is None
                or str(pt_row["status"] or "") != "running"
                or int(pt_row["expires_at"] or 0) <= current
                or cur_act_post != task_id
                or (int(dict(pt_row).get("task_seq") or 0) > 0 and int(dict(pt_row).get("task_seq") or 0) < cur_ep_post)
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": "TASK_SUPERSEDED", "message": f"Task {task_id} has been superseded before relay post"},
                )

        parsed_mentions, refs, tag = parse_board_message(
            text,
            author=author,
            members=members,
            channels_map=channels_map,
        )
        if explicit_mentions is not None:
            mentions = [m for m in explicit_mentions if m in member_by_name and m != author]
        else:
            mentions = parsed_mentions

        eff_kind = kind
        if eff_kind == "post" and tag == "[checkpoint]":
            eff_kind = "checkpoint"
        elif eff_kind == "post" and tag == "[done]":
            eff_kind = "done"
        elif eff_kind == "post" and tag == "[epoch]":
            eff_kind = "epoch"

        next_seq = int(swarm_row["head_seq"]) + 1
        advance_compact = (
            (tag == "[epoch]" or eff_kind == "epoch")
            and author in ("coordinator", "human", "system")
        )
        await eff_db.execute(
            """
            INSERT INTO swarm_messages (
                swarm_id, seq, channel, author, kind, tag,
                mentions_json, refs_json, body, meta_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                swarm_id,
                next_seq,
                channel,
                author,
                eff_kind,
                tag or ("[epoch]" if eff_kind == "epoch" else None),
                json.dumps(mentions, ensure_ascii=False),
                json.dumps(refs),
                text,
                json.dumps(meta or {}, ensure_ascii=False),
                current,
            ),
        )

        is_monitor_stall = eff_kind == "stall" and author == "monitor"
        await eff_db.execute(
            """
            UPDATE swarms
            SET head_seq = ?,
                compact_seq = CASE WHEN ? THEN MAX(compact_seq, ?) ELSE compact_seq END,
                last_stall_seq = CASE WHEN ? THEN MAX(last_stall_seq, ?) ELSE last_stall_seq END,
                last_activity_at = ?
            WHERE swarm_id = ?
            """,
            (
                next_seq,
                1 if advance_compact else 0,
                next_seq,
                1 if is_monitor_stall else 0,
                next_seq,
                current,
                swarm_id,
            ),
        )

        # 更新发帖成员自身心跳；后台受管 Worker 发帖绝不推进消费游标 last_seen_seq（仅由任务完成回执确认），
        # 交互会话亦仅在无未读空洞 (last_seen_seq >= next_seq - 1) 时顺延自身发帖楼层
        if author in member_by_name:
            author_mem = member_by_name[author]
            next_block = author_mem["block_reason"]
            if (
                tag == "[done]"
                and author != "coordinator"
                and str(swarm_row["merge_policy"]) == "human_approve"
                and author_mem["role"] == "author"
                and next_block is None
            ):
                next_block = "merge_review"
            is_agent_coord_turn = (
                author != "coordinator"
                or require_epoch_when_taken_over
                or coordinator_epoch is not None
            )
            old_added_by = str(author_mem.get("added_by") or "coordinator")
            next_coord_added_by = (
                f"claimed_by:{old_added_by[len('pending_takeover:'):]}"
                if (
                    author == "coordinator"
                    and is_agent_coord_turn
                    and old_added_by.startswith("pending_takeover:")
                )
                else old_added_by
            )
            is_managed_bg_worker = (
                author != "coordinator"
                and str(author_mem.get("driver") or "") in ("paseo", "cli", "agy_ls")
            )
            prev_cursor = int(author_mem.get("last_seen_seq") or 0)
            advance_self_post = (not is_managed_bg_worker) and (prev_cursor >= next_seq - 1)
            entered_merge_review = (
                author_mem["block_reason"] is None and next_block == "merge_review"
            )
            await eff_db.execute(
                """
                UPDATE swarm_members
                SET heartbeat_at = CASE WHEN ? THEN ? ELSE heartbeat_at END,
                    updated_at = ?,
                    last_seen_seq = CASE WHEN ? THEN MAX(last_seen_seq, ?) ELSE last_seen_seq END,
                    block_reason = ?,
                    added_by = ?
                WHERE swarm_id = ? AND name = ?
                """,
                (
                    1 if is_agent_coord_turn else 0,
                    current,
                    current,
                    1 if advance_self_post else 0,
                    next_seq,
                    next_block,
                    next_coord_added_by,
                    swarm_id,
                    author,
                ),
            )
            if entered_merge_review:
                post_entered_merge_review = True
                async with eff_db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (swarm_id, author),
                ) as cur_mr:
                    mr_row = await cur_mr.fetchone()
                if mr_row is not None:
                    transitioned_merge_review_member = _serialize_member_row(
                        mr_row, include_patch=False
                    )

        # Coordinator 发布无 @ 的 [done] 总结帖时自动标记 Swarm 结项，并自动派发 kill_worker 回收后台受管会话与残留 MCP 子进程
        if author == "coordinator" and tag == "[done]" and not mentions and kind != "brief":
            await eff_db.execute(
                "UPDATE swarms SET status = 'completed', closed_at = COALESCE(closed_at, ?) WHERE swarm_id = ?",
                (current, swarm_id),
            )
            closeout_swarm = True
            await _enqueue_closeout_worker_teardowns(
                eff_db,
                bus,
                swarm_row=swarm_row,
                mem_rows=mem_rows,
                now=current,
                nodes_to_notify=nodes_to_notify,
            )

        # 为处于 waiting/stopped（或明确的瞬态 error）且无非瞬态阻塞原因的后台托管成员自动派发 wake_worker 门铃任务
        queued_targets: list[str] = []
        blocked_targets: dict[str, str] = {}
        for target_name in mentions:
            t_mem = member_by_name.get(target_name)
            if t_mem is None:
                continue
            if t_mem["driver"] not in ("paseo", "cli", "agy_ls"):
                continue
            t_state = str(t_mem["state"] or "")
            t_block = t_mem.get("block_reason")
            can_wake, clear_err = _can_auto_wake_member(
                t_state,
                t_block,
                allow_transient_error=author not in ("monitor", "system"),
            )
            if not can_wake:
                blocked_targets[target_name] = str(t_block or t_state or "blocked")
                continue
            if clear_err:
                await eff_db.execute(
                    """
                    UPDATE swarm_members
                    SET state = CASE WHEN state = 'blocked' THEN 'waiting' ELSE state END,
                        block_reason = NULL,
                        updated_at = ?
                    WHERE swarm_id = ? AND name = ?
                    """,
                    (current, swarm_id, target_name),
                )
            async with eff_db.execute(
                """
                SELECT 1 FROM swarm_tasks
                WHERE swarm_id = ? AND member_name = ?
                  AND action IN ('spawn_worker', 'wake_worker', 'switch_model')
                  AND status IN ('queued', 'running')
                  AND expires_at > ?
                  AND task_id = (
                      SELECT active_task_id FROM swarm_members WHERE swarm_id = ? AND name = ?
                  )
                LIMIT 1
                """,
                (swarm_id, target_name, current, swarm_id, target_name),
            ) as cur:
                already_queued = await cur.fetchone() is not None
            if not already_queued:
                t_mem_clean = await _sanitize_legacy_polluted_member_workspace(
                    eff_db,
                    swarm_id,
                    t_mem,
                    str(swarm_row["repo_root"] or ""),
                )
                resolved_to = await _resolve_member_timeout_params(
                    eff_db,
                    swarm_id,
                    target_name,
                    explicit_overrides=(wake_param_overrides or {}).get(target_name),
                )
                resolved_req_drv = await _resolve_member_requested_driver(
                    eff_db,
                    swarm_id,
                    target_name,
                    str(t_mem_clean["driver"] or "paseo"),
                )
                await _enqueue_swarm_task(
                    eff_db,
                    bus,
                    swarm_id=swarm_id,
                    target_node=t_mem_clean["node_id"],
                    member_name=target_name,
                    action="wake_worker",
                    params=_build_wake_task_params(
                        t_mem_clean,
                        swarm_row,
                        since_seq=int(t_mem_clean["last_seen_seq"] or 0),
                        trigger_seq=next_seq,
                        channel=channel,
                        author=author,
                        timeout_overrides=resolved_to,
                        requested_driver=resolved_req_drv,
                    ),
                    now=current,
                    notify_immediately=False,
                )
                nodes_to_notify.add(str(t_mem["node_id"]))
                queued_targets.append(target_name)
        if wake_report is not None:
            wake_report["queued"] = queued_targets
            wake_report["blocked"] = blocked_targets

        async with eff_db.execute(
            "SELECT * FROM swarm_messages WHERE swarm_id = ? AND seq = ?",
            (swarm_id, next_seq),
        ) as cur:
            msg_row = await cur.fetchone()
        assert msg_row is not None
        return _serialize_message_row(msg_row)

    if _tx_db is not None:
        serialized = await _exec_in_tx(_tx_db)
        if _deferred_side_effects is not None:
            _deferred_side_effects.setdefault("nodes_to_notify", set()).update(nodes_to_notify)
            _deferred_side_effects.setdefault("ws_posts", []).append(
                {"message": serialized, "swarm_completed": closeout_swarm}
            )
            if closeout_swarm:
                _deferred_side_effects["closeout_swarm"] = True
        return serialized

    if lease_lock is not None and author == "coordinator" and kind != "brief" and "[done]" in text.lower():
        async with lease_lock:
            async with bus.write_lock:
                async with _savepoint_tx(db) as tx_db:
                    serialized = await _exec_in_tx(tx_db)
                    if closeout_swarm:
                        await release_leases_on_conn(
                            tx_db,
                            holder_prefix=f"swarm:{swarm_id}:",
                            actor="coordinator",
                            reason="swarm_completed",
                            now=current,
                            commit=False,
                        )
    else:
        async with bus.write_lock:
            async with _savepoint_tx(db) as tx_db:
                serialized = await _exec_in_tx(tx_db)
        if closeout_swarm and lease_lock is not None:
            await release_leases_for_holder(
                db,
                lease_lock,
                holder_prefix=f"swarm:{swarm_id}:",
                actor="coordinator",
                reason="swarm_completed",
                now=current,
            )

    for nid in nodes_to_notify:
        bus.notify_node(nid)
    bus.notify_swarm(swarm_id)
    await _broadcast_swarm_event(
        ws_manager,
        event="post",
        swarm_id=swarm_id,
        data={
            "message": serialized,
            "swarm_completed": closeout_swarm,
            "entered_merge_review": post_entered_merge_review,
        },
        now=current,
    )
    if transitioned_merge_review_member is not None:
        await _broadcast_swarm_event(
            ws_manager,
            event="member_state",
            swarm_id=swarm_id,
            data={
                "member": transitioned_merge_review_member,
                "source_seq": int(serialized["seq"]),
                "entered_merge_review": True,
            },
            now=current,
        )
    return serialized


def _is_milestone_msg(msg: dict[str, Any]) -> bool:
    return (
        int(msg.get("seq") or 0) == 1
        or msg.get("tag") in ("[epoch]", "[checkpoint]", "[done]", "[blocked]", "[merged]")
        or msg.get("kind") in ("epoch", "decision")
    )


def apply_message_byte_budget(
    messages: list[dict[str, Any]],
    *,
    max_bytes: int = DEFAULT_READ_MAX_BYTES,
    compact_seq: int = 0,
    protected_seqs: set[int] | None = None,
    tail_keep: int = DEFAULT_TAIL_KEEP_COUNT,
    viewer_member: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """对返回给 Agent 的消息列表施加响应总字节预算，防止百轮长 Loop 上下文爆炸。

    优先级：最新尾窗 / 触发帖 / #1 / 当前 [epoch] 基线 > 里程碑帖 > 中间旧长帖。
    被折叠的帖子保留前 240 字符并附 `read_board(seq=<seq>, full=true)` 展开提示。
    """
    if not messages or max_bytes <= 0:
        return messages, 0

    # 按完整紧凑 HTTP JSON 响应口径核算预算（预留顶层响应信封约 220 B）
    eff_budget = max(160, int(max_bytes) - 220)

    def _msg_wire_bytes(m_obj: dict[str, Any]) -> int:
        return _utf8_compact_json_bytes(m_obj) + 1

    out = [dict(m) for m in messages]
    byte_sizes = [_msg_wire_bytes(m) for m in out]
    total_bytes = sum(byte_sizes)
    if total_bytes <= eff_budget:
        return out, 0

    prot = set(protected_seqs or set())
    tail_start_idx = max(0, len(out) - max(1, tail_keep))
    tail_indices = set(range(tail_start_idx, len(out)))

    # 按折叠先后顺序排列候选索引：1) 非尾窗普通帖（从旧到新）-> 2) 非尾窗里程碑帖 -> 3) 较早的尾窗帖（保留最后 1 条尽量完整）
    tier_ordinary: list[int] = []
    tier_milestone: list[int] = []
    tier_tail_older: list[int] = []

    for idx, m in enumerate(out):
        s = int(m["seq"])
        if s == 1 or (compact_seq > 0 and s == compact_seq) or s in prot:
            if idx < len(out) - 1:
                tier_tail_older.append(idx)
            continue
        if idx in tail_indices:
            if idx < len(out) - 1:
                tier_tail_older.append(idx)
        elif _is_milestone_msg(m):
            tier_milestone.append(idx)
        else:
            tier_ordinary.append(idx)

    fold_order = [*tier_ordinary, *tier_milestone, *tier_tail_older]
    truncated_count = 0

    def _trim_mentions_preserving_viewer(raw_list: list[Any], cap: int) -> list[str]:
        clean = [str(x) for x in (raw_list or []) if str(x)]
        if len(clean) <= cap:
            return clean
        if viewer_member and viewer_member in clean:
            if cap <= 1:
                return [viewer_member]
            return [viewer_member, *[x for x in clean if x != viewer_member][: cap - 1]]
        return clean[:cap]

    def _fold_at(
        i: int,
        preview_chars: int = 240,
        force_refold: bool = False,
        compact_notice: bool = False,
    ) -> None:
        nonlocal total_bytes, truncated_count
        orig_body = str(messages[i].get("body") or "")
        cur_b = byte_sizes[i]
        was_trunc = bool(out[i].get("truncated"))
        min_extra = 16 if compact_notice else 90
        orig_meta_obj = messages[i].get("meta") or {}
        cur_meta_obj = out[i].get("meta") or {}
        orig_meta_b = _utf8_compact_json_bytes(orig_meta_obj) if orig_meta_obj else 2
        cur_meta_b = _utf8_compact_json_bytes(cur_meta_obj) if cur_meta_obj else 2
        meta_cap = 2 if compact_notice else 128
        cur_refs = list(out[i].get("refs") or [])
        refs_cap = 6 if compact_notice else 24
        cur_mentions = list(out[i].get("mentions") or [])
        mentions_cap = 3 if compact_notice else 12

        need_body_fold = ((not was_trunc) or force_refold) and (len(orig_body) > preview_chars + min_extra)
        need_meta_fold = cur_meta_b > meta_cap
        need_refs_fold = len(cur_refs) > refs_cap
        need_mentions_fold = len(cur_mentions) > mentions_cap
        if not (need_body_fold or need_meta_fold or need_refs_fold or need_mentions_fold):
            return

        orig_mentions_b = _utf8_compact_json_bytes(messages[i].get("mentions") or [])
        raw_body_b = len(orig_body.encode("utf-8", errors="replace"))
        orig_total_b = int(
            out[i].get("original_bytes")
            or (
                raw_body_b
                + (orig_meta_b if orig_meta_b > 2 else 0)
                + (orig_mentions_b if need_mentions_fold else 0)
            )
        )
        seq_num = out[i]["seq"]
        cand_obj = dict(out[i])
        if viewer_member and (viewer_member in (messages[i].get("mentions") or []) or bool(out[i].get("targeted_viewer"))):
            cand_obj["targeted_viewer"] = True
        if need_meta_fold:
            cand_obj["meta"] = {}
        if need_refs_fold:
            cand_obj["refs"] = cur_refs[:refs_cap]
        if need_mentions_fold:
            cand_obj["mentions"] = _trim_mentions_preserving_viewer(cur_mentions, mentions_cap)
        if need_body_fold:
            if compact_notice:
                folded = f"{orig_body[:preview_chars].rstrip()}…[#{seq_num} {orig_total_b}B read_board(seq={seq_num},full=true)]"
            else:
                folded = (
                    f"{orig_body[:preview_chars].rstrip()} ... "
                    f"[长帖已按预算折叠 ({orig_total_b}B)，调用 read_board(seq={seq_num}, full=true) 查看全文]"
                )
            cand_obj["body"] = folded
        elif (need_meta_fold or need_refs_fold or need_mentions_fold) and not was_trunc:
            cur_body_str = str(cand_obj.get("body") or "").rstrip()
            if compact_notice:
                cand_obj["body"] = f"{cur_body_str[:max(16, preview_chars)]} [#{seq_num} {orig_total_b}B -> read_board(seq={seq_num},full=true)]"
            else:
                cand_obj["body"] = (
                    f"{cur_body_str} ... "
                    f"[附加元数据/收件人列表已按预算折叠 ({orig_total_b}B)，调用 read_board(seq={seq_num}, full=true) 查看完整内容]"
                )
        cand_obj["truncated"] = True
        cand_obj["original_bytes"] = orig_total_b
        new_b = _msg_wire_bytes(cand_obj)
        if new_b < cur_b:
            out[i] = cand_obj
            total_bytes -= (cur_b - new_b)
            byte_sizes[i] = new_b
            if not was_trunc:
                truncated_count += 1

    for idx in fold_order:
        if total_bytes <= eff_budget:
            break
        _fold_at(idx, preview_chars=240)

    # 二次收紧：当消息条数较多且调用方设置了紧凑 max_bytes 时，将较早帖预览进一步收紧至 64 字符以严格守住总字节上限
    if total_bytes > eff_budget:
        for idx in fold_order:
            if total_bytes <= eff_budget:
                break
            _fold_at(idx, preview_chars=64, force_refold=True)

    # 三次收紧：针对大量中等长度（如 60 条 140 汉字）受保护未读点名帖，逐条压缩为 16 字预览 + `#seq` 精准展开指引，绝不静默丢楼
    if total_bytes > eff_budget:
        all_indices_oldest_first = [*fold_order, *[i for i in range(len(out)) if i not in set(fold_order)]]
        for idx in all_indices_oldest_first:
            if total_bytes <= eff_budget:
                break
            _fold_at(idx, preview_chars=16, force_refold=True, compact_notice=True)

    # 极端兜底：单条巨型帖或大量点名信封开销仍超预算时，先按剩余预算收紧尾帖，再将较早批次合并为带完整 #seq 清单的可恢复索引条目
    if total_bytes > eff_budget and out:
        last_idx = len(out) - 1
        other_bytes = total_bytes - byte_sizes[last_idx]
        avail_for_last = max(16, (eff_budget - other_bytes - 220) // 3)
        _fold_at(last_idx, preview_chars=avail_for_last, force_refold=True, compact_notice=True)

    if total_bytes > eff_budget and len(out) > 1:
        keep_head = 0
        if eff_budget >= 1400:
            while keep_head < len(out) - 2:
                head_seq_i = int(out[keep_head]["seq"])
                if head_seq_i == 1 or (compact_seq > 0 and head_seq_i == compact_seq):
                    keep_head += 1
                    continue
                if (
                    keep_head < 3
                    and _is_milestone_msg(out[keep_head])
                    and byte_sizes[keep_head] <= 340
                ):
                    keep_head += 1
                    continue
                break

        coalesced_seqs: list[int] = []
        coalesced_mentions: list[str] = []
        coalesced_mention_seqs: list[int] = []
        has_synth = False
        tight_budget = eff_budget < 1400

        def _build_synth_msg(template_msg: dict[str, Any], *, ultra_compact: bool = False) -> dict[str, Any]:
            max_listed = 12 if ultra_compact else 64
            # 优先列出含 @mention / 受保护触发楼层，确保被合并的点名楼层绝不丢失可寻址索引
            if len(coalesced_seqs) <= max_listed:
                shown_seqs = list(coalesced_seqs)
            else:
                prio = [s for s in coalesced_mention_seqs if s in set(coalesced_seqs)]
                if len(prio) >= max_listed:
                    shown_seqs = prio[:max_listed]
                else:
                    rem_slots = max_listed - len(prio)
                    prio_set = set(prio)
                    others = [s for s in coalesced_seqs if s not in prio_set][:rem_slots]
                    shown_seqs = sorted(set(prio + others))
            shown_set = set(shown_seqs)
            unindexed_mentions = [s for s in coalesced_mention_seqs if s not in shown_set]
            seq_csv = ",".join(f"#{s}" for s in shown_seqs)
            if len(shown_seqs) < len(coalesced_seqs):
                seq_csv += f"..#{coalesced_seqs[-1]}({len(coalesced_seqs)}p)"
            if ultra_compact:
                idx_body = f"[#{coalesced_seqs[0]}..#{coalesced_seqs[-1]} ({len(coalesced_seqs)}p): {seq_csv} -> read_board(seq=N,full=true)]"
            else:
                mention_hint = (
                    f"（含点名 #{','.join(str(s) for s in coalesced_mention_seqs[:24])}{'...' if len(coalesced_mention_seqs) > 24 else ''}）"
                    if coalesced_mention_seqs
                    else ""
                )
                idx_body = (
                    f"[#{coalesced_seqs[0]}..#{coalesced_seqs[-1]} 共 {len(coalesced_seqs)} 条消息已按预算折叠索引{mention_hint}: "
                    f"{seq_csv}；请调用 read_board(seq=<N>, full=true) 或分段 read_board(since={max(0, coalesced_seqs[0] - 1)}, limit=15) 读取]"
                )
            synth_meta: dict[str, Any] = {}
            if coalesced_mention_seqs:
                synth_meta["coalesced_mention_seqs"] = list(coalesced_mention_seqs)
            if unindexed_mentions:
                synth_meta["unindexed_mention_seqs"] = unindexed_mentions
            return {
                "swarm_id": template_msg.get("swarm_id"),
                "seq": coalesced_seqs[0],
                "channel": template_msg.get("channel", "main"),
                "author": "system",
                "kind": "digest",
                "tag": None,
                "mentions": _trim_mentions_preserving_viewer(coalesced_mentions, 3 if ultra_compact else 24),
                "refs": shown_seqs[: (6 if ultra_compact else 24)],
                "body": idx_body,
                "truncated": True,
                "coalesced_seqs": list(coalesced_seqs),
                "coalesced_mention_seqs": list(coalesced_mention_seqs),
                "meta": {} if ultra_compact else synth_meta,
                "created_at": template_msg.get("created_at", 0),
            }

        def _absorb_popped(popped: dict[str, Any]) -> None:
            nonlocal truncated_count
            p_seqs = [int(x) for x in (popped.get("coalesced_seqs") or [int(popped["seq"])])]
            coalesced_seqs.extend(p_seqs)
            for mn in (popped.get("mentions") or []):
                mn_s = str(mn)
                if mn_s and mn_s not in coalesced_mentions:
                    coalesced_mentions.append(mn_s)
            sub_m_seqs = popped.get("coalesced_mention_seqs")
            if isinstance(sub_m_seqs, list) and sub_m_seqs:
                for ms in sub_m_seqs:
                    ms_i = int(ms)
                    if ms_i not in coalesced_mention_seqs:
                        coalesced_mention_seqs.append(ms_i)
            elif (popped.get("mentions") or []) or (int(popped["seq"]) in prot):
                p_s0 = int(popped["seq"])
                if p_s0 not in coalesced_mention_seqs:
                    coalesced_mention_seqs.append(p_s0)
            truncated_count += 0 if popped.get("truncated") else 1

        last_template: dict[str, Any] = dict(out[keep_head])
        while total_bytes > eff_budget and len(out) - keep_head > (2 if has_synth else 1):
            if has_synth:
                out.pop(keep_head)
                total_bytes -= byte_sizes.pop(keep_head)
                has_synth = False
            popped = out.pop(keep_head)
            last_template = popped
            total_bytes -= byte_sizes.pop(keep_head)
            _absorb_popped(popped)
            synth = _build_synth_msg(last_template, ultra_compact=tight_budget)
            idx_b = _msg_wire_bytes(synth)
            out.insert(keep_head, synth)
            byte_sizes.insert(keep_head, idx_b)
            total_bytes += idx_b
            has_synth = True
            if total_bytes <= eff_budget:
                break

        # 极小预算硬上限兜底（如 max_bytes=1024）：释放前置保留头并将剩余全部压入单条紧凑索引或极短尾预览，确保总响应严格 <= max_bytes
        if total_bytes > eff_budget:
            if has_synth:
                out.pop(keep_head)
                total_bytes -= byte_sizes.pop(keep_head)
                has_synth = False
            while keep_head > 0 and total_bytes > eff_budget and len(out) > 1:
                popped_h = out.pop(0)
                last_template = popped_h
                total_bytes -= byte_sizes.pop(0)
                keep_head -= 1
                _absorb_popped(popped_h)
            while len(out) > 1:
                cand_synth = _build_synth_msg(last_template, ultra_compact=True) if coalesced_seqs else None
                cand_s_b = _msg_wire_bytes(cand_synth) if cand_synth is not None else 0
                if total_bytes + cand_s_b <= eff_budget:
                    break
                popped_m = out.pop(0)
                last_template = popped_m
                total_bytes -= byte_sizes.pop(0)
                _absorb_popped(popped_m)
            # 对最后保留的 1 条消息进一步收紧正文与元数据至预算以内
            if out:
                tail_i = len(out) - 1
                t_orig_meta_b = _utf8_compact_json_bytes(out[tail_i].get("meta") or {})
                t_orig_b = int(
                    out[tail_i].get("original_bytes")
                    or (
                        len(str(out[tail_i].get("body") or "").encode("utf-8", errors="replace"))
                        + (t_orig_meta_b if t_orig_meta_b > 2 else 0)
                    )
                )
                t_seq_n = int(out[tail_i]["seq"])
                cand_tail = dict(out[tail_i])
                if viewer_member and (viewer_member in (out[tail_i].get("mentions") or []) or bool(out[tail_i].get("targeted_viewer"))):
                    cand_tail["targeted_viewer"] = True
                cand_tail["meta"] = {}
                cand_tail["refs"] = list(cand_tail.get("refs") or [])[:4]
                cand_tail["mentions"] = _trim_mentions_preserving_viewer(list(cand_tail.get("mentions") or []), 2)
                cand_tail["body"] = f"[#{t_seq_n} {t_orig_b}B -> read_board(seq={t_seq_n},full=true)]"
                cand_tail["truncated"] = True
                cand_tail["original_bytes"] = t_orig_b
                nt_b = _msg_wire_bytes(cand_tail)
                if nt_b < byte_sizes[tail_i]:
                    was_t = bool(out[tail_i].get("truncated"))
                    total_bytes -= (byte_sizes[tail_i] - nt_b)
                    out[tail_i] = cand_tail
                    byte_sizes[tail_i] = nt_b
                    if not was_t:
                        truncated_count += 1
            if coalesced_seqs:
                cand_synth2 = _build_synth_msg(last_template, ultra_compact=True)
                cand_s2_b = _msg_wire_bytes(cand_synth2)
                if total_bytes + cand_s2_b > eff_budget and out:
                    # 连 2 条 JSON 信封都放不下时，将最后 1 条也并入单条完整索引信封
                    popped_last = out.pop(0)
                    last_template = popped_last
                    total_bytes -= byte_sizes.pop(0)
                    _absorb_popped(popped_last)
                    cand_synth2 = _build_synth_msg(last_template, ultra_compact=True)
                    cand_s2_b = _msg_wire_bytes(cand_synth2)
                out.insert(0, cand_synth2)
                byte_sizes.insert(0, cand_s2_b)
                total_bytes += cand_s2_b
                if total_bytes > eff_budget:
                    # 最终截断过长 seq_csv 使单条索引信封亦严格 <= eff_budget
                    short_csv = f"#{coalesced_seqs[0]}..#{coalesced_seqs[-1]}({len(coalesced_seqs)}p)"
                    out[0] = {
                        **out[0],
                        "mentions": _trim_mentions_preserving_viewer(list(out[0].get("mentions") or []), 2),
                        "refs": coalesced_seqs[:6],
                        "coalesced_seqs": coalesced_seqs[:6],
                        "coalesced_mention_seqs": coalesced_mention_seqs[:6],
                        "meta": {},
                        "body": f"[{short_csv} -> read_board(seq=N,full=true)]",
                    }
                    byte_sizes[0] = _msg_wire_bytes(out[0])
                    total_bytes = sum(byte_sizes)

    return out, truncated_count


async def query_visible_messages_smart(
    db: aiosqlite.Connection,
    *,
    swarm_id: str,
    since: int = 0,
    seq: int | None = None,
    channel: str | None = None,
    member_name: str | None = None,
    mentions_only: bool = False,
    limit: int = 80,
    max_bytes: int | None = DEFAULT_READ_MAX_BYTES,
    full: bool = False,
    protected_seqs: set[int] | None = None,
    mode: str = "auto",
) -> dict[str, Any]:
    async with read_db_scope(db) as rdb:
        return await _query_visible_messages_smart_on_conn(
            rdb,
            swarm_id=swarm_id,
            since=since,
            seq=seq,
            channel=channel,
            member_name=member_name,
            mentions_only=mentions_only,
            limit=limit,
            max_bytes=max_bytes,
            full=full,
            protected_seqs=protected_seqs,
            mode=mode,
        )


async def _query_visible_messages_smart_on_conn(
    db: aiosqlite.Connection,
    *,
    swarm_id: str,
    since: int = 0,
    seq: int | None = None,
    channel: str | None = None,
    member_name: str | None = None,
    mentions_only: bool = False,
    limit: int = 80,
    max_bytes: int | None = DEFAULT_READ_MAX_BYTES,
    full: bool = False,
    protected_seqs: set[int] | None = None,
    mode: str = "auto",
) -> dict[str, Any]:
    """智能长 Loop 安全黑板读取器：支持单楼层全文读取、`compact_seq` 阶段截断、跨阶段未消费 @mention 保留与总字节预算折叠。"""
    swarm_row = await _require_swarm_row(db, swarm_id)
    sdict = _serialize_swarm_row(swarm_row)
    head_seq = int(sdict["head_seq"])
    compact_seq = int(sdict["compact_seq"])
    eff_limit = max(1, min(int(limit), 500))
    norm_mode = (mode or "auto").strip().lower()
    is_delta_read = (norm_mode == "delta") or (norm_mode != "cold" and int(since) > 0)

    allowed_channels: set[str] | None = None
    mem_last_seen: int | None = None
    if member_name:
        async with db.execute(
            "SELECT last_seen_seq, channels_json FROM swarm_members WHERE swarm_id = ? AND name = ?",
            (swarm_id, member_name),
        ) as cur:
            mrow = await cur.fetchone()
        if mrow is not None:
            mem_last_seen = int(mrow["last_seen_seq"] or 0)
            if not (channel and channel != "*") and member_name not in ("coordinator", "human", "narrator", "monitor"):
                ch_list = _safe_json_loads(mrow["channels_json"], ["main"])
                allowed_channels = {"main", *(str(c) for c in ch_list)}
    if channel and channel != "*":
        allowed_channels = {channel}

    def _is_visible(msg: dict[str, Any]) -> bool:
        if mentions_only and member_name:
            return member_name in msg["mentions"]
        if allowed_channels is not None and msg["channel"] not in allowed_channels:
            if not (member_name and member_name in msg["mentions"]):
                return False
        return True

    # 1. 指定楼层精准读取 (seq=<N>)
    if seq is not None:
        async with db.execute(
            "SELECT * FROM swarm_messages WHERE swarm_id = ? AND seq = ?",
            (swarm_id, int(seq)),
        ) as cur:
            one_row = await cur.fetchone()
        single_list: list[dict[str, Any]] = []
        if one_row is not None:
            m_one = _serialize_message_row(one_row)
            if _is_visible(m_one):
                single_list.append(m_one)
        trunc_cnt = 0
        if not full and max_bytes is not None and single_list:
            single_list, trunc_cnt = apply_message_byte_budget(
                single_list,
                max_bytes=max_bytes,
                compact_seq=compact_seq,
                tail_keep=1,
                viewer_member=member_name,
            )
        return {
            "head_seq": head_seq,
            "compact_seq": compact_seq,
            "messages": single_list,
            "omitted_count": 0,
            "budget_truncated_count": trunc_cnt,
        }

    # 2. full=True 完整历史模式（供 Web 看板或显式全量导出，不截断阶段水位也不做字节折叠）
    if full:
        async with db.execute(
            """
            SELECT * FROM swarm_messages
            WHERE swarm_id = ? AND seq > ?
            ORDER BY seq ASC
            LIMIT ?
            """,
            (swarm_id, int(since), eff_limit),
        ) as cur:
            f_rows = await cur.fetchall()
        vis_full = [m for m in (_serialize_message_row(r) for r in f_rows) if _is_visible(m)]
        return {
            "head_seq": head_seq,
            "compact_seq": compact_seq,
            "messages": vis_full,
            "omitted_count": 0,
            "budget_truncated_count": 0,
        }

    # 3. Agent 默认防爆模式：
    #    - 若 since == 0 且存在阶段归档水位线 compact_seq > 0，则自动从 compact_seq 起算（并置顶保留 #1 初始目标帖）
    #    - 采用 ORDER BY seq DESC 拉取最新尾窗，杜绝超过 limit 楼后“读旧漏新”，并置顶合并关键里程碑帖
    #    - 对非主控后台 Worker 默认剥离 [stall] 巡检噪音；对主控自动折叠历史旧 [stall]，最多仅保留最新 1 条
    is_worker_reader = bool(
        member_name and member_name not in ("coordinator", "human", "narrator", "monitor")
    )
    eff_floor_exclusive = int(since)
    pre_compact_unread_mentions: list[dict[str, Any]] = []
    if not is_delta_read and int(since) == 0 and compact_seq > 1:
        eff_floor_exclusive = compact_seq - 1
        async with db.execute(
            "SELECT COUNT(*) AS cnt FROM swarm_messages WHERE swarm_id = ? AND seq > 0 AND seq <= ?",
            (swarm_id, eff_floor_exclusive),
        ) as cur_cnt:
            r_cnt = await cur_cnt.fetchone()
            pre_compact_count = max(0, int(r_cnt["cnt"] or 0) - 1) if r_cnt else 0
        async with db.execute(
            "SELECT * FROM swarm_messages WHERE swarm_id = ? AND (seq = 1 OR seq > ?) ORDER BY seq ASC",
            (swarm_id, eff_floor_exclusive),
        ) as cur:
            all_since_rows = await cur.fetchall()
        # 跨阶段保护：若成员尚有早于 compact_seq 的未消费 @mention 指令帖 (seq > mem_last_seen)，绝不能被 compact 吞掉
        if (
            member_name
            and member_name not in ("human", "narrator", "monitor")
            and mem_last_seen is not None
            and mem_last_seen < eff_floor_exclusive
        ):
            async with db.execute(
                "SELECT * FROM swarm_messages WHERE swarm_id = ? AND seq > ? AND seq <= ? ORDER BY seq ASC",
                (swarm_id, mem_last_seen, eff_floor_exclusive),
            ) as cur_um:
                for ur in await cur_um.fetchall():
                    um = _serialize_message_row(ur)
                    if (
                        int(um["seq"]) != 1
                        and _is_visible(um)
                        and not _is_monitor_stall_msg(um)
                        and member_name in (um.get("mentions") or [])
                    ):
                        pre_compact_unread_mentions.append(um)
    else:
        pre_compact_count = 0
        async with db.execute(
            "SELECT * FROM swarm_messages WHERE swarm_id = ? AND seq > ? ORDER BY seq ASC",
            (swarm_id, int(since)),
        ) as cur:
            all_since_rows = await cur.fetchall()

    # 严格仅按 author=='monitor' 且 kind=='stall' 识别巡检帖，绝不误伤正文中提及 `[stall]` 字样的普通业务帖
    all_visible_since = [m for m in (_serialize_message_row(r) for r in all_since_rows) if _is_visible(m)]
    if is_worker_reader and not mentions_only:
        all_visible_since = [
            m for m in all_visible_since
            if not _is_monitor_stall_msg(m)
        ]
    total_visible_since = len(all_visible_since) + pre_compact_count

    # 过滤掉早于 compact_seq 的陈旧非基线轮次（仅限非增量冷读模式）
    active_epoch_msgs = [
        m for m in all_visible_since if int(m["seq"]) > eff_floor_exclusive
    ]
    if not is_worker_reader and active_epoch_msgs:
        stall_seqs = [
            int(m["seq"])
            for m in active_epoch_msgs
            if _is_monitor_stall_msg(m)
        ]
        if len(stall_seqs) > 1:
            keep_latest_stall = stall_seqs[-1]
            active_epoch_msgs = [
                m
                for m in active_epoch_msgs
                if not (_is_monitor_stall_msg(m) and int(m["seq"]) != keep_latest_stall)
            ]

    eff_tail_limit = eff_limit
    if (
        is_worker_reader
        and not is_delta_read
        and int(since) == 0
        and (head_seq - max(1, compact_seq)) >= COMPACTION_RECOMMEND_SPAN
    ):
        eff_tail_limit = min(eff_limit, UNCOMPACTED_WORKER_TAIL_LIMIT)

    # 选取最新尾窗 + 强制置顶 #1、当前阶段基线 compact_seq、显式触发帖 protected_seqs 与所有未消费 @mention 指令帖
    eff_protected: set[int] = {int(s) for s in (protected_seqs or set()) if int(s) > 0}
    by_seq_all: dict[int, dict[str, Any]] = {int(m["seq"]): m for m in all_visible_since}
    for um in pre_compact_unread_mentions:
        um_seq = int(um["seq"])
        by_seq_all[um_seq] = um
        eff_protected.add(um_seq)

    for p_seq in list(eff_protected):
        if p_seq not in by_seq_all:
            async with db.execute(
                "SELECT * FROM swarm_messages WHERE swarm_id = ? AND seq = ?",
                (swarm_id, p_seq),
            ) as cur_ps:
                p_row = await cur_ps.fetchone()
            if p_row is not None:
                m_p = _serialize_message_row(p_row)
                if _is_visible(m_p):
                    by_seq_all[p_seq] = m_p

    must_pin_seqs: set[int] = {ps for ps in eff_protected if ps in by_seq_all}
    if int(since) == 0:
        if 1 in by_seq_all:
            must_pin_seqs.add(1)
            eff_protected.add(1)
        if compact_seq > 1 and compact_seq in by_seq_all:
            must_pin_seqs.add(compact_seq)
            eff_protected.add(compact_seq)

    if member_name and member_name not in ("human", "narrator", "monitor"):
        mention_hits = [
            int(m["seq"])
            for m in active_epoch_msgs
            if member_name in (m.get("mentions") or [])
        ]
        if is_delta_read:
            chosen_mentions = mention_hits
        else:
            unread_floor = mem_last_seen if mem_last_seen is not None else 0
            unread_hits = [s for s in mention_hits if s > unread_floor]
            read_hits = [s for s in mention_hits if s <= unread_floor][-8:]
            chosen_mentions = sorted(set(read_hits + unread_hits))
        for ms_seq in chosen_mentions:
            must_pin_seqs.add(ms_seq)
            eff_protected.add(ms_seq)

    selected_by_seq: dict[int, dict[str, Any]] = {
        s: by_seq_all[s] for s in must_pin_seqs if s in by_seq_all
    }
    tail_budget = max(0, eff_tail_limit - len([s for s in selected_by_seq if s > eff_floor_exclusive]))
    if not is_delta_read and int(since) == 0:
        tail_slice = (
            active_epoch_msgs[-eff_tail_limit:]
            if eff_tail_limit < len(active_epoch_msgs)
            else list(active_epoch_msgs)
        )
        for m in tail_slice:
            selected_by_seq[int(m["seq"])] = m
    else:
        for m in reversed(active_epoch_msgs):
            s_no = int(m["seq"])
            if s_no in selected_by_seq:
                continue
            if tail_budget <= 0:
                break
            selected_by_seq[s_no] = m
            tail_budget -= 1

    # 补齐当前阶段（或增量区间）内被尾窗截断掉的最近 8 条里程碑帖（绝不挤掉已固定的 #1 / compact_seq / trigger_seq / 未读点名）
    if (not is_delta_read and int(since) == 0) or len(selected_by_seq) < eff_tail_limit:
        pinned_milestones = [
            m for m in active_epoch_msgs if _is_milestone_msg(m) and int(m["seq"]) not in selected_by_seq
        ][-8:]
        for pm in pinned_milestones:
            if is_delta_read and len(selected_by_seq) >= max(eff_tail_limit, len(must_pin_seqs)):
                break
            selected_by_seq[int(pm["seq"])] = pm

    merged_msgs = [selected_by_seq[k] for k in sorted(selected_by_seq.keys())]
    omitted_count = max(0, total_visible_since - len(merged_msgs))

    trunc_cnt = 0
    if max_bytes is not None and max_bytes > 0:
        merged_msgs, trunc_cnt = apply_message_byte_budget(
            merged_msgs,
            max_bytes=max_bytes,
            compact_seq=compact_seq,
            protected_seqs=eff_protected,
            viewer_member=member_name,
        )

    return {
        "head_seq": head_seq,
        "compact_seq": compact_seq,
        "messages": merged_msgs,
        "omitted_count": omitted_count,
        "budget_truncated_count": trunc_cnt,
    }


async def query_visible_messages(
    db: aiosqlite.Connection,
    *,
    swarm_id: str,
    since: int = 0,
    channel: str | None = None,
    member_name: str | None = None,
    mentions_only: bool = False,
    limit: int = 200,
) -> tuple[int, list[dict[str, Any]]]:
    """向后兼容包装：返回 `(head_seq, messages)`。"""
    res = await query_visible_messages_smart(
        db,
        swarm_id=swarm_id,
        since=since,
        channel=channel,
        member_name=member_name,
        mentions_only=mentions_only,
        limit=limit,
        max_bytes=None,
        full=True,
    )
    return int(res["head_seq"]), list(res["messages"])


async def create_swarm_impl(
    request: Request,
    payload: SwarmCreateRequest,
    *,
    created_by: str,
    default_home_node: str,
) -> dict[str, Any]:
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    ws_manager: ConnectionManager | None = getattr(request.app.state, "ws_manager", None)
    now = int(time.time())

    home_node = (payload.home_node or "").strip() or default_home_node
    swarm_id = f"swm_{uuid4().hex[:12]}"
    coord_family = infer_model_family(payload.coordinator_model, payload.coordinator_agent_kind)
    coord_model = payload.coordinator_model.strip() or f"{payload.coordinator_agent_kind}/coordinator"

    async with bus.write_lock:
        await db.execute(
            """
            INSERT INTO swarms (
                swarm_id, title, project, repo_root, home_node,
                base_branch, base_commit, merge_policy, model_routing,
                status, head_seq, last_activity_at, last_stall_seq,
                created_by, created_at, closed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 0, ?, 0, ?, ?, NULL)
            """,
            (
                swarm_id,
                payload.title.strip(),
                payload.project.strip(),
                payload.repo_root.strip(),
                home_node,
                payload.base_branch.strip(),
                payload.base_commit.strip(),
                payload.merge_policy,
                payload.model_routing,
                now,
                created_by,
                now,
            ),
        )
        await db.execute(
            """
            INSERT INTO swarm_channels (swarm_id, channel, topic, archived, created_by, created_at)
            VALUES (?, 'main', 'Cross-area decisions, shared contracts & final results', 0, 'coordinator', ?)
            """,
            (swarm_id, now),
        )
        await db.execute(
            """
            INSERT INTO swarm_members (
                swarm_id, name, node_id, agent_kind, driver, provider_model, model_family,
                role, workspace_mode, owned_paths_json, channels_json, lease_ids_json,
                state, last_seen_seq, heartbeat_at, added_by, created_at, updated_at
            ) VALUES (?, 'coordinator', ?, ?, ?, ?, ?, 'coordinator', 'inherit', '[]', '["main"]', '[]', 'waiting', 0, ?, ?, ?, ?)
            """,
            (
                swarm_id,
                home_node,
                payload.coordinator_agent_kind,
                payload.coordinator_driver,
                coord_model,
                coord_family,
                now,
                created_by,
                now,
                now,
            ),
        )
        await db.commit()

    detail = await get_swarm_detail_impl(db, swarm_id)
    await _broadcast_swarm_event(
        ws_manager,
        event="swarm_status",
        swarm_id=swarm_id,
        data={"swarm": detail["swarm"]},
        now=now,
    )
    return detail


def _utf8_compact_json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="replace"))


def _fold_channels_for_compact(
    channels: list[dict[str, Any]],
    *,
    topic_char_cap: int = 72,
    max_channels: int | None = None,
) -> tuple[list[dict[str, Any]], bool, int]:
    any_topic_folded = False
    total_ch = len(channels)
    subset = channels[:max_channels] if (max_channels is not None and total_ch > max_channels) else list(channels)
    trunc_ch = max(0, total_ch - len(subset))
    out: list[dict[str, Any]] = []
    for ch in subset:
        c_copy = dict(ch)
        raw_t = str(c_copy.get("topic") or "")
        if len(raw_t) > topic_char_cap:
            c_copy["topic"] = (f"{raw_t[:topic_char_cap]}...({len(raw_t)}c)" if topic_char_cap > 0 else "")
            c_copy["topic_folded"] = True
            any_topic_folded = True
        out.append(c_copy)
    return out, any_topic_folded, trunc_ch


def _fold_single_member_for_budget(member_dict: dict[str, Any], *, aggressive: bool = False) -> bool:
    changed = False
    if member_dict.get("log_tail"):
        keep_lines = 1
        line_cap = 48 if aggressive else 72
        member_dict["log_tail"] = [str(ln)[:line_cap] for ln in member_dict["log_tail"][-keep_lines:]]
        member_dict["log_tail_folded"] = True
        changed = True
    ds = member_dict.get("diff_stat")
    if isinstance(ds, dict) and isinstance(ds.get("sample_files"), list) and len(ds["sample_files"]) > 1:
        extra = len(ds["sample_files"]) - 1
        ds["sample_files"] = [str(f)[:48] for f in ds["sample_files"][:1]]
        ds["truncated_files"] = int(ds.get("truncated_files") or 0) + extra
        changed = True
    elif isinstance(ds, dict) and isinstance(ds.get("sample_files"), list) and ds["sample_files"]:
        f0 = str(ds["sample_files"][0])
        if len(f0) > 48:
            ds["sample_files"] = [f"{f0[:22]}...{f0[-20:]}"]
            changed = True
    oos = member_dict.get("out_of_scope_files")
    if isinstance(oos, list) and oos:
        if len(oos) > 1 or len(str(oos[0])) > 48:
            member_dict["out_of_scope_files"] = [str(oos[0])[:48]]
            member_dict["out_of_scope_folded"] = True
            changed = True
    owned = member_dict.get("owned_paths")
    if isinstance(owned, list) and owned:
        total_owned = len(owned) + int(member_dict.get("owned_paths_more") or 0)
        keep_cnt = 1 if aggressive else min(2, len(owned))
        path_cap = 44 if aggressive else 64
        new_owned: list[str] = []
        folded_any = len(owned) > keep_cnt
        for p_raw in owned[:keep_cnt]:
            ps = str(p_raw)
            if len(ps) > path_cap:
                half = max(12, (path_cap - 10) // 2)
                ps = f"{ps[:half]}...{ps[-half:]}({len(ps)}c)"
                folded_any = True
            new_owned.append(ps)
        if folded_any:
            member_dict["owned_paths"] = new_owned
            rem_owned = max(0, total_owned - len(new_owned))
            if rem_owned > 0:
                member_dict["owned_paths_more"] = rem_owned
            member_dict["owned_paths_folded"] = True
            changed = True
    return changed


def _enforce_compact_payload_budget(
    payload: dict[str, Any],
    *,
    max_bytes: int,
    sync_page_cb: Any = None,
) -> dict[str, Any]:
    if max_bytes <= 0 or _utf8_compact_json_bytes(payload) <= max_bytes:
        return payload

    payload.pop("roster_markdown", None)
    if _utf8_compact_json_bytes(payload) <= max_bytes:
        return payload

    if isinstance(payload.get("channels"), list) and payload["channels"]:
        folded_ch, did_fold, trunc_cnt = _fold_channels_for_compact(
            payload["channels"],
            topic_char_cap=24,
            max_channels=6,
        )
        payload["channels"] = folded_ch
        if did_fold or trunc_cnt > 0:
            payload["expand_channels_hint"] = "swarm(action='channel', op='list')"
        if trunc_cnt > 0:
            payload["channels_truncated_count"] = int(payload.get("channels_truncated_count") or 0) + trunc_cnt
        if _utf8_compact_json_bytes(payload) > max_bytes:
            folded_ch2, _, extra_trunc = _fold_channels_for_compact(
                payload["channels"],
                topic_char_cap=0,
                max_channels=4,
            )
            payload["channels"] = folded_ch2
            payload["expand_channels_hint"] = "swarm(action='channel', op='list')"
            if extra_trunc > 0:
                payload["channels_truncated_count"] = int(payload.get("channels_truncated_count") or 0) + extra_trunc

    members_list = payload.get("members")
    receipts_list = payload.get("posted_brief_receipts")
    while _utf8_compact_json_bytes(payload) > max_bytes and (
        (isinstance(members_list, list) and len(members_list) > 1)
        or (isinstance(receipts_list, list) and len(receipts_list) > 1)
    ):
        if isinstance(members_list, list) and len(members_list) > 1 and (
            not isinstance(receipts_list, list) or len(members_list) >= len(receipts_list)
        ):
            members_list.pop()
            if isinstance(receipts_list, list) and len(receipts_list) > len(members_list):
                receipts_list.pop()
        elif isinstance(receipts_list, list) and len(receipts_list) > 1:
            receipts_list.pop()
        else:
            break
        if callable(sync_page_cb):
            sync_page_cb()

    if _utf8_compact_json_bytes(payload) > max_bytes and isinstance(members_list, list) and members_list:
        m0 = members_list[0]
        if _fold_single_member_for_budget(m0, aggressive=False):
            payload["expand_member_hint"] = f"swarm(action='status', name='{m0.get('name')}', verbose=true)"
        if _utf8_compact_json_bytes(payload) > max_bytes:
            if _fold_single_member_for_budget(m0, aggressive=True):
                payload["expand_member_hint"] = f"swarm(action='status', name='{m0.get('name')}', verbose=true)"

    if _utf8_compact_json_bytes(payload) > max_bytes:
        sw_obj = payload.get("swarm")
        if isinstance(sw_obj, dict):
            folded_sw = False
            for fld, cap in (("title", 48), ("project", 36), ("repo_root", 64), ("compaction_hint", 72)):
                val = str(sw_obj.get(fld) or "")
                if len(val) > cap:
                    half = max(10, (cap - 10) // 2)
                    sw_obj[fld] = f"{val[:half]}...{val[-half:]}({len(val)}c)"
                    folded_sw = True
            if folded_sw:
                sw_obj["metadata_folded"] = True
                payload["expand_swarm_hint"] = "swarm(action='status', verbose=true)"
        if isinstance(payload.get("compaction_hint"), str) and len(payload["compaction_hint"]) > 72:
            payload["compaction_hint"] = f"{payload['compaction_hint'][:64]}..."
    return payload


async def get_swarm_detail_impl(
    db: aiosqlite.Connection,
    swarm_id: str,
    *,
    include_patches: bool = True,
    message_limit: int = 200,
    bus: SwarmEventBus | None = None,
    compact: bool = False,
    verbose: bool = False,
    include_retired: bool | None = None,
    target_member: str | None = None,
    member_offset: int = 0,
    max_compact_bytes: int = 3800,
) -> dict[str, Any]:
    async with read_db_scope(db) as rdb:
        return await _get_swarm_detail_on_conn(
            rdb,
            swarm_id,
            include_patches=include_patches,
            message_limit=message_limit,
            bus=bus,
            compact=compact,
            verbose=verbose,
            include_retired=include_retired,
            target_member=target_member,
            member_offset=member_offset,
            max_compact_bytes=max_compact_bytes,
        )


async def _get_swarm_detail_on_conn(
    db: aiosqlite.Connection,
    swarm_id: str,
    *,
    include_patches: bool = True,
    message_limit: int = 200,
    bus: SwarmEventBus | None = None,
    compact: bool = False,
    verbose: bool = False,
    include_retired: bool | None = None,
    target_member: str | None = None,
    member_offset: int = 0,
    max_compact_bytes: int = 3800,
) -> dict[str, Any]:
    eff_include_retired = (not compact) if include_retired is None else bool(include_retired)
    swarm_row = await _require_swarm_row(db, swarm_id)
    async with db.execute(
        "SELECT * FROM swarm_channels WHERE swarm_id = ? ORDER BY CASE WHEN channel = 'main' THEN 0 ELSE 1 END, channel ASC",
        (swarm_id,),
    ) as cur:
        ch_rows = await cur.fetchall()

    async with db.execute(
        "SELECT * FROM swarm_members WHERE swarm_id = ? ORDER BY CASE WHEN name = 'coordinator' THEN 0 ELSE 1 END, rowid ASC",
        (swarm_id,),
    ) as cur:
        mem_rows = await cur.fetchall()

    now = int(time.time())
    swarm_serialized = _serialize_swarm_row(swarm_row)
    advisory = _build_compaction_advisory(
        int(swarm_serialized["head_seq"]),
        int(swarm_serialized["compact_seq"]),
    )
    if advisory:
        swarm_serialized.update(advisory)

    async with db.execute(
        """
        SELECT b.node_id, b.provider, a.label, a.effective_remaining_pct, a.state
        FROM ai_quota_node_bindings b
        JOIN ai_quota_accounts a ON a.account_id = b.account_id
        """
    ) as cur:
        qmap: dict[tuple[str, str], str] = {}
        for qr in await cur.fetchall():
            pct = qr["effective_remaining_pct"]
            if str(qr["state"]) == "paused":
                qmap[(str(qr["node_id"]), str(qr["provider"]))] = "paused"
            elif pct is not None:
                qmap[(str(qr["node_id"]), str(qr["provider"]))] = f"剩 {float(pct):.1f}%"

    coord_row = next((r for r in mem_rows if str(r["name"]) == "coordinator"), None)
    coord_presence = compute_coordinator_presence(swarm_row, coord_row, bus, now)
    retired_count = sum(1 for r in mem_rows if str(r["state"]) == "killed")

    if compact:
        target_clean = (target_member or "").strip()
        raw_channels = [_serialize_channel_row(r) for r in ch_rows]
        if not verbose:
            compact_channels, ch_did_fold, ch_trunc_cnt = _fold_channels_for_compact(
                raw_channels,
                topic_char_cap=72,
                max_channels=10,
            )
        else:
            compact_channels, ch_did_fold, ch_trunc_cnt = raw_channels, False, 0

        if target_clean:
            sel_rows = [r for r in mem_rows if str(r["name"]) == target_clean]
            expand_full_member = bool(verbose or include_patches)
            members_out = [
                _serialize_member_row(
                    r,
                    include_patch=include_patches,
                    compact=not expand_full_member,
                )
                for r in sel_rows
            ]
            compact_res: dict[str, Any] = {
                "swarm": swarm_serialized,
                "coordinator_presence": coord_presence,
                "channels": compact_channels,
                "members": members_out,
                "retired_members_count": retired_count,
            }
            if ch_did_fold or ch_trunc_cnt > 0:
                compact_res["expand_channels_hint"] = "swarm(action='channel', op='list')"
            if ch_trunc_cnt > 0:
                compact_res["channels_truncated_count"] = ch_trunc_cnt
            if advisory:
                compact_res.update(advisory)
            if not expand_full_member and max_compact_bytes > 0:
                _enforce_compact_payload_budget(compact_res, max_bytes=max_compact_bytes)
            return compact_res

        all_sel_rows = mem_rows if eff_include_retired else [r for r in mem_rows if str(r["state"]) != "killed"]
        total_sel = len(all_sel_rows)
        start_idx = min(max(0, int(member_offset)), total_sel)
        page_rows = all_sel_rows[start_idx : start_idx + COMPACT_MEMBER_PAGE_LIMIT]
        members_out = [
            _serialize_member_row(r, include_patch=False, compact=True)
            for r in page_rows
        ]
        compact_res = {
            "swarm": swarm_serialized,
            "coordinator_presence": coord_presence,
            "channels": compact_channels,
            "members": members_out,
            "retired_members_count": retired_count,
        }
        if ch_did_fold or ch_trunc_cnt > 0:
            compact_res["expand_channels_hint"] = "swarm(action='channel', op='list')"
        if ch_trunc_cnt > 0:
            compact_res["channels_truncated_count"] = ch_trunc_cnt
        if start_idx == 0 and len(members_out) <= 4:
            live_for_summary = [
                _serialize_member_row(r, include_patch=False, compact=True)
                for r in mem_rows
                if str(r["state"]) != "killed"
            ][:4]
            summary = build_assignment_summary(
                swarm_serialized,
                live_for_summary,
                quota_notes_by_np=qmap,
            )
            # 紧凑 status 仅附带表格主体（不含冗长按需唤醒说明，确保端到端 MCP JSON <= 4.5 KiB）
            tbl_lines = [
                ln for ln in summary["roster_markdown"].splitlines()
                if not ln.startswith(("- ", "**后续按需唤醒"))
            ]
            compact_res["roster_markdown"] = "\n".join(tbl_lines).strip()
        if advisory:
            compact_res.update(advisory)

        def _sync_status_page_meta() -> None:
            shown_cnt = len(compact_res["members"])
            rem_cnt = max(0, total_sel - (start_idx + shown_cnt))
            if start_idx > 0 or rem_cnt > 0:
                compact_res["member_offset"] = start_idx
            else:
                compact_res.pop("member_offset", None)
            if rem_cnt > 0:
                compact_res["members_truncated_count"] = rem_cnt
                compact_res["next_member_offset"] = start_idx + shown_cnt
            else:
                compact_res.pop("members_truncated_count", None)
                compact_res.pop("next_member_offset", None)

        _sync_status_page_meta()
        _enforce_compact_payload_budget(
            compact_res,
            max_bytes=max_compact_bytes,
            sync_page_cb=_sync_status_page_meta,
        )
        return compact_res

    async with db.execute(
        """
        SELECT * FROM (
            SELECT * FROM swarm_messages
            WHERE swarm_id = ?
            ORDER BY seq DESC
            LIMIT ?
        ) ORDER BY seq ASC
        """,
        (swarm_id, max(1, min(message_limit, 500))),
    ) as cur:
        msg_rows = await cur.fetchall()

    async with db.execute(
        """
        SELECT * FROM swarm_tasks
        WHERE swarm_id = ?
        ORDER BY created_at DESC
        LIMIT 50
        """,
        (swarm_id,),
    ) as cur:
        task_rows = await cur.fetchall()

    catalog = await list_model_catalog_impl(db)
    eff_rows = mem_rows if eff_include_retired else [r for r in mem_rows if str(r["state"]) != "killed"]
    if target_member:
        eff_rows = [r for r in mem_rows if str(r["name"]) == target_member.strip()]
    members_serialized = [_serialize_member_row(r, include_patch=include_patches) for r in eff_rows]
    recommendations, rec_md = await build_subagent_recommendations(
        db,
        home_node=str(swarm_row["home_node"]),
        repo_root=str(swarm_row["repo_root"] or ""),
        task_context=f"{swarm_row['title']} {swarm_row['project']}",
        now=now,
    )

    full_res: dict[str, Any] = {
        "swarm": swarm_serialized,
        "coordinator_presence": coord_presence,
        "channels": [_serialize_channel_row(r) for r in ch_rows],
        "members": members_serialized,
        "retired_members_count": retired_count,
        "messages": [_serialize_message_row(r) for r in msg_rows],
        "tasks": [_serialize_task_row(r) for r in task_rows],
        "available_models": catalog,
        "quota_recommendations": recommendations,
        "assignment_summary": build_assignment_summary(
            swarm_serialized,
            members_serialized,
            recommendations=recommendations,
            recommendations_markdown=rec_md,
            quota_notes_by_np=qmap,
        ),
    }
    if advisory:
        full_res.update(advisory)
    return full_res


async def list_swarms_impl(
    db: aiosqlite.Connection,
    *,
    status_filter: str = "all",
    project: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    clauses: list[str] = []
    params: list[Any] = []
    if status_filter and status_filter != "all":
        clauses.append("s.status = ?")
        params.append(status_filter)
    if project:
        clauses.append("s.project = ?")
        params.append(project.strip())

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(max(1, min(int(limit), 200)))

    async with read_db_scope(db) as rdb:
        async with rdb.execute(
            f"""
            SELECT
                s.*,
                (SELECT COUNT(*) FROM swarm_members m WHERE m.swarm_id = s.swarm_id AND m.state != 'killed') AS member_count,
                (SELECT COUNT(*) FROM swarm_members m WHERE m.swarm_id = s.swarm_id AND m.state IN ('spawning', 'working', 'merging')) AS working_count,
                (SELECT COUNT(*) FROM swarm_members m WHERE m.swarm_id = s.swarm_id AND (m.state = 'blocked' OR m.block_reason IS NOT NULL) AND m.state != 'killed') AS blocked_count
            FROM swarms s
            {where_sql}
            ORDER BY CASE WHEN s.status = 'active' THEN 0 ELSE 1 END, s.last_activity_at DESC
            LIMIT ?
            """,
            tuple(params),
        ) as cur:
            rows = await cur.fetchall()

    items = []
    for r in rows:
        item = _serialize_swarm_row(r)
        item["member_count"] = int(r["member_count"] or 0)
        item["working_count"] = int(r["working_count"] or 0)
        item["blocked_count"] = int(r["blocked_count"] or 0)
        items.append(item)

    return {"server_time": int(time.time()), "swarms": items}


async def _auto_select_or_guard_node(
    db: aiosqlite.Connection,
    *,
    swarm_row: aiosqlite.Row,
    requested_node_id: str | None,
    preferred_node: str,
    role: str,
    driver: str,
    requested_provider_model: str,
    workspace_mode: str,
    owned_paths: list[str],
    force: bool,
    now: int,
) -> tuple[str, str]:
    """智能节点选路与配额耗尽事前拦截（返回 resolved_node_id, routing_note）。"""
    raw_node = (requested_node_id or "").strip()
    is_auto_node = raw_node in ("", "auto")
    home_node = str(swarm_row["home_node"] or preferred_node or "local")
    repo_root = str(swarm_row["repo_root"] or "").strip()

    if driver in ("attach", "web"):
        return ((preferred_node or home_node) if is_auto_node else raw_node), ""

    raw_explicit = (requested_provider_model or "").strip()
    explicit_resolved = ""
    explicit_prov = ""
    explicit_model_part = ""
    if raw_explicit:
        try:
            pol = resolve_explicit_model_spec(raw_explicit)
        except ModelPolicyError as exc:
            code_status = (
                status.HTTP_400_BAD_REQUEST
                if exc.code == "INVALID_REASONING_EFFORT"
                else status.HTTP_409_CONFLICT
            )
            raise HTTPException(
                status_code=code_status,
                detail={"code": exc.code, "message": exc.message},
            ) from exc
        if pol is not None:
            explicit_prov, explicit_model_part, _, _, _ = pol
            explicit_resolved = f"{explicit_prov}/{explicit_model_part}"
        else:
            explicit_resolved = raw_explicit
            if "/" in explicit_resolved:
                explicit_prov = canonicalize_provider(explicit_resolved.split("/", 1)[0])
                explicit_model_part = explicit_resolved.split("/", 1)[1]
    active_presets_map = get_role_model_presets()
    presets = active_presets_map.get(role) or active_presets_map.get("author") or ROLE_MODEL_PRESETS["author"]
    primary_prov = explicit_prov or presets[0][0]
    primary_model = explicit_model_part or presets[0][1]

    # 1. 若调用方显式锁死 node_id：执行事前配额耗尽拦截，杜绝不知情踩空报错
    if not is_auto_node:
        if explicit_prov and not force:
            q_guard = await get_node_provider_quota_guard(
                db,
                node_id=raw_node,
                provider=explicit_prov,
                model_id=primary_model,
            )
            if q_guard is not None and q_guard["exhausted"]:
                recs, _ = await build_subagent_recommendations(
                    db,
                    home_node=home_node,
                    repo_root=repo_root,
                    now=now,
                )
                role_rec = next((r for r in recs if r["role"] == ( "sub-author" if role == "researcher" else role)), None)
                pct_str = f"{q_guard['remaining_pct']:.1f}%" if q_guard["remaining_pct"] is not None else "0%"
                rst_str = (
                    format_reset_countdown_zh(q_guard["nearest_reset_at"], now)
                    if q_guard["nearest_reset_at"]
                    else "待重置"
                )
                alt_hint = ""
                if role_rec and role_rec.get("recommended_node"):
                    alt_hint = (
                        f"；建议改派 {role_rec['recommended_node']} 上的 {role_rec['recommended_model']}"
                        f" ({role_rec.get('reason', '')})"
                    )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "QUOTA_EXHAUSTED_ON_NODE",
                        "message": (
                            f"节点 {raw_node} 上的 {explicit_prov} ({q_guard['label']}) 当前配额受保护/已耗尽"
                            f"（剩余 {pct_str}，{rst_str}），已事前拦截避免运行报错{alt_hint}。"
                            "如需强行调用请传 force=true，或省略 node_id 交由中枢自动择优。"
                        ),
                        "node_id": raw_node,
                        "provider": explicit_prov,
                        "remaining_pct": q_guard["remaining_pct"],
                        "recommendation": role_rec,
                    },
                )
        return raw_node, ""

    # 2. 自动选路 (node_id 为空或 'auto')：优先检查首选/主场节点该首选提供商是否健康
    pref = preferred_node or home_node
    pref_guard = await get_node_provider_quota_guard(
        db,
        node_id=pref,
        provider=primary_prov,
        model_id=primary_model,
    )
    if pref_guard is None or not pref_guard["exhausted"]:
        return pref, ""

    # 首选节点的首选提供商已低于 3% 或处于 paused！查找其他在线且额度健康的守护进程节点
    needs_strict_local_worktree = bool(
        repo_root and (workspace_mode in ("worktree", "branch") or bool(owned_paths))
    )
    async with db.execute("SELECT * FROM swarm_daemon_heartbeats") as cur:
        daemons = {
            str(r["node_id"]): {
                "online": (now - int(r["last_poll_at"] or 0)) <= DAEMON_ONLINE_TTL_SEC,
                "local_repos": _safe_json_loads(r["local_repos_json"], []),
            }
            for r in await cur.fetchall()
        }

    async with db.execute(
        "SELECT DISTINCT node_id FROM swarm_node_models WHERE provider = ? AND status = 'available' AND driver != 'attach'",
        (primary_prov,),
    ) as cur:
        cand_nodes = [str(r["node_id"]) for r in await cur.fetchall() if str(r["node_id"]) != pref]

    best_remote: tuple[float, str, float | None] | None = None
    repo_base = repo_root.rstrip("/").rsplit("/", 1)[-1] if repo_root else ""
    for cn in cand_nodes:
        d_info = daemons.get(cn)
        if daemons and (not d_info or not d_info["online"]):
            continue
        if needs_strict_local_worktree:
            known_repos = d_info["local_repos"] if d_info else []
            has_repo = bool(
                known_repos
                and (
                    repo_root.rstrip("/") in known_repos
                    or (repo_base and any(r.endswith(f"/{repo_base}") or r == repo_base for r in known_repos))
                )
            )
            if not has_repo:
                continue
        cg = await get_node_provider_quota_guard(db, node_id=cn, provider=primary_prov, model_id=primary_model)
        if cg is not None and cg["exhausted"]:
            continue
        rem = cg["remaining_pct"] if cg is not None else None
        sc = float(rem) if rem is not None else 50.0
        if best_remote is None or sc > best_remote[0]:
            best_remote = (sc, cn, rem)

    pref_pct_txt = f"{pref_guard['remaining_pct']:.1f}%" if pref_guard["remaining_pct"] is not None else "耗尽"
    if best_remote is not None:
        _, chosen_node, chosen_rem = best_remote
        rem_txt = f"{chosen_rem:.1f}%" if chosen_rem is not None else "可用"
        return chosen_node, f"智能跨机择优 (避开 {pref} {primary_prov} {pref_pct_txt} -> {chosen_node} {rem_txt})"

    # 若无跨机同仓库节点（且未显式锁死耗尽模型），留在主场节点并由 resolve_member_model 自动切换至本机高额度异构模型
    if explicit_prov and not force:
        recs, _ = await build_subagent_recommendations(db, home_node=home_node, repo_root=repo_root, now=now)
        role_rec = next((r for r in recs if r["role"] == ("sub-author" if role == "researcher" else role)), None)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "QUOTA_EXHAUSTED_ALL_CANDIDATES",
                "message": (
                    f"模型 {explicit_resolved} 在本机 {pref} 配额仅剩 {pref_pct_txt}，且无其他具备该本地仓库的可用节点；"
                    "请改用其他高额度模型或省略 provider_model 自动回退。"
                ),
                "recommendation": role_rec,
            },
        )
    return pref, f"本机低额度保护回退 (避开 {pref} {primary_prov} {pref_pct_txt})"


async def _evaluate_warm_reuse_candidate(
    db: aiosqlite.Connection,
    *,
    swarm_row: aiosqlite.Row,
    b_item: SwarmMemberBatchItem,
    eff_ws: str,
    target_node: str,
    cand_row: aiosqlite.Row,
    m_brief: str,
    is_sharded: bool,
    is_alias: bool,
    now: int,
) -> bool:
    """严格核验既有受管成员是否满足热会话原地复用条件（节点/角色/驱动/工作区/路径/租约/模型与合规全量一致）。"""
    if (
        is_sharded
        or not b_item.reuse_existing
        or b_item.cold_spawn
        or b_item.rejoin
        or bool(b_item.fork_from)
        or bool(b_item.resources)
        or b_item.driver in ("attach", "web")
    ):
        return False
    cand_drv = str(cand_row["driver"] or "")
    cand_sid = str(cand_row["driver_session_id"] or "").strip()
    if cand_drv not in ("paseo", "cli", "agy_ls") or not cand_sid:
        return False
    if str(cand_row["role"]) != b_item.role:
        return False
    if str(cand_row["workspace_mode"]) != eff_ws:
        return False
    if str(cand_row["node_id"]) != target_node:
        return False
    if b_item.driver not in ("", "auto", cand_drv):
        # 仅当调用方未强制切向另一驱动（注意 batch 默认 driver='auto'，而 antigravity 在本机可能落为 'cli'，由 resolve_member_model 复验）
        if b_item.driver != "paseo":
            return False
    if b_item.agent_kind and str(cand_row["agent_kind"]) != b_item.agent_kind:
        return False
    if b_item.branch_name and b_item.branch_name != str(cand_row["branch_name"] or ""):
        return False
    if b_item.worktree_path and b_item.worktree_path != str(cand_row["worktree_path"] or ""):
        return False
    cand_owned = list(_safe_json_loads(cand_row["owned_paths_json"], []))
    if list(b_item.owned_paths) != cand_owned:
        return False
    can_wake, _ = _can_auto_wake_member(
        str(cand_row["state"] or ""),
        cand_row["block_reason"],
        allow_transient_error=True,
    )
    if not can_wake:
        return False

    # 校验原成员绑定的硬件租约仍全部处于有效未过期态
    cand_lids = [str(x) for x in _safe_json_loads(cand_row["lease_ids_json"], []) if x]
    if cand_lids:
        placeholders = ",".join("?" for _ in cand_lids)
        async with db.execute(
            f"SELECT COUNT(*) AS cnt FROM resource_leases WHERE lease_id IN ({placeholders}) AND status = 'active' AND expires_at > ?",
            (*cand_lids, now),
        ) as cur_l:
            lr = await cur_l.fetchone()
            if int((lr["cnt"] if lr else 0) or 0) != len(cand_lids):
                return False

    cand_pm = str(cand_row["provider_model"] or "")
    warm_ctx = f"{swarm_row['title']} {swarm_row['project']} {m_brief}"
    warm_guard = check_keyword_model_guards(warm_ctx, cand_pm)
    if warm_guard is not None and not b_item.force:
        if not is_alias:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": warm_guard["code"],
                    "message": f"{warm_guard['warning']}（既有成员 @{cand_row['name']} 当前绑定 {cand_pm}，禁止复用于命中 `{warm_guard['detected_keyword']}` 的任务）",
                },
            )
        return False

    # 重新执行完整的模型策略、推理挡位与配额校验（若显式指定了 Opus 5.6 + LLM 研究将直接抛 409）
    res_pm, _res_fam, _res_ak, res_drv, _ = await resolve_member_model(
        db,
        swarm_row=swarm_row,
        target_node=target_node,
        role=b_item.role,
        driver=b_item.driver,
        requested_provider_model=b_item.provider_model,
        requested_agent_kind=b_item.agent_kind,
        reasoning_effort=b_item.reasoning_effort,
        brief_text=m_brief,
        force=b_item.force,
    )
    if res_pm != cand_pm or res_drv != cand_drv:
        return False
    return True


async def add_swarm_members_impl(
    request: Request,
    swarm_id: str,
    payload: SwarmMemberAddRequest,
    *,
    caller_node: str,
    require_epoch_when_taken_over: bool = False,
) -> dict[str, Any]:
    """添加、原子批量派单或原地热复用 Swarm 成员，事前全量校验名称/字节预算/路径互斥/模型合规与总控代际。"""
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    ws_manager: ConnectionManager | None = getattr(request.app.state, "ws_manager", None)
    now = int(time.time())

    swarm_row = await _require_swarm_row(db, swarm_id)
    _verify_coordinator_epoch(
        swarm_row,
        payload.added_by,
        payload.coordinator_epoch,
        require_when_taken_over=require_epoch_when_taken_over,
    )
    if str(swarm_row["status"]) in ("completed", "archived"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Swarm 已处于 {swarm_row['status']} 状态，无法继续添加成员",
        )

    default_pref_base = (payload.preferred_node or "").strip()
    batch_items: list[SwarmMemberBatchItem]
    if payload.members:
        batch_items = list(payload.members)
    else:
        batch_items = [
            SwarmMemberBatchItem(
                name=payload.name,
                node_id=payload.node_id,
                role=payload.role,
                driver=payload.driver,
                agent_kind=payload.agent_kind,
                provider_model=payload.provider_model,
                reasoning_effort=payload.reasoning_effort,
                workspace_mode=payload.workspace_mode,
                worktree_path=payload.worktree_path,
                branch_name=payload.branch_name,
                owned_paths=payload.owned_paths,
                resources=payload.resources,
                lease_ttl_sec=payload.lease_ttl_sec,
                allow_shared_gpu=payload.allow_shared_gpu,
                channels=payload.channels,
                brief=payload.brief,
                fork_from=payload.fork_from,
                n=payload.n,
                tasks=payload.tasks,
                rejoin=payload.rejoin,
                reuse_existing=payload.reuse_existing,
                cold_spawn=payload.cold_spawn,
                timeout_sec=payload.timeout_sec,
                max_timeout_sec=payload.max_timeout_sec,
                idle_timeout_sec=payload.idle_timeout_sec,
                force=payload.force,
            )
        ]

    # ==================== Phase A: 零副作用原子预检（名称/32KiB/批次内冲突/配额/Opus 5.6合规） ====================
    planned_ops: list[dict[str, Any]] = []
    seen_batch_names: set[str] = set()
    seen_batch_warm_targets: set[str] = set()
    seen_batch_resources: dict[str, str] = {}
    planned_owned_by_scope: list[tuple[str, str, list[str]]] = []
    has_shared_repo = bool(str(swarm_row["repo_root"] or "").strip())

    for b_item in batch_items:
        eff_ws = b_item.workspace_mode or (
            "worktree"
            if (b_item.role in ("author", "sub-author") and b_item.driver not in ("attach", "web"))
            else "inherit"
        )
        default_pref = caller_node if b_item.driver in ("attach", "web") else str(swarm_row["home_node"])
        preferred_node = default_pref_base or default_pref or caller_node
        target_node, auto_route_note = await _auto_select_or_guard_node(
            db,
            swarm_row=swarm_row,
            requested_node_id=b_item.node_id,
            preferred_node=preferred_node,
            role=b_item.role,
            driver=b_item.driver,
            requested_provider_model=b_item.provider_model,
            workspace_mode=eff_ws,
            owned_paths=b_item.owned_paths,
            force=b_item.force,
            now=now,
        )

        is_sharded = bool(b_item.tasks) or (b_item.n > 1)
        specs: list[tuple[str, str]] = []
        if b_item.tasks:
            if len(b_item.tasks) > 16:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="单次分片 tasks 最多 16 项")
            if b_item.owned_paths and len(b_item.tasks) > 1:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="多副本分片组不能共用同一份 owned_paths，请分别调用 add 绑定独立路径",
                )
            for idx, slice_task in enumerate(b_item.tasks, start=1):
                try:
                    m_name = validate_swarm_identifier(f"{b_item.name}-{idx}", "member name")
                except ValueError as exc:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
                combined_brief = (
                    f"{b_item.brief.strip()}\n\nAssigned slice ({idx}/{len(b_item.tasks)}): {slice_task.strip()}".strip()
                )
                specs.append((m_name, combined_brief))
        elif b_item.n > 1:
            if b_item.owned_paths:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="多副本同质组 (n > 1) 不能共用同一份 owned_paths",
                )
            for idx in range(1, b_item.n + 1):
                try:
                    m_name = validate_swarm_identifier(f"{b_item.name}-{idx}", "member name")
                except ValueError as exc:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
                specs.append((m_name, b_item.brief.strip()))
        else:
            specs.append((b_item.name, b_item.brief.strip()))

        requested_channels = list(b_item.channels)
        post_channel = requested_channels[0] if requested_channels else "main"
        full_channels = ["main", *[c for c in requested_channels if c != "main"]]
        async with db.execute(
            "SELECT channel, archived FROM swarm_channels WHERE swarm_id = ?",
            (swarm_id,),
        ) as cur_ch_pre:
            pre_arch_set = {str(r["channel"]) for r in await cur_ch_pre.fetchall() if bool(r["archived"])}
        for req_ch in full_channels:
            if req_ch in pre_arch_set:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"频道 #{req_ch} 已归档，不可继续发帖或指派成员",
                )

        for m_name, m_brief in specs:
            if m_name == "coordinator":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "COORDINATOR_RESERVED",
                        "message": "总控席位 @coordinator 受防脑裂代际保护，禁止通过普通 members add/rejoin 覆盖；请调用 /takeover 或 join(takeover=true)。",
                    },
                )
            if m_name in seen_batch_names:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": "DUPLICATE_BATCH_MEMBER", "message": f"批量请求中存在重复成员名 {m_name!r}"},
                )
            seen_batch_names.add(m_name)

            for rkey in b_item.resources:
                prev_owner = seen_batch_resources.get(rkey)
                if prev_owner and prev_owner != m_name and not b_item.allow_shared_gpu:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "LEASE_CONFLICT",
                            "message": f"批量请求中成员 @{prev_owner} 与 @{m_name} 同时申请独占资源 {rkey}",
                        },
                    )
                seen_batch_resources[rkey] = m_name

            # 预检单帖 UTF-8 32KiB 上限（按最长可能的 `@<24chars> <brief>` 复核），彻底杜绝入库排队后才报 413
            if m_brief and len(f"@{m_name} {m_brief}".encode("utf-8")) > 32768:
                raise HTTPException(
                    status_code=413,
                    detail="单条黑板派单消息（含 @成员名 前缀）不能超过 32 KiB，请精简 brief 或将详单写入文件引用",
                )

            async with db.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                (swarm_id, m_name),
            ) as cur_ex_pre:
                ex_pre = await cur_ex_pre.fetchone()

            op_mode = "create"
            warm_target_name = m_name
            resolved_tuple: tuple[str, SwarmModelFamily, AgentKind, str, str] | None = None

            if ex_pre is not None:
                if str(ex_pre["state"]) == "killed":
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "MEMBER_KILLED_NAME_RESERVED",
                            "message": f"成员名 {m_name!r} 已退役 (killed)，请优先复用活跃常驻句柄或使用新名称保持黑板历史引用清晰",
                        },
                    )
                if b_item.rejoin or b_item.driver == "attach":
                    if not b_item.rejoin:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail={
                                "code": "MEMBER_ALREADY_EXISTS",
                                "message": f"成员 {m_name!r} 已存在；若需重连同节点交互会话请设 rejoin=true",
                            },
                        )
                    if str(ex_pre["node_id"]) != target_node and not b_item.force:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail={
                                "code": "MEMBER_NODE_CONFLICT",
                                "message": f"成员 {m_name!r} 当前归属节点 {ex_pre['node_id']}，禁止跨节点静默覆盖活跃席位",
                            },
                        )
                    op_mode = "rejoin"
                else:
                    if m_name not in seen_batch_warm_targets and await _evaluate_warm_reuse_candidate(
                        db,
                        swarm_row=swarm_row,
                        b_item=b_item,
                        eff_ws=eff_ws,
                        target_node=target_node,
                        cand_row=ex_pre,
                        m_brief=m_brief,
                        is_sharded=is_sharded,
                        is_alias=False,
                        now=now,
                    ):
                        op_mode = "warm_same"
                        warm_target_name = m_name
                        seen_batch_warm_targets.add(m_name)
                    else:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail={
                                "code": "MEMBER_ALREADY_EXISTS",
                                "message": (
                                    f"成员 {m_name!r} 已存在且当前不满足原地热复用条件"
                                    "（可能处于运行/阻塞态、参数/角色/节点不匹配、分片请求或显式传了 cold_spawn=true）"
                                ),
                            },
                        )
            else:
                # 检查审查/调研角色 `-r2/-v3/re-*` 是否可安全复用空闲且全属性匹配的常驻基座热句柄
                if (
                    not is_sharded
                    and b_item.reuse_existing
                    and not b_item.cold_spawn
                    and not b_item.force
                    and b_item.driver not in ("attach", "web")
                    and b_item.role in ("verifier", "visual-verifier", "researcher")
                    and not b_item.owned_paths
                    and not b_item.resources
                ):
                    m_rev = _COLD_RESPAWN_VERIFIER_RE.match(m_name)
                    base_cand = str((m_rev.group(1) or m_rev.group(2)) if m_rev else "").strip()
                    if (
                        base_cand
                        and base_cand != "coordinator"
                        and base_cand not in seen_batch_warm_targets
                        and base_cand not in seen_batch_names
                    ):
                        async with db.execute(
                            "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ? AND state != 'killed'",
                            (swarm_id, base_cand),
                        ) as cur_bc:
                            bc_row = await cur_bc.fetchone()
                        if bc_row is not None and await _evaluate_warm_reuse_candidate(
                            db,
                            swarm_row=swarm_row,
                            b_item=b_item,
                            eff_ws=eff_ws,
                            target_node=target_node,
                            cand_row=bc_row,
                            m_brief=m_brief,
                            is_sharded=False,
                            is_alias=True,
                            now=now,
                        ):
                            async with db.execute(
                                """
                                SELECT 1 FROM swarm_tasks
                                WHERE swarm_id = ? AND member_name = ?
                                  AND status IN ('queued', 'running')
                                LIMIT 1
                                """,
                                (swarm_id, base_cand),
                            ) as cur_bt_pre:
                                bc_busy = await cur_bt_pre.fetchone() is not None
                            if not bc_busy:
                                if m_brief and len(f"@{base_cand} {m_brief}".encode("utf-8")) > 32768:
                                    raise HTTPException(
                                        status_code=413,
                                        detail="单条黑板派单消息不能超过 32 KiB",
                                    )
                                op_mode = "warm_alias"
                                warm_target_name = base_cand
                                seen_batch_warm_targets.add(base_cand)

                if op_mode == "create":
                    # 校验与批次内前序新建成员的 owned_paths 互斥，以及与现有 DB 成员的 owned_paths 互斥
                    if b_item.owned_paths:
                        for prev_name, prev_node, prev_paths in planned_owned_by_scope:
                            if not has_shared_repo and prev_node != target_node:
                                continue
                            for p_a in b_item.owned_paths:
                                for p_b in prev_paths:
                                    if paths_overlap(p_a, p_b):
                                        raise HTTPException(
                                            status_code=status.HTTP_409_CONFLICT,
                                            detail={
                                                "code": "PATH_OWNERSHIP_CONFLICT",
                                                "message": f"批量请求中成员 @{m_name} ({p_a}) 与 @{prev_name} ({p_b}) 负责路径重叠",
                                            },
                                        )
                        await _check_owned_paths_conflict(
                            db,
                            swarm_row=swarm_row,
                            target_node=target_node,
                            candidate_name=m_name,
                            owned_paths=b_item.owned_paths,
                        )
                        planned_owned_by_scope.append((m_name, target_node, list(b_item.owned_paths)))

                    res_pm, res_fam, res_ak, res_drv, sel_src = await resolve_member_model(
                        db,
                        swarm_row=swarm_row,
                        target_node=target_node,
                        role=b_item.role,
                        driver=b_item.driver,
                        requested_provider_model=b_item.provider_model,
                        requested_agent_kind=b_item.agent_kind,
                        reasoning_effort=b_item.reasoning_effort,
                        brief_text=m_brief,
                        force=b_item.force,
                    )
                    if auto_route_note:
                        sel_src = f"{auto_route_note} · {sel_src}"
                    resolved_tuple = (res_pm, res_fam, res_ak, res_drv, sel_src)

            planned_ops.append(
                {
                    "b_item": b_item,
                    "m_name": m_name,
                    "m_brief": m_brief,
                    "eff_ws": eff_ws,
                    "target_node": target_node,
                    "post_channel": post_channel,
                    "full_channels": full_channels,
                    "op_mode": op_mode,
                    "warm_target_name": warm_target_name,
                    "resolved_tuple": resolved_tuple,
                    "is_sharded": is_sharded,
                }
            )

    # ==================== Phase B: 锁内单事务原子校验、租约申请、成员/任务入库与 Brief 发布 ====================
    guard_check_items = [
        {
            "resource_key": rk,
            "target_node": plan["target_node"],
            "holder": f"swarm:{swarm_id}:{plan['m_name']}",
            "caller_node": caller_node,
            "allow_shared_gpu": bool(plan["b_item"].allow_shared_gpu),
        }
        for plan in planned_ops
        for rk in plan["b_item"].resources
    ]
    prefetched_guard_denials = await evaluate_lease_guards(
        request,
        guard_check_items,
        now=now,
    )

    created_members: list[dict[str, Any]] = []
    ws_members_full: list[dict[str, Any]] = []
    newly_inserted_names: set[str] = set()
    briefs_to_post: list[tuple[str, str, str, dict[str, float]]] = []
    posted_briefs: list[dict[str, Any]] = []
    deferred_fx: dict[str, Any] = {"nodes_to_notify": set(), "ws_posts": []}
    lease_lock_ref = get_lease_lock(request)

    lock_keys_sorted = sorted(
        {
            plan["warm_target_name"] if plan["op_mode"] in ("warm_same", "warm_alias") else plan["m_name"]
            for plan in planned_ops
        }
    )

    @asynccontextmanager
    async def _acquire_member_create_locks(keys: list[str]) -> AsyncIterator[None]:
        acquired: list[asyncio.Lock] = []
        try:
            for k in keys:
                lk = bus.get_member_create_lock(swarm_id, k)
                await lk.acquire()
                acquired.append(lk)
            yield
        finally:
            for lk in reversed(acquired):
                lk.release()

    async with _acquire_member_create_locks(lock_keys_sorted):
        async with lease_lock_ref:
            async with bus.write_lock:
                async with _savepoint_tx(db) as tx_db:
                    fresh_swarm = await _require_swarm_row(tx_db, swarm_id)
                    _verify_coordinator_epoch(
                        fresh_swarm,
                        payload.added_by,
                        payload.coordinator_epoch,
                        require_when_taken_over=require_epoch_when_taken_over,
                    )
                    if str(fresh_swarm["status"]) in ("completed", "archived"):
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=f"Swarm 已处于 {fresh_swarm['status']} 状态，无法继续添加成员",
                        )
                    async with tx_db.execute(
                        "SELECT channel, archived FROM swarm_channels WHERE swarm_id = ?",
                        (swarm_id,),
                    ) as cur_ch_lock:
                        locked_arch_set = {
                            str(r["channel"]) for r in await cur_ch_lock.fetchall() if bool(r["archived"])
                        }
                    for plan_chk in planned_ops:
                        for req_ch in plan_chk["full_channels"]:
                            if req_ch in locked_arch_set:
                                raise HTTPException(
                                    status_code=status.HTTP_409_CONFLICT,
                                    detail=f"频道 #{req_ch} 已归档，不可继续发帖或指派成员",
                                )

                    for plan in planned_ops:
                        b_item = plan["b_item"]
                        m_name = plan["m_name"]
                        m_brief = plan["m_brief"]
                        eff_ws = plan["eff_ws"]
                        target_node = plan["target_node"]
                        post_channel = plan["post_channel"]
                        full_channels = plan["full_channels"]
                        op_mode = plan["op_mode"]
                        warm_target_name = plan["warm_target_name"]

                        if op_mode == "rejoin":
                            async with tx_db.execute(
                                "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                                (swarm_id, m_name),
                            ) as cur_recheck:
                                cur_existing = await cur_recheck.fetchone()
                            if cur_existing is None or str(cur_existing["state"]) == "killed":
                                raise HTTPException(
                                    status_code=status.HTTP_409_CONFLICT,
                                    detail={"code": "MEMBER_KILLED_NAME_RESERVED", "message": f"成员 {m_name!r} 已退役或不存在"},
                                )
                            if str(cur_existing["node_id"]) != target_node and not b_item.force:
                                raise HTTPException(
                                    status_code=status.HTTP_409_CONFLICT,
                                    detail={"code": "MEMBER_NODE_CONFLICT", "message": f"成员 {m_name!r} 归属节点冲突"},
                                )
                            await tx_db.execute(
                                """
                                UPDATE swarm_members
                                SET node_id = ?, heartbeat_at = ?, updated_at = ?,
                                    state = CASE WHEN state = 'stopped' THEN 'waiting' ELSE state END
                                WHERE swarm_id = ? AND name = ? AND state != 'killed'
                                """,
                                (target_node, now, now, swarm_id, m_name),
                            )
                            async with tx_db.execute(
                                "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                                (swarm_id, m_name),
                            ) as cur_rj:
                                rejoined = await cur_rj.fetchone()
                            assert rejoined is not None
                            ws_members_full.append(_serialize_member_row(rejoined, include_patch=False, compact=False))
                            created_members.append(
                                _serialize_member_row(rejoined, include_patch=False, compact=payload.compact_response)
                            )
                            if m_brief:
                                briefs_to_post.append((m_name, post_channel, m_brief, _extract_timeout_overrides(b_item)))
                            continue

                        if op_mode in ("warm_same", "warm_alias"):
                            async with tx_db.execute(
                                "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ? AND state != 'killed'",
                                (swarm_id, warm_target_name),
                            ) as cur_w:
                                cur_w_row = await cur_w.fetchone()
                            can_still_reuse = False
                            if cur_w_row is not None:
                                can_still_reuse = await _evaluate_warm_reuse_candidate(
                                    tx_db,
                                    swarm_row=fresh_swarm,
                                    b_item=b_item,
                                    eff_ws=eff_ws,
                                    target_node=target_node,
                                    cand_row=cur_w_row,
                                    m_brief=m_brief,
                                    is_sharded=bool(plan["is_sharded"]),
                                    is_alias=(op_mode == "warm_alias"),
                                    now=now,
                                )
                            if can_still_reuse and op_mode == "warm_alias":
                                async with tx_db.execute(
                                    """
                                    SELECT 1 FROM swarm_tasks
                                    WHERE swarm_id = ? AND member_name = ?
                                      AND status IN ('queued', 'running')
                                      AND expires_at > ?
                                      AND task_id = (
                                          SELECT active_task_id FROM swarm_members WHERE swarm_id = ? AND name = ?
                                      )
                                    LIMIT 1
                                    """,
                                    (swarm_id, warm_target_name, now, swarm_id, warm_target_name),
                                ) as cur_w_busy:
                                    if await cur_w_busy.fetchone() is not None:
                                        can_still_reuse = False

                            if can_still_reuse and cur_w_row is not None:
                                _, clear_err = _can_auto_wake_member(
                                    str(cur_w_row["state"] or ""),
                                    cur_w_row["block_reason"],
                                    allow_transient_error=True,
                                )
                                for ch in full_channels:
                                    await tx_db.execute(
                                        """
                                        INSERT OR IGNORE INTO swarm_channels (swarm_id, channel, topic, archived, created_by, created_at)
                                        VALUES (?, ?, '', 0, ?, ?)
                                        """,
                                        (swarm_id, ch, payload.added_by, now),
                                    )
                                merged_chs = list(
                                    dict.fromkeys([*_safe_json_loads(cur_w_row["channels_json"], ["main"]), *full_channels])
                                )
                                await tx_db.execute(
                                    """
                                    UPDATE swarm_members
                                    SET channels_json = ?,
                                        state = CASE WHEN ? AND state = 'blocked' THEN 'waiting' ELSE state END,
                                        block_reason = CASE WHEN ? THEN NULL ELSE block_reason END,
                                        updated_at = ?
                                    WHERE swarm_id = ? AND name = ?
                                    """,
                                    (
                                        json.dumps(merged_chs, ensure_ascii=False),
                                        1 if clear_err else 0,
                                        1 if clear_err else 0,
                                        now,
                                        swarm_id,
                                        warm_target_name,
                                    ),
                                )
                                async with tx_db.execute(
                                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                                    (swarm_id, warm_target_name),
                                ) as cur_wu:
                                    reused_row = await cur_wu.fetchone()
                                assert reused_row is not None
                                warm_full_ws = _serialize_member_row(reused_row, include_patch=False, compact=False)
                                warm_reused_member = _serialize_member_row(
                                    reused_row,
                                    include_patch=False,
                                    compact=payload.compact_response,
                                )
                                warm_reused_member["reused_warm_session"] = True
                                if op_mode == "warm_alias":
                                    warm_reused_member["requested_alias"] = m_name
                                    warm_reused_member["selection_source"] = (
                                        f"热句柄自动复用 (@{m_name} -> @{warm_target_name}，保留 Prompt Cache)"
                                    )
                                else:
                                    warm_reused_member["selection_source"] = "热会话原地复用 (保留 Prompt Cache)"
                                ws_members_full.append(warm_full_ws)
                                created_members.append(warm_reused_member)
                                eff_b = m_brief or "Please inspect the latest board delta and proceed."
                                warm_to = _extract_timeout_overrides(b_item)
                                briefs_to_post.append((warm_target_name, post_channel, eff_b, warm_to))
                                continue
                            elif op_mode == "warm_same":
                                raise HTTPException(
                                    status_code=status.HTTP_409_CONFLICT,
                                    detail={"code": "MEMBER_ALREADY_EXISTS", "message": f"成员 {m_name!r} 当前不可热复用"},
                                )
                            else:
                                res_pm, res_fam, res_ak, res_drv, sel_src = await resolve_member_model(
                                    tx_db,
                                    swarm_row=fresh_swarm,
                                    target_node=target_node,
                                    role=b_item.role,
                                    driver=b_item.driver,
                                    requested_provider_model=b_item.provider_model,
                                    requested_agent_kind=b_item.agent_kind,
                                    reasoning_effort=b_item.reasoning_effort,
                                    brief_text=m_brief,
                                    force=b_item.force,
                                )
                                plan["resolved_tuple"] = (res_pm, res_fam, res_ak, res_drv, sel_src)
                                op_mode = "create"

                        assert plan["resolved_tuple"] is not None
                        resolved_pm, resolved_family, resolved_ak, resolved_driver, selection_src = plan["resolved_tuple"]

                        async with tx_db.execute(
                            "SELECT state, node_id FROM swarm_members WHERE swarm_id = ? AND name = ?",
                            (swarm_id, m_name),
                        ) as cur_dup:
                            dup_row_in_lock = await cur_dup.fetchone()
                        if dup_row_in_lock is not None:
                            if str(dup_row_in_lock["state"]) == "killed":
                                raise HTTPException(
                                    status_code=status.HTTP_409_CONFLICT,
                                    detail={
                                        "code": "MEMBER_KILLED_NAME_RESERVED",
                                        "message": f"成员名 {m_name!r} 已退役 (killed)，请使用新名称（如 {m_name}-2）保持黑板历史引用清晰",
                                    },
                                )
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail={
                                    "code": "MEMBER_ALREADY_EXISTS",
                                    "message": f"成员 {m_name!r} 已被并发创建占用，请分配新昵称",
                                },
                            )

                        await _check_owned_paths_conflict(
                            tx_db,
                            swarm_row=fresh_swarm,
                            target_node=target_node,
                            candidate_name=m_name,
                            owned_paths=b_item.owned_paths,
                        )

                        holder_id = f"swarm:{swarm_id}:{m_name}"
                        acquired_lease_ids: list[str] = []
                        for rkey_item in b_item.resources:
                            res_l = await acquire_lease_on_conn(
                                tx_db,
                                request,
                                LeaseAcquireRequest(
                                    resource_key=rkey_item,
                                    target_node=target_node,
                                    holder=holder_id,
                                    agent_kind=resolved_ak,
                                    project=str(fresh_swarm["project"]),
                                    task=f"swarm:{swarm_id} @{m_name}",
                                    ttl_sec=b_item.lease_ttl_sec,
                                    allow_shared_gpu=b_item.allow_shared_gpu,
                                    meta={"swarm_id": swarm_id, "member": m_name},
                                ),
                                caller_node=caller_node,
                                now=now,
                                guard_denials=prefetched_guard_denials,
                                commit=False,
                            )
                            lid = str(res_l["lease"]["lease_id"])
                            if lid not in acquired_lease_ids:
                                acquired_lease_ids.append(lid)

                        fork_context = ""
                        if b_item.fork_from:
                            s_compact = int(dict(fresh_swarm).get("compact_seq") or 0)
                            async with tx_db.execute(
                                """
                                SELECT seq, author, body FROM swarm_messages
                                WHERE swarm_id = ? AND seq >= ? AND (author = ? OR mentions_json LIKE ?)
                                ORDER BY seq DESC LIMIT 8
                                """,
                                (swarm_id, s_compact, b_item.fork_from, f'%"{b_item.fork_from}"%'),
                            ) as cur_fk:
                                f_rows = await cur_fk.fetchall()
                            if f_rows:
                                snippets = [
                                    f"#{r['seq']} ({r['author']}): {str(r['body'])[:360]}"
                                    for r in reversed(f_rows)
                                ]
                                fork_context = "\n".join(snippets)

                        branch_name = (
                            (b_item.branch_name or f"swarm/{swarm_id}/{m_name}")
                            if eff_ws in ("worktree", "branch")
                            else None
                        )

                        initial_state = (
                            "spawning"
                            if resolved_driver in ("paseo", "cli", "agy_ls")
                            else "waiting"
                        )
                        for ch in full_channels:
                            await tx_db.execute(
                                """
                                INSERT OR IGNORE INTO swarm_channels (swarm_id, channel, topic, archived, created_by, created_at)
                                VALUES (?, ?, '', 0, ?, ?)
                                """,
                                (swarm_id, ch, payload.added_by, now),
                            )

                        cur_head_row = await _require_swarm_row(tx_db, swarm_id)
                        start_cursor = int(cur_head_row["head_seq"])

                        await tx_db.execute(
                            """
                            INSERT INTO swarm_members (
                                swarm_id, name, node_id, agent_kind, driver, provider_model, model_family,
                                role, workspace_mode, worktree_path, branch_name, base_commit,
                                owned_paths_json, channels_json, lease_ids_json,
                                state, last_seen_seq, heartbeat_at, added_by, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                swarm_id,
                                m_name,
                                target_node,
                                resolved_ak,
                                resolved_driver,
                                resolved_pm,
                                resolved_family,
                                b_item.role,
                                eff_ws,
                                b_item.worktree_path,
                                branch_name,
                                str(fresh_swarm["base_commit"] or ""),
                                json.dumps(b_item.owned_paths, ensure_ascii=False),
                                json.dumps(full_channels, ensure_ascii=False),
                                json.dumps(acquired_lease_ids),
                                initial_state,
                                start_cursor,
                                now,
                                payload.added_by,
                                now,
                                now,
                            ),
                        )

                        if resolved_driver in ("paseo", "cli", "agy_ls"):
                            spawn_params: dict[str, Any] = {
                                "member_name": m_name,
                                "role": b_item.role,
                                "driver": resolved_driver,
                                "requested_driver": str(b_item.driver or "auto"),
                                "agent_kind": resolved_ak,
                                "provider_model": resolved_pm,
                                "model_family": resolved_family,
                                "reasoning_effort": b_item.reasoning_effort,
                                "workspace_mode": eff_ws,
                                "worktree_path": b_item.worktree_path,
                                "branch_name": branch_name,
                                "base_branch": str(fresh_swarm["base_branch"] or ""),
                                "base_commit": str(fresh_swarm["base_commit"] or ""),
                                "repo_root": str(fresh_swarm["repo_root"] or ""),
                                "home_node": str(fresh_swarm["home_node"]),
                                "owned_paths": b_item.owned_paths,
                                "channels": full_channels,
                                "brief": m_brief,
                                "fork_context": fork_context,
                            }
                            spawn_params.update(_extract_timeout_overrides(b_item))
                            await _enqueue_swarm_task(
                                tx_db,
                                bus,
                                swarm_id=swarm_id,
                                target_node=target_node,
                                member_name=m_name,
                                action="spawn_worker",
                                params=spawn_params,
                                now=now,
                                notify_immediately=False,
                            )
                            deferred_fx["nodes_to_notify"].add(target_node)

                        newly_inserted_names.add(m_name)
                        async with tx_db.execute(
                            "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                            (swarm_id, m_name),
                        ) as cur_cr:
                            created_row = await cur_cr.fetchone()
                        assert created_row is not None
                        full_ser = _serialize_member_row(created_row, include_patch=False, compact=False)
                        full_ser["selection_source"] = selection_src
                        ws_members_full.append(full_ser)
                        ser_created = _serialize_member_row(
                            created_row,
                            include_patch=False,
                            compact=payload.compact_response,
                        )
                        ser_created["selection_source"] = selection_src
                        created_members.append(ser_created)
                        if m_brief:
                            briefs_to_post.append((m_name, post_channel, m_brief, _extract_timeout_overrides(b_item)))

                    # 在同一事务内公开写入每个成员的 Brief，并仅将真正新建成员的起始游标初始化到启动 Brief 之后
                    for m_name, ch, m_brief, brief_to in briefs_to_post:
                        msg = await append_board_message(
                            db,
                            bus,
                            ws_manager,
                            swarm_id=swarm_id,
                            channel=ch,
                            author=payload.added_by,
                            text=f"@{m_name} {m_brief}",
                            kind="brief",
                            meta={"target_member": m_name},
                            now=now,
                            coordinator_epoch=payload.coordinator_epoch,
                            wake_param_overrides=({m_name: brief_to} if brief_to else None),
                            require_epoch_when_taken_over=require_epoch_when_taken_over,
                            _tx_db=tx_db,
                            _deferred_side_effects=deferred_fx,
                        )
                        posted_briefs.append(msg)
                        if m_name in newly_inserted_names:
                            async with tx_db.execute(
                                """
                                SELECT task_id, params_json FROM swarm_tasks
                                WHERE swarm_id = ? AND member_name = ? AND action = 'spawn_worker' AND status = 'queued'
                                ORDER BY task_seq DESC, rowid DESC LIMIT 1
                                """,
                                (swarm_id, m_name),
                            ) as cur_sp_b:
                                sp_b_row = await cur_sp_b.fetchone()
                            if sp_b_row is not None:
                                sp_p = _safe_json_loads(sp_b_row["params_json"], {})
                                sp_p["brief_seq"] = int(msg["seq"])
                                await tx_db.execute(
                                    "UPDATE swarm_tasks SET params_json = ? WHERE task_id = ?",
                                    (json.dumps(sp_p, ensure_ascii=False), str(sp_b_row["task_id"])),
                                )

                    if posted_briefs and newly_inserted_names:
                        max_brief_seq = max(m["seq"] for m in posted_briefs)
                        for cm in created_members:
                            if cm["name"] in newly_inserted_names:
                                await tx_db.execute(
                                    "UPDATE swarm_members SET last_seen_seq = MAX(last_seen_seq, ?) WHERE swarm_id = ? AND name = ?",
                                    (max_brief_seq, swarm_id, cm["name"]),
                                )
                                cm["last_seen_seq"] = max(cm["last_seen_seq"], max_brief_seq)
                        for ws_m in ws_members_full:
                            if ws_m["name"] in newly_inserted_names:
                                ws_m["last_seen_seq"] = max(ws_m["last_seen_seq"], max_brief_seq)

    # 仅在全批次事务成功 COMMIT 后再唤醒目标节点守护进程与广播 WebSocket
    for nid in deferred_fx.get("nodes_to_notify", set()):
        bus.notify_node(str(nid))
    if posted_briefs or created_members:
        bus.notify_swarm(swarm_id)
    for post_ev in deferred_fx.get("ws_posts", []):
        await _broadcast_swarm_event(
            ws_manager,
            event="post",
            swarm_id=swarm_id,
            data=post_ev,
            now=now,
        )
    for ws_cm in ws_members_full:
        await _broadcast_swarm_event(
            ws_manager,
            event="member_state",
            swarm_id=swarm_id,
            data={"member": ws_cm},
            now=now,
        )

    open_board_url = f"{request.app.state.settings.public_url.rstrip('/')}/#swarm={swarm_id}"
    if payload.compact_response:
        compact_detail = await get_swarm_detail_impl(
            db,
            swarm_id,
            include_patches=False,
            bus=bus,
            compact=True,
            include_retired=False,
        )
        async with db.execute(
            "SELECT name FROM swarm_members WHERE swarm_id = ? AND state != 'killed' ORDER BY CASE WHEN name = 'coordinator' THEN 0 ELSE 1 END, rowid ASC",
            (swarm_id,),
        ) as cur_ord:
            live_ordered_names = [str(r["name"]) for r in await cur_ord.fetchall()]
        live_idx_by_name = {nm: idx for idx, nm in enumerate(live_ordered_names)}

        ordered_created = sorted(
            created_members,
            key=lambda m: live_idx_by_name.get(str(m.get("name") or ""), 999999),
        )
        all_brief_receipts = sorted(
            [
                {
                    "seq": int(m["seq"]),
                    "channel": str(m["channel"]),
                    "target": (m.get("meta") or {}).get("target_member"),
                    "bytes": len(str(m.get("body") or "").encode("utf-8", errors="replace")),
                }
                for m in posted_briefs
            ],
            key=lambda r: live_idx_by_name.get(str(r.get("target") or ""), 999999),
        )
        shown_members = list(ordered_created[:COMPACT_MEMBER_PAGE_LIMIT])
        shown_receipts = list(all_brief_receipts[:COMPACT_MEMBER_PAGE_LIMIT])
        compact_add_res: dict[str, Any] = {
            "ok": True,
            "swarm_id": swarm_id,
            "members": shown_members,
            "posted_brief_receipts": shown_receipts,
            "open_board": open_board_url,
        }
        if len(ordered_created) <= 3 and "roster_markdown" in compact_detail:
            compact_add_res["roster_markdown"] = compact_detail["roster_markdown"]
        if compact_detail.get("compaction_recommended"):
            compact_add_res["compaction_recommended"] = True
            compact_add_res["compaction_hint"] = compact_detail.get("compaction_hint")

        def _sync_add_page_meta() -> None:
            compact_add_res["members"] = shown_members
            compact_add_res["posted_brief_receipts"] = shown_receipts
            rem_m = max(0, len(ordered_created) - len(shown_members))
            rem_r = max(0, len(all_brief_receipts) - len(shown_receipts))
            if rem_m > 0:
                compact_add_res["members_truncated_count"] = rem_m
                first_trunc_name = str(ordered_created[len(shown_members)]["name"])
                compact_add_res["next_member_offset"] = live_idx_by_name.get(
                    first_trunc_name,
                    len(shown_members) + 1,
                )
            else:
                compact_add_res.pop("members_truncated_count", None)
                compact_add_res.pop("next_member_offset", None)
            if rem_r > 0:
                compact_add_res["receipts_truncated_count"] = rem_r
            else:
                compact_add_res.pop("receipts_truncated_count", None)

        _sync_add_page_meta()
        _enforce_compact_payload_budget(
            compact_add_res,
            max_bytes=3950,
            sync_page_cb=_sync_add_page_meta,
        )
        return compact_add_res

    full_detail = await get_swarm_detail_impl(db, swarm_id, include_patches=False, bus=bus)
    src_map = {cm["name"]: cm.get("selection_source") for cm in created_members}
    for m_item in full_detail["members"]:
        if m_item["name"] in src_map and src_map[m_item["name"]]:
            m_item["selection_source"] = src_map[m_item["name"]]
    prev_summary = full_detail.get("assignment_summary") or {}
    qmap_existing = {
        (str(r.get("node_id") or ""), canonicalize_provider(str(r.get("provider_model") or "").split("/", 1)[0])): str(r.get("quota_note") or "")
        for r in (prev_summary.get("roster") or [])
        if r.get("quota_note")
    }
    assignment_summary = build_assignment_summary(
        full_detail["swarm"],
        full_detail["members"],
        recommendations=prev_summary.get("recommendations"),
        recommendations_markdown=str(prev_summary.get("recommendations_markdown") or ""),
        quota_notes_by_np=qmap_existing,
    )

    return {
        "ok": True,
        "swarm_id": swarm_id,
        "members": created_members,
        "posted_briefs": posted_briefs,
        "assignment_summary": assignment_summary,
        "open_board": open_board_url,
    }


async def apply_daemon_task_progress_impl(
    request: Request,
    *,
    task_id: str,
    caller_node: str,
    state: str = "working",
    driver: str | None = None,
    driver_session_id: str | None = None,
    worktree_path: str | None = None,
    branch_name: str | None = None,
    head_commit: str | None = None,
) -> dict[str, Any]:
    """仅限已认领 running 任务的所属节点守护进程上报 Worker 运行态与会话句柄（独立于总控代际，严验 task/member/node 三元组）。"""
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    ws_manager: ConnectionManager | None = getattr(request.app.state, "ws_manager", None)
    now = int(time.time())
    if state not in ("spawning", "working", "stopping", "killing"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Daemon progress state must be spawning, working, stopping, or killing",
        )

    expired_flag = False
    is_control_check = state in ("stopping", "killing")
    async with bus.write_lock:
        async with _isolated_tx_conn(db) as tx_db:
            now = int(time.time())
            async with tx_db.execute("SELECT * FROM swarm_tasks WHERE task_id = ?", (task_id,)) as cur_t:
                trow = await cur_t.fetchone()
            if trow is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Swarm task not found")
            if str(trow["target_node"]) != caller_node:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Node mismatch for task")
            if str(trow["status"]) != "running":
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Swarm task {task_id} is not running")
            if int(trow["expires_at"]) <= now:
                await tx_db.execute(
                    "UPDATE swarm_tasks SET status = 'expired', finished_at = COALESCE(finished_at, ?) WHERE task_id = ?",
                    (now, task_id),
                )
                expired_flag = True
            else:
                sid = str(trow["swarm_id"])
                mname = str(trow["member_name"])
                t_action = str(trow["action"] or "")
                t_seq = int(dict(trow).get("task_seq") or 0)
                await _require_swarm_row(tx_db, sid)
                async with tx_db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (sid, mname),
                ) as cur_m:
                    mem_row = await cur_m.fetchone()
                if mem_row is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Member {mname} not found")
                if str(mem_row["node_id"]) != caller_node:
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Node mismatch for member")
                if str(mem_row["state"]) == "killed" and not (t_action == "kill_worker" and state == "killing"):
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Member @{mname} is already killed")
                # 严格按任务 action 限定合法的 progress 状态类型，杜绝 refresh_diff/merge_slice 等非执行任务通过 progress 覆写席位句柄或状态
                if t_action in ("spawn_worker", "wake_worker", "switch_model"):
                    allowed_prog_states = ("spawning", "working")
                elif t_action == "stop_worker":
                    allowed_prog_states = ("stopping",)
                elif t_action == "kill_worker":
                    allowed_prog_states = ("killing",)
                else:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "TASK_PROGRESS_NOT_ALLOWED",
                            "message": f"Task action {t_action} is not permitted to report member execution progress",
                        },
                    )
                if state not in allowed_prog_states:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "TASK_PROGRESS_STATE_MISMATCH",
                            "message": f"Progress state {state!r} invalid for task action {t_action!r}",
                        },
                    )
                cur_active_tid = dict(mem_row).get("active_task_id")
                cur_task_ep = int(dict(mem_row).get("task_epoch") or 0)
                if (cur_active_tid != task_id) or (
                    t_seq > 0 and t_seq < cur_task_ep
                ):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={"code": "TASK_SUPERSEDED", "message": f"Swarm task {task_id} has been superseded"},
                    )

                if not is_control_check:
                    t_params_prog = _safe_json_loads(trow["params_json"], {})
                    prog_ws_mode = str(
                        (t_params_prog.get("workspace_mode") if isinstance(t_params_prog, dict) else None)
                        or mem_row["workspace_mode"]
                        or "inherit"
                    ).strip()
                    if prog_ws_mode not in ("worktree", "branch") or (
                        worktree_path and "matrix-swarm-scratch" in str(worktree_path)
                    ):
                        branch_name = None
                await tx_db.execute(
                    "UPDATE swarm_tasks SET expires_at = MAX(expires_at, ?) WHERE task_id = ?",
                    (now + DEFAULT_TASK_TTL_SEC, task_id),
                )
                if driver_session_id or driver:
                    prev_res_obj = _safe_json_loads(trow["result_json"], {})
                    if not isinstance(prev_res_obj, dict):
                        prev_res_obj = {}
                    if driver:
                        prev_res_obj["progress_driver"] = driver
                    if driver_session_id:
                        prev_res_obj["progress_driver_session_id"] = driver_session_id
                    if worktree_path:
                        prev_res_obj["progress_worktree_path"] = worktree_path
                    if branch_name:
                        prev_res_obj["progress_branch_name"] = branch_name
                    # 若发生跨驱动切换（如已有 Paseo 句柄的席位降级为 CLI 执行），先将原驱动句柄转入待清账本，绝不丢失原 Paseo 清理记录
                    if (
                        not is_control_check
                        and driver
                        and mem_row["driver"]
                        and str(driver) != str(mem_row["driver"])
                        and mem_row["driver_session_id"]
                    ):
                        old_pt_list = list(prev_res_obj.get("pending_cleanup_targets") or [])
                        old_sid_v = str(mem_row["driver_session_id"])
                        old_drv_v = str(mem_row["driver"])
                        if not any(
                            isinstance(x, dict)
                            and str(x.get("driver") or "") == old_drv_v
                            and str(x.get("driver_session_id") or "") == old_sid_v
                            for x in old_pt_list
                        ):
                            old_pt_list.append(
                                {
                                    "driver": old_drv_v,
                                    "driver_session_id": old_sid_v,
                                    "worktree_path": mem_row["worktree_path"],
                                    "branch_name": mem_row["branch_name"],
                                }
                            )
                            prev_res_obj["pending_cleanup_targets"] = old_pt_list
                    await tx_db.execute(
                        "UPDATE swarm_tasks SET result_json = ? WHERE task_id = ? AND status = 'running'",
                        (json.dumps(prev_res_obj, ensure_ascii=False), task_id),
                    )
                if not is_control_check:
                    prog_drv_changed = 1 if (driver and mem_row["driver"] and str(driver) != str(mem_row["driver"])) else 0
                    await tx_db.execute(
                        """
                        UPDATE swarm_members
                        SET state = ?,
                            driver = COALESCE(?, driver),
                            driver_session_id = CASE WHEN ? THEN ? ELSE COALESCE(?, driver_session_id) END,
                            worktree_path = COALESCE(?, worktree_path),
                            branch_name = COALESCE(?, branch_name),
                            head_commit = COALESCE(?, head_commit),
                            heartbeat_at = ?,
                            updated_at = ?
                        WHERE swarm_id = ? AND name = ?
                        """,
                        (
                            state,
                            driver,
                            prog_drv_changed,
                            driver_session_id,
                            driver_session_id,
                            worktree_path,
                            branch_name,
                            head_commit,
                            now,
                            now,
                            sid,
                            mname,
                        ),
                    )
                async with tx_db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (sid, mname),
                ) as cur_u:
                    updated = await cur_u.fetchone()
                assert updated is not None
                serialized = _serialize_member_row(updated)

    if expired_flag:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Swarm task {task_id} has expired")

    bus.notify_swarm(sid)
    await _broadcast_swarm_event(
        ws_manager,
        event="member_state",
        swarm_id=sid,
        data={"member": serialized},
        now=now,
    )
    return {"ok": True, "member": serialized}


async def _get_member_min_resumable_seq(
    tx_db: aiosqlite.Connection,
    swarm_id: str,
    member_name: str,
) -> int:
    """获取最近一次重置会话的 switch_model 代际序号下界；早于该代际的旧会话仅可清理，绝不可重新绑定为恢复句柄。"""
    async with tx_db.execute(
        """
        SELECT task_seq, params_json
        FROM swarm_tasks
        WHERE swarm_id = ? AND member_name = ? AND action = 'switch_model'
        ORDER BY task_seq DESC, rowid DESC
        """,
        (swarm_id, member_name),
    ) as cur_sw:
        for sw_r in await cur_sw.fetchall():
            sw_p = _safe_json_loads(sw_r["params_json"], {})
            if isinstance(sw_p, dict) and not sw_p.get("driver_session_id"):
                return int(dict(sw_r).get("task_seq") or 0)
    return 0


async def _sanitize_legacy_polluted_member_workspace(
    tx_db: aiosqlite.Connection,
    swarm_id: str,
    mem_row: aiosqlite.Row | dict[str, Any],
    default_repo: str,
) -> dict[str, Any]:
    """升级兼容自愈：隔离并清除历史旧版控制任务（stop/kill）在缺乏同仓执行记录佐证时错填到成员表上的异仓/冲突句柄、旧 scratch 或异仓分支，保留已核实工作区。"""
    mem_d = dict(mem_row)
    cur_sid = str(mem_d.get("driver_session_id") or "").strip()
    cur_wt = str(mem_d.get("worktree_path") or "").strip()
    cur_br = str(mem_d.get("branch_name") or "").strip()
    if not cur_sid and not cur_wt and not cur_br:
        return mem_d

    async with tx_db.execute(
        "SELECT action, params_json, result_json FROM swarm_tasks WHERE swarm_id = ? AND member_name = ? ORDER BY rowid ASC",
        (swarm_id, str(mem_d["name"])),
    ) as cur_h:
        hist_rows = await cur_h.fetchall()
    if not hist_rows:
        return mem_d

    def_rp_s = (default_repo or "").strip()
    def_rp_n = os.path.normpath(def_rp_s) if def_rp_s else ""
    mem_name = str(mem_d["name"])
    mem_drv = str(mem_d.get("driver") or "paseo")
    mem_mode = str(mem_d.get("workspace_mode") or "inherit")

    corroborated_wts: set[str] = set()
    corroborated_brs: set[str] = set()
    if def_rp_s and mem_mode == "inherit":
        corroborated_wts.add(def_rp_s)
    if mem_mode == "worktree":
        corroborated_brs.add(f"swarm/{swarm_id}/{mem_name}")

    foreign_wts: set[str] = set()
    foreign_brs: set[str] = set()
    ctrl_only_wts: set[str] = set()
    ctrl_only_brs: set[str] = set()
    sid_repo_norms: dict[tuple[str, str], set[str]] = {}
    same_repo_handoffs: list[tuple[str, str, str, str]] = []

    for hr in hist_rows:
        r_act = str(hr["action"] or "")
        r_params = _safe_json_loads(hr["params_json"], {})
        if not isinstance(r_params, dict):
            r_params = {}
        r_obj = _safe_json_loads(hr["result_json"], {})
        if not isinstance(r_obj, dict):
            r_obj = {}
        is_bad = bool(r_obj.get("cwd_invalid"))

        if r_act in ("spawn_worker", "wake_worker", "switch_model"):
            has_ep = "repo_root" in r_params and r_params.get("repo_root") is not None
            ep_s = str(r_params.get("repo_root") or "").strip() if has_ep else def_rp_s
            ep_n = os.path.normpath(ep_s) if ep_s else ""
            same_exec = ep_n == def_rp_n
            hr_ws_san = str(r_params.get("workspace_mode") or mem_mode or "inherit").strip()
            hr_owns_br_san = hr_ws_san in ("worktree", "branch")
            if not is_bad:
                # 仅以执行任务实际回执（result / progress）确认过的工作区路径/分支作为同仓执行佐证（inherit 模式永不佐证任何分支！）
                for w_c in (r_obj.get("worktree_path"), r_obj.get("progress_worktree_path")):
                    if w_c:
                        (corroborated_wts if same_exec else foreign_wts).add(str(w_c).strip())
                if hr_owns_br_san:
                    for b_c in (r_obj.get("branch_name"), r_obj.get("progress_branch_name")):
                        if b_c:
                            (corroborated_brs if same_exec else foreign_brs).add(str(b_c).strip())
            row_pt_explicit_sids: set[tuple[str, str]] = set()
            for pt_chk in (r_obj.get("pending_cleanup_targets") or []):
                if isinstance(pt_chk, dict) and "repo_root" in pt_chk and pt_chk.get("repo_root") is not None:
                    d_chk = str(pt_chk.get("driver") or r_obj.get("driver") or r_obj.get("executed_driver") or r_params.get("driver") or mem_drv).strip()
                    s_chk = str(pt_chk.get("driver_session_id") or "").strip()
                    if d_chk and s_chk:
                        row_pt_explicit_sids.add((d_chk, s_chk))
            for sid_k, drv_k in (
                ("driver_session_id", r_obj.get("driver") or r_obj.get("executed_driver") or r_params.get("driver") or mem_drv),
                ("progress_driver_session_id", r_obj.get("progress_driver") or r_obj.get("driver") or r_params.get("driver") or mem_drv),
            ):
                sv = str(r_obj.get(sid_k) or "").strip()
                dv = str(drv_k or "").strip()
                if dv and sv and (dv, sv) not in row_pt_explicit_sids:
                    sid_repo_norms.setdefault((dv, sv), set()).add(ep_n)
        elif r_act in ("stop_worker", "kill_worker"):
            if r_obj.get("worktree_path"):
                ctrl_only_wts.add(str(r_obj["worktree_path"]).strip())
            if r_obj.get("branch_name"):
                ctrl_only_brs.add(str(r_obj["branch_name"]).strip())

        has_row_ep_san = "repo_root" in r_params and r_params.get("repo_root") is not None
        row_def_rp_san = str(r_params.get("repo_root") or "").strip() if has_row_ep_san else def_rp_s
        row_drv_san = str(
            r_obj.get("driver")
            or r_obj.get("executed_driver")
            or r_obj.get("progress_driver")
            or ("" if r_act in ("stop_worker", "kill_worker") else r_params.get("driver"))
            or mem_drv
        ).strip()
        for pt_src in (r_params.get("pending_cleanup_targets") or [], r_obj.get("pending_cleanup_targets") or []):
            for pt in pt_src:
                if not isinstance(pt, dict):
                    continue
                pt_d = str(pt.get("driver") or row_drv_san).strip()
                pt_s = str(pt.get("driver_session_id") or "").strip()
                has_pt_rp = "repo_root" in pt and pt.get("repo_root") is not None
                pt_has_wt_or_br = bool(str(pt.get("worktree_path") or "").strip() or str(pt.get("branch_name") or "").strip())
                pt_rp_s = str(pt.get("repo_root") or "").strip() if has_pt_rp else row_def_rp_san
                pt_rp_n = os.path.normpath(pt_rp_s) if pt_rp_s else ""
                if pt_d and pt_s:
                    if pt.get("repo_conflict"):
                        sid_repo_norms.setdefault((pt_d, pt_s), set()).update({"__conf_1__", "__conf_2__"})
                    elif (has_pt_rp or pt_has_wt_or_br) and not pt.get("cwd_invalid"):
                        sid_repo_norms.setdefault((pt_d, pt_s), set()).add(pt_rp_n)
                if (has_pt_rp or pt_has_wt_or_br) and pt_rp_n != def_rp_n:
                    if pt.get("worktree_path"):
                        foreign_wts.add(str(pt["worktree_path"]).strip())
                    if pt.get("branch_name"):
                        foreign_brs.add(str(pt["branch_name"]).strip())
                elif (
                    (has_pt_rp or pt_has_wt_or_br)
                    and pt_rp_n == def_rp_n
                    and not pt.get("repo_conflict")
                    and not pt.get("cwd_invalid")
                    and not pt.get("stopped")
                ):
                    pt_ws_san = str(
                        pt.get("workspace_mode")
                        or (r_params.get("workspace_mode") if r_act not in ("stop_worker", "kill_worker") else "")
                        or mem_mode
                        or "inherit"
                    ).strip()
                    same_repo_handoffs.append(
                        (
                            pt_d,
                            pt_s,
                            str(pt.get("worktree_path") or "").strip(),
                            str(pt.get("branch_name") or "").strip() if pt_ws_san in ("worktree", "branch") else "",
                        )
                    )

    for hd_d, hd_s, hd_w, hd_b in same_repo_handoffs:
        if hd_d and hd_s and len(sid_repo_norms.get((hd_d, hd_s), set())) > 1:
            continue
        if hd_w and hd_w not in foreign_wts:
            corroborated_wts.add(hd_w)
        if hd_b and hd_b not in foreign_brs:
            corroborated_brs.add(hd_b)

    cur_sid_norms = sid_repo_norms.get((mem_drv, cur_sid), set()) if cur_sid else set()
    bad_sid = bool(
        cur_sid
        and (
            len(cur_sid_norms) > 1
            or (len(cur_sid_norms) == 1 and next(iter(cur_sid_norms)) != def_rp_n)
        )
    )
    bad_wt = bool(
        cur_wt
        and (cur_wt not in corroborated_wts)
        and (
            (cur_wt in foreign_wts)
            or (cur_wt in ctrl_only_wts)
            or (bool(def_rp_s) and "matrix-swarm-scratch" in cur_wt)
        )
    )
    bad_br = bool(
        cur_br
        and (cur_br not in corroborated_brs)
        and (
            (mem_mode not in ("worktree", "branch"))
            or (cur_br in foreign_brs)
            or (cur_br in ctrl_only_brs)
        )
    )
    if not (bad_sid or bad_wt or bad_br):
        return mem_d

    clean_sid = None if bad_sid else mem_d.get("driver_session_id")
    clean_wt = None if bad_wt else mem_d.get("worktree_path")
    clean_br = (
        (f"swarm/{swarm_id}/{mem_name}" if mem_mode == "worktree" else None)
        if bad_br
        else mem_d.get("branch_name")
    )
    await tx_db.execute(
        """
        UPDATE swarm_members
        SET driver_session_id = ?,
            worktree_path = ?,
            branch_name = ?
        WHERE swarm_id = ? AND name = ?
        """,
        (clean_sid, clean_wt, clean_br, swarm_id, mem_name),
    )
    mem_d["driver_session_id"] = clean_sid
    mem_d["worktree_path"] = clean_wt
    mem_d["branch_name"] = clean_br
    return mem_d


async def _collect_member_pending_cleanup_targets(
    tx_db: aiosqlite.Connection,
    swarm_id: str,
    mem_row: aiosqlite.Row | dict[str, Any],
    repo_root: str,
) -> tuple[list[dict[str, Any]], set[str], set[str], set[str], set[str], set[str], set[tuple[str, ...]]]:
    """按每次任务实际执行的驱动与原始仓库汇总尚未完成清理的目标（严格分离目录已清证据与按仓分支已清证据）。"""
    mem_row = await _sanitize_legacy_polluted_member_workspace(tx_db, swarm_id, mem_row, repo_root)
    deleted_paseo_sids: set[str] = set()
    cleaned_cli_sids: set[str] = set()
    cleaned_wt_keys: set[str] = set()
    cleaned_repo_branches: set[str] = set()
    legacy_default_repo_wt_br_pairs: set[tuple[str, str]] = set()
    known_sid_repos: dict[tuple[str, str], str] = {}
    conflicted_sid_repos: set[tuple[str, str]] = set()
    invalid_paths: set[str] = set()
    pending_map: dict[tuple[str, ...], dict[str, Any]] = {}
    explicit_repo_pkeys: set[tuple[str, ...]] = set()
    explicit_pending_keys: set[tuple[str, ...]] = set()
    mem_name = str(mem_row["name"])
    mem_drv = str(mem_row["driver"] or "paseo")
    default_repo_stripped = (repo_root or "").strip()
    default_repo_norm_k = os.path.normpath(default_repo_stripped) if default_repo_stripped else ""

    async with tx_db.execute(
        """
        SELECT task_id, action, status, task_seq, params_json, result_json
        FROM swarm_tasks
        WHERE swarm_id = ? AND member_name = ?
        ORDER BY rowid ASC
        """,
        (swarm_id, mem_name),
    ) as cur_hist:
        hist_rows = await cur_hist.fetchall()

    exec_repo_wts: dict[str, set[str]] = {}
    exec_repo_brs: dict[str, set[str]] = {}
    ctrl_tainted_repo_wts: dict[str, set[str]] = {}
    ctrl_tainted_repo_brs: dict[str, set[str]] = {}
    mem_ws_mode_default = str(mem_row["workspace_mode"] or "inherit").strip()
    task_ws_modes: dict[str, str] = {}
    isolated_ws_sids: set[tuple[str, str, str]] = set()
    inherit_exec_sids: set[tuple[str, str, str]] = set()

    def _paths_same_loc_hub(p1: Any, p2: Any) -> bool:
        """Hub 与目标执行节点异机部署，严禁调用 Hub 本机 exists/samefile/realpath 臆断远端目录符号链接归属！"""
        s1 = str(p1 or "").strip()
        s2 = str(p2 or "").strip()
        if not s1 or not s2:
            return False
        return os.path.normpath(s1) == os.path.normpath(s2)

    def _filter_wt_br_by_ws_mode(
        ws_mode_s: str,
        raw_wt_v: Any,
        raw_br_v: Any,
        rp_str_v: str,
    ) -> tuple[Any, Any]:
        w_s = str(raw_wt_v or "").strip()
        is_main_repo_wt = _paths_same_loc_hub(w_s, rp_str_v)
        is_scratch_wt = bool(w_s and "matrix-swarm-scratch" in w_s)
        is_iso = ws_mode_s in ("worktree", "branch")
        clean_w = None if is_main_repo_wt else raw_wt_v
        clean_b = None if (not is_iso or is_main_repo_wt or is_scratch_wt) else raw_br_v
        return (clean_w, clean_b)

    for hr in hist_rows:
        hr_tid = str(dict(hr).get("task_id") or "")
        r_act = str(hr["action"] or "")
        r_st = str(hr["status"] or "")
        is_ctrl_0 = r_act in ("stop_worker", "kill_worker")
        r_params = _safe_json_loads(hr["params_json"], {})
        if not isinstance(r_params, dict):
            r_params = {}
        r_obj = _safe_json_loads(hr["result_json"], {})
        if not isinstance(r_obj, dict):
            r_obj = {}

        has_ep0 = "repo_root" in r_params and r_params.get("repo_root") is not None
        ep0_s = str(r_params.get("repo_root") or "").strip() if has_ep0 else default_repo_stripped
        ep0_n = os.path.normpath(ep0_s) if ep0_s else ""
        row_drv0 = str(
            r_obj.get("driver")
            or r_obj.get("executed_driver")
            or r_obj.get("progress_driver")
            or ("" if is_ctrl_0 else r_params.get("driver"))
            or mem_drv
        ).strip()

        if r_obj.get("invalid_worktree_path"):
            invalid_paths.add(str(r_obj["invalid_worktree_path"]))
        if r_obj.get("cwd_invalid") and r_obj.get("worktree_path"):
            invalid_paths.add(str(r_obj["worktree_path"]))

        if not is_ctrl_0:
            row_ws_0 = str(r_params.get("workspace_mode") or mem_ws_mode_default or "inherit").strip()
            if hr_tid:
                task_ws_modes[hr_tid] = row_ws_0
            has_prim0 = "primary_target_repo_root" in r_obj and r_obj.get("primary_target_repo_root") is not None
            top_base_rp0 = str(r_obj.get("primary_target_repo_root") or "").strip() if has_prim0 else ep0_s
            top_base_rn0 = os.path.normpath(top_base_rp0) if top_base_rp0 else ""
            if not r_obj.get("cwd_invalid"):
                for sid_k0, drv_k0 in (
                    ("driver_session_id", row_drv0),
                    ("progress_driver_session_id", str(r_obj.get("progress_driver") or row_drv0).strip()),
                ):
                    s_v0 = str(r_obj.get(sid_k0) or "").strip()
                    if drv_k0 and s_v0:
                        if row_ws_0 in ("worktree", "branch"):
                            isolated_ws_sids.add((drv_k0, s_v0, top_base_rn0))
                        else:
                            inherit_exec_sids.add((drv_k0, s_v0, top_base_rn0))
                # 独立按本轮执行仓与来源任务 workspace_mode 认定顶层 result/progress 输出（inherit 模式仅保留合法 scratch，绝不认领主仓或分支！）
                for w0 in (r_obj.get("worktree_path"), r_obj.get("progress_worktree_path")):
                    f_w0, _ = _filter_wt_br_by_ws_mode(row_ws_0, w0, None, top_base_rp0)
                    w0_s = str(f_w0 or "").strip()
                    if w0_s and w0_s not in invalid_paths and not (bool(top_base_rn0) and "matrix-swarm-scratch" in w0_s):
                        exec_repo_wts.setdefault(top_base_rn0, set()).add(w0_s)
                        ctrl_tainted_repo_wts.get(top_base_rn0, set()).discard(w0_s)
                for b0_idx, b0 in enumerate((r_obj.get("branch_name"), r_obj.get("progress_branch_name"))):
                    ref_w0 = r_obj.get("worktree_path") if b0_idx == 0 else r_obj.get("progress_worktree_path")
                    _, f_b0 = _filter_wt_br_by_ws_mode(row_ws_0, ref_w0, b0, top_base_rp0)
                    b0_s = str(f_b0 or "").strip()
                    if b0_s:
                        exec_repo_brs.setdefault(top_base_rn0, set()).add(b0_s)
                        ctrl_tainted_repo_brs.get(top_base_rn0, set()).discard(b0_s)
            for pt_exec in (r_obj.get("pending_cleanup_targets") or []):
                if not isinstance(pt_exec, dict) or pt_exec.get("cwd_invalid"):
                    continue
                pt_orig0 = str(pt_exec.get("origin_task_id") or "").strip()
                is_direct_turn_pt = bool(hr_tid and pt_orig0 == hr_tid)
                if pt_exec.get("stopped") and not is_direct_turn_pt:
                    continue
                pt_d0 = str(pt_exec.get("driver") or row_drv0).strip()
                pt_s0 = str(pt_exec.get("driver_session_id") or "").strip()
                has_pe_rp = "repo_root" in pt_exec and pt_exec.get("repo_root") is not None
                pe_rp_s = str(pt_exec.get("repo_root") or "").strip() if has_pe_rp else ep0_s
                pe_rp_n = os.path.normpath(pe_rp_s) if pe_rp_s else ""
                pt_wt_s0 = str(pt_exec.get("worktree_path") or "").strip()
                pt_wt_is_main_or_sc0 = bool(
                    _paths_same_loc_hub(pt_wt_s0, pe_rp_s)
                    or ("matrix-swarm-scratch" in pt_wt_s0)
                )
                # 严格按 (driver, sid, repo_norm) 与已知来源任务过滤：未知 origin_task_id（非本轮 hr_tid 且不在本群历史 task_ws_modes 中）绝不套用当前轮 inherit 模式！
                if pt_exec.get("workspace_mode"):
                    pt_ws_0 = str(pt_exec["workspace_mode"]).strip()
                elif pt_orig0 and pt_orig0 in task_ws_modes:
                    pt_ws_0 = task_ws_modes[pt_orig0]
                elif pt_orig0 and pt_orig0 == hr_tid:
                    pt_ws_0 = row_ws_0
                elif pt_d0 and pt_s0 and (pt_d0, pt_s0, pe_rp_n) in isolated_ws_sids:
                    pt_ws_0 = "worktree"
                elif pt_wt_is_main_or_sc0 or (pt_d0 and pt_s0 and (pt_d0, pt_s0, pe_rp_n) in inherit_exec_sids):
                    pt_ws_0 = "inherit"
                else:
                    pt_ws_0 = "worktree"
                if pt_ws_0 in ("worktree", "branch") and pt_d0 and pt_s0 and (pt_d0, pt_s0, pe_rp_n) not in inherit_exec_sids:
                    isolated_ws_sids.add((pt_d0, pt_s0, pe_rp_n))
                f_w_pe, f_b_pe = _filter_wt_br_by_ws_mode(
                    pt_ws_0,
                    pt_exec.get("worktree_path"),
                    pt_exec.get("branch_name"),
                    pe_rp_s,
                )
                # 不按上报先后排他压制未核实的多仓同路径或同名分支候选：仅拦截已被历史控制回执错拼污染或 stopped 转抄项，确保双仓候选完整保留待核验！
                w_pe = str(f_w_pe or "").strip()
                if w_pe and w_pe not in invalid_paths and not (bool(pe_rp_n) and "matrix-swarm-scratch" in w_pe):
                    if is_direct_turn_pt:
                        exec_repo_wts.setdefault(pe_rp_n, set()).add(w_pe)
                        ctrl_tainted_repo_wts.get(pe_rp_n, set()).discard(w_pe)
                    elif w_pe not in ctrl_tainted_repo_wts.get(pe_rp_n, set()):
                        exec_repo_wts.setdefault(pe_rp_n, set()).add(w_pe)
                b_pe = str(f_b_pe or "").strip()
                if b_pe:
                    if is_direct_turn_pt:
                        exec_repo_brs.setdefault(pe_rp_n, set()).add(b_pe)
                        ctrl_tainted_repo_brs.get(pe_rp_n, set()).discard(b_pe)
                    elif b_pe not in ctrl_tainted_repo_brs.get(pe_rp_n, set()):
                        exec_repo_brs.setdefault(pe_rp_n, set()).add(b_pe)
        else:
            ctrl_top_rp0 = ep0_s
            if r_act == "stop_worker" and "resumable_repo_root" in r_obj and r_obj.get("resumable_repo_root") is not None:
                ctrl_top_rp0 = str(r_obj.get("resumable_repo_root") or "").strip()
            elif "primary_target_repo_root" in r_obj and r_obj.get("primary_target_repo_root") is not None:
                ctrl_top_rp0 = str(r_obj.get("primary_target_repo_root") or "").strip()
            ctrl_check_items: list[tuple[str, str, str]] = [
                (
                    os.path.normpath(ctrl_top_rp0) if ctrl_top_rp0 else "",
                    str(r_obj.get("worktree_path") or "").strip(),
                    str(r_obj.get("branch_name") or "").strip(),
                )
            ]
            for pt_ctrl0 in (r_obj.get("pending_cleanup_targets") or []):
                if isinstance(pt_ctrl0, dict) and not pt_ctrl0.get("cwd_invalid"):
                    has_pc_rp = "repo_root" in pt_ctrl0 and pt_ctrl0.get("repo_root") is not None
                    pc_rp_s = str(pt_ctrl0.get("repo_root") or "").strip() if has_pc_rp else ep0_s
                    ctrl_check_items.append(
                        (
                            os.path.normpath(pc_rp_s) if pc_rp_s else "",
                            str(pt_ctrl0.get("worktree_path") or "").strip(),
                            str(pt_ctrl0.get("branch_name") or "").strip(),
                        )
                    )
            for c_rn0, c_w0, c_b0 in ctrl_check_items:
                if c_w0 and c_w0 not in exec_repo_wts.get(c_rn0, set()) and (
                    any(c_w0 in wset for rn, wset in exec_repo_wts.items() if rn != c_rn0)
                    or (bool(c_rn0) and "matrix-swarm-scratch" in c_w0)
                ):
                    ctrl_tainted_repo_wts.setdefault(c_rn0, set()).add(c_w0)
                if c_b0 and c_b0 not in exec_repo_brs.get(c_rn0, set()) and any(
                    c_b0 in bset for rn, bset in exec_repo_brs.items() if rn != c_rn0
                ):
                    ctrl_tainted_repo_brs.setdefault(c_rn0, set()).add(c_b0)

        def _record_known_pair_repo(d_val: str, s_val: str, rp_val: str) -> None:
            if not d_val or not s_val:
                return
            pair_k = (d_val, s_val)
            rp_norm_v = os.path.normpath(rp_val) if rp_val else ""
            if pair_k in known_sid_repos:
                prev_norm_v = os.path.normpath(known_sid_repos[pair_k]) if known_sid_repos[pair_k] else ""
                if prev_norm_v != rp_norm_v:
                    conflicted_sid_repos.add(pair_k)
            else:
                known_sid_repos[pair_k] = rp_val

        row_explicit_sids0: set[tuple[str, str]] = set()
        for pt_src_idx, pt_src in enumerate((r_params.get("pending_cleanup_targets") or [], r_obj.get("pending_cleanup_targets") or [])):
            for pt0 in pt_src:
                if isinstance(pt0, dict):
                    if pt0.get("cwd_invalid") and pt0.get("worktree_path"):
                        invalid_paths.add(str(pt0["worktree_path"]))
                    pt0_sid = str(pt0.get("driver_session_id") or "").strip()
                    pt0_drv = str(pt0.get("driver") or row_drv0).strip()
                    pt0_bad = bool(pt0.get("cwd_invalid")) or (
                        bool(pt0.get("worktree_path")) and str(pt0.get("worktree_path")) in invalid_paths
                    )
                    if pt_src_idx == 1 and pt0_drv and pt0_sid:
                        row_explicit_sids0.add((pt0_drv, pt0_sid))
                    if pt0_drv and pt0_sid and pt0.get("repo_conflict"):
                        conflicted_sid_repos.add((pt0_drv, pt0_sid))
                    if pt0_drv and pt0_sid and not pt0_bad:
                        if "repo_root" in pt0 and pt0.get("repo_root") is not None:
                            _record_known_pair_repo(pt0_drv, pt0_sid, str(pt0.get("repo_root") or "").strip())
                        elif str(pt0.get("worktree_path") or "").strip() or str(pt0.get("branch_name") or "").strip():
                            # 携带路径或分支且缺 repo_root / repo_root=None：按来源任务默认仓解析并参与跨仓冲突追踪！
                            _record_known_pair_repo(pt0_drv, pt0_sid, ep0_s)
        if r_act in ("spawn_worker", "wake_worker", "switch_model") and not r_obj.get("cwd_invalid"):
            top_has_wt_or_br0 = bool(str(r_obj.get("worktree_path") or "").strip() or str(r_obj.get("branch_name") or "").strip())
            prog_has_wt_or_br0 = bool(str(r_obj.get("progress_worktree_path") or "").strip() or str(r_obj.get("progress_branch_name") or "").strip())
            if r_obj.get("driver_session_id") and (has_ep0 or top_has_wt_or_br0):
                exec_d0 = str(r_obj.get("driver") or r_obj.get("executed_driver") or r_params.get("driver") or mem_drv).strip()
                exec_s0 = str(r_obj["driver_session_id"]).strip()
                if (exec_d0, exec_s0) not in row_explicit_sids0:
                    _record_known_pair_repo(exec_d0, exec_s0, ep0_s)
            if r_obj.get("progress_driver_session_id") and (has_ep0 or prog_has_wt_or_br0):
                prog_d0 = str(r_obj.get("progress_driver") or r_obj.get("driver") or r_params.get("driver") or mem_drv).strip()
                prog_s0 = str(r_obj["progress_driver_session_id"]).strip()
                if (prog_d0, prog_s0) not in row_explicit_sids0:
                    _record_known_pair_repo(prog_d0, prog_s0, ep0_s)

        for ds in (r_obj.get("deleted_session_ids") or []):
            if ds:
                deleted_paseo_sids.add(str(ds))
        for c_cli in (r_obj.get("cleaned_cli_session_ids") or []):
            if c_cli:
                cleaned_cli_sids.add(str(c_cli))
        has_row_repo_branches = "cleaned_repo_branches" in r_obj
        if has_row_repo_branches:
            for rbk in (r_obj.get("cleaned_repo_branches") or []):
                if rbk:
                    cleaned_repo_branches.add(str(rbk))
        for wk in (r_obj.get("cleaned_worktree_keys") or []):
            if wk:
                wk_str = str(wk)
                cleaned_wt_keys.add(wk_str)
                # 按每条历史回执自身的协议版本独立提取：旧回执（不含 cleaned_repo_branches）记录的 路径|分支 证据绝不因后续新回执出现而失效！
                if not has_row_repo_branches and "|" in wk_str:
                    wk_wt, wk_br = wk_str.split("|", 1)
                    if wk_wt.strip() and wk_br.strip():
                        legacy_default_repo_wt_br_pairs.add((wk_wt.strip(), wk_br.strip()))

        # 兼容旧回执字段及无扩展回执的成功 kill_worker
        if (
            "deleted_session_ids" not in r_obj
            and "stopped_session_ids" not in r_obj
            and r_act in ("kill_worker", "spawn_worker")
        ):
            for cs in (r_obj.get("cleaned_session_ids") or []):
                if cs:
                    deleted_paseo_sids.add(str(cs))
        if (
            r_act == "kill_worker"
            and r_st == "succeeded"
            and "deleted_session_ids" not in r_obj
            and "cleaned_cli_session_ids" not in r_obj
            and "cleaned_worktree_keys" not in r_obj
            and "cleaned_session_ids" not in r_obj
        ):
            kp_drv = str(r_params.get("driver") or "")
            kp_sid = str(r_params.get("driver_session_id") or "").strip()
            if kp_drv in ("cli", "agy_ls") and kp_sid:
                cleaned_cli_sids.add(kp_sid)
            kp_wt = str(r_params.get("worktree_path") or "").strip()
            kp_br = str(r_params.get("branch_name") or "").strip()
            if kp_wt and kp_wt not in invalid_paths:
                cleaned_wt_keys.add(kp_wt)
            if kp_br and (not kp_wt or kp_wt not in invalid_paths):
                cleaned_repo_branches.add(f"{(repo_root or '').strip()}|{kp_br}")

    def _is_sid_cleaned(drv_name: str, sid_val: str) -> bool:
        if drv_name == "paseo":
            return sid_val in deleted_paseo_sids
        return sid_val in cleaned_cli_sids

    def _is_branch_cleaned(s_repo: str, s_wt: str, s_br: str) -> bool:
        if not s_br:
            return True
        eff_r = (s_repo if s_repo is not None else default_repo_stripped).strip()
        if f"{eff_r}|{s_br}" in cleaned_repo_branches:
            return True
        # 旧版回执（无 cleaned_repo_branches）按条保留：仅限群默认仓且路径+分支全等匹配，命中后合并入按仓集合供重试一致传递！
        if eff_r == default_repo_stripped and s_wt and (s_wt, s_br) in legacy_default_repo_wt_br_pairs:
            cleaned_repo_branches.add(f"{default_repo_stripped}|{s_br}")
            return True
        return False

    def _is_dir_cleaned(s_wt: str) -> bool:
        if not s_wt:
            return True
        return any(
            bool(k.split("|", 1)[0]) and k.split("|", 1)[0] == s_wt
            for k in cleaned_wt_keys
        )

    def _sanitize_wt_br(raw_wt: Any, raw_br: Any, is_bad_cwd: bool, raw_repo: Any = None) -> tuple[str | None, str | None]:
        if is_bad_cwd:
            return None, None
        s_wt = str(raw_wt).strip() if raw_wt else ""
        s_br = str(raw_br).strip() if raw_br else ""
        s_repo = str(raw_repo if raw_repo is not None else (repo_root or "")).strip()
        if s_wt and s_wt in invalid_paths:
            return None, None
        wt_done = _is_dir_cleaned(s_wt)
        br_done = _is_branch_cleaned(s_repo, s_wt, s_br)
        out_wt = None if wt_done else s_wt
        out_br = None if br_done else s_br
        return out_wt, out_br

    def _upsert_cand(
        cand: dict[str, Any],
        *,
        is_explicit: bool = False,
        source_default_repo: str | None = None,
    ) -> None:
        eff_source_repo = default_repo_stripped if source_default_repo is None else source_default_repo.strip()
        psid = str(cand.get("driver_session_id") or "").strip()
        c_drv = str(cand.get("driver") or mem_drv or "paseo")
        is_bad_cwd = bool(cand.get("cwd_invalid")) or (
            bool(cand.get("worktree_path")) and str(cand.get("worktree_path")) in invalid_paths
        )
        # 严格区分显式空串 repo_root=""（如无仓 scratch CLI 会话）与字段缺失（None / 未携带）！
        has_own_repo = ("repo_root" in cand) and (cand.get("repo_root") is not None)
        raw_has_wt_or_br = bool(str(cand.get("worktree_path") or "").strip() or str(cand.get("branch_name") or "").strip())
        if is_bad_cwd:
            c_repo_raw = ""
        elif has_own_repo:
            c_repo_raw = str(cand.get("repo_root")).strip()
        elif raw_has_wt_or_br:
            # 与 SDK 一致：带路径或分支且缺字段/None 时严格按来源任务默认仓解析，绝不跨仓借用同 ID 其他记录的仓库！
            c_repo_raw = eff_source_repo
        elif psid:
            existing_for_pair = [
                k for k in pending_map if len(k) == 3 and k[0] == c_drv and k[1] == psid
            ]
            if (c_drv, psid) in conflicted_sid_repos or len(existing_for_pair) > 1:
                if cand.get("stopped"):
                    for mk in existing_for_pair:
                        pending_map[mk]["stopped"] = True
                    if existing_for_pair:
                        return
                elif existing_for_pair:
                    return
                c_repo_raw = eff_source_repo
            elif len(existing_for_pair) == 1:
                c_repo_raw = str(pending_map[existing_for_pair[0]].get("repo_root") or "")
            elif (c_drv, psid) in known_sid_repos:
                c_repo_raw = known_sid_repos[(c_drv, psid)]
            else:
                c_repo_raw = eff_source_repo
        else:
            c_repo_raw = eff_source_repo
        c_wt, c_br = _sanitize_wt_br(cand.get("worktree_path"), cand.get("branch_name"), is_bad_cwd, c_repo_raw)
        if psid:
            if _is_sid_cleaned(c_drv, psid):
                # 会话本身已确认删除/清理，但若其关联的工作树或分支尚未清理，必须独立降级为无会话 ID 的工作树待清目标！
                if not c_wt and not c_br:
                    return
                psid = ""
                c_drv = "cli"
                pkey: tuple[str, ...] = ("__wt__", f"{c_repo_raw}|{c_wt or ''}|{c_br or ''}")
            else:
                # 按 (driver, sid, repo_norm) 三元组保留各仓完整原始记录，严禁将异仓旧分支/旧 scratch 跨记录拼接到另一仓库！
                repo_norm_slot = "__bad__" if is_bad_cwd else (os.path.normpath(c_repo_raw) if c_repo_raw else "")
                pkey = (c_drv, psid, repo_norm_slot)
        else:
            if not c_wt and not c_br:
                return
            c_drv = "cli"
            pkey = ("__wt__", f"{c_repo_raw}|{c_wt or ''}|{c_br or ''}")
        if is_explicit:
            explicit_pending_keys.add(pkey)
        c_repo = c_repo_raw
        c_seq = int(cand.get("task_seq") or 0)
        c_pm = str(cand.get("provider_model") or "")
        c_fam = str(cand.get("model_family") or "")
        if pkey not in pending_map:
            pending_map[pkey] = {
                "driver": c_drv,
                "driver_session_id": psid,
                "worktree_path": c_wt,
                "branch_name": c_br,
                "repo_root": c_repo,
                "cwd_invalid": is_bad_cwd,
                "task_seq": c_seq,
                "provider_model": c_pm,
                "model_family": c_fam,
            }
            if has_own_repo and not is_bad_cwd:
                explicit_repo_pkeys.add(pkey)
            if cand.get("stopped"):
                pending_map[pkey]["stopped"] = True
            if cand.get("repo_conflict"):
                pending_map[pkey]["repo_conflict"] = True
        else:
            ex = pending_map[pkey]
            if is_bad_cwd:
                ex["cwd_invalid"] = True
                ex["worktree_path"] = None
                ex["branch_name"] = None
                ex["repo_root"] = ""
            else:
                if c_wt and not ex.get("cwd_invalid"):
                    ex["worktree_path"] = c_wt
                if c_br and not ex.get("cwd_invalid"):
                    ex["branch_name"] = c_br
                if not ex.get("cwd_invalid"):
                    if has_own_repo:
                        ex["repo_root"] = c_repo
                        explicit_repo_pkeys.add(pkey)
                    elif pkey not in explicit_repo_pkeys and c_repo:
                        ex["repo_root"] = c_repo
            # 严格保留会话最初创建的执行代际：仅当原记录无代际 (<=0) 时补填，严禁用后续控制任务代际抬高旧会话恢复资格！
            if int(ex.get("task_seq") or 0) <= 0 and c_seq > 0:
                ex["task_seq"] = c_seq
            if c_pm and not ex.get("provider_model"):
                ex["provider_model"] = c_pm
            if c_fam and not ex.get("model_family"):
                ex["model_family"] = c_fam
            if cand.get("stopped"):
                ex["stopped"] = True
            if cand.get("repo_conflict"):
                ex["repo_conflict"] = True

    for hr2 in hist_rows:
        hr2_tid = str(dict(hr2).get("task_id") or "")
        r_act2 = str(hr2["action"] or "")
        is_ctrl_row = r_act2 in ("stop_worker", "kill_worker")
        r_params2 = _safe_json_loads(hr2["params_json"], {})
        if not isinstance(r_params2, dict):
            r_params2 = {}
        r_obj2 = _safe_json_loads(hr2["result_json"], {})
        if not isinstance(r_obj2, dict):
            continue
        row_seq = int(dict(hr2).get("task_seq") or 0)
        exec_row_seq = 0 if is_ctrl_row else row_seq
        row_bad_cwd = bool(r_obj2.get("cwd_invalid"))
        has_row_prim_repo = "primary_target_repo_root" in r_obj2 and r_obj2.get("primary_target_repo_root") is not None
        has_row_param_repo2 = ("repo_root" in r_params2) and (r_params2.get("repo_root") is not None)
        row_default_repo2 = str(r_params2.get("repo_root") or "").strip() if has_row_param_repo2 else default_repo_stripped
        has_exec_param_repo = (not is_ctrl_row) and has_row_param_repo2
        exec_param_repo_val = row_default_repo2
        row_drv = str(
            r_obj2.get("driver")
            or r_obj2.get("executed_driver")
            or r_obj2.get("progress_driver")
            or ("" if is_ctrl_row else r_params2.get("driver"))
            or mem_drv
        )
        row_pm = "" if is_ctrl_row else str(r_params2.get("provider_model") or "")
        row_fam = "" if is_ctrl_row else str(r_params2.get("model_family") or "")
        row_ws_2 = str(r_params2.get("workspace_mode") or mem_ws_mode_default or "inherit").strip()

        def _resolve_cand_ws_mode(
            cand_d: dict[str, Any],
            *,
            cand_drv_s: str,
            cand_sid_s: str,
            cand_rp_s: str,
            from_pending_list: bool = False,
        ) -> str:
            explicit_ws = str(cand_d.get("workspace_mode") or "").strip()
            if explicit_ws:
                return explicit_ws
            orig_tid_s = str(cand_d.get("origin_task_id") or "").strip()
            if orig_tid_s and orig_tid_s in task_ws_modes:
                return task_ws_modes[orig_tid_s]
            if orig_tid_s and hr2_tid and orig_tid_s == hr2_tid and not is_ctrl_row:
                return row_ws_2
            rp_n_chk = os.path.normpath(cand_rp_s) if cand_rp_s else ""
            w_chk = str(cand_d.get("worktree_path") or "").strip()
            b_chk = str(cand_d.get("branch_name") or "").strip()
            if _paths_same_loc_hub(w_chk, cand_rp_s) or ("matrix-swarm-scratch" in w_chk):
                return "inherit"
            if cand_drv_s and cand_sid_s and (cand_drv_s, cand_sid_s, rp_n_chk) in isolated_ws_sids:
                return "worktree"
            if cand_drv_s and cand_sid_s and (cand_drv_s, cand_sid_s, rp_n_chk) in inherit_exec_sids:
                return "inherit"
            if from_pending_list and (not orig_tid_s or orig_tid_s not in task_ws_modes):
                if (b_chk and b_chk in exec_repo_brs.get(rp_n_chk, set())) or (
                    w_chk and w_chk in exec_repo_wts.get(rp_n_chk, set())
                ):
                    return "worktree"
                return "worktree" if (b_chk or w_chk) else mem_ws_mode_default
            if not is_ctrl_row:
                return row_ws_2
            if (b_chk and b_chk in exec_repo_brs.get(rp_n_chk, set())) or (
                w_chk and w_chk in exec_repo_wts.get(rp_n_chk, set())
            ):
                return "worktree"
            return mem_ws_mode_default

        def _strip_spliced_pending_fields(cand_d: dict[str, Any], *, from_pending_list: bool = False) -> dict[str, Any]:
            """隔离历史旧版控制回执、升级前 inherit 执行回执及后续转抄旧账本中不归属的分支或跨仓错拼项，保留会话与合法 scratch。"""
            if cand_d.get("cwd_invalid"):
                return cand_d
            if "repo_root" in cand_d and cand_d.get("repo_root") is not None:
                rp_s_c = str(cand_d.get("repo_root") or "").strip()
            else:
                rp_s_c = row_default_repo2
            c_drv_c = str(cand_d.get("driver") or row_drv).strip()
            c_sid_c = str(cand_d.get("driver_session_id") or "").strip()
            eff_ws_c = _resolve_cand_ws_mode(
                cand_d,
                cand_drv_s=c_drv_c,
                cand_sid_s=c_sid_c,
                cand_rp_s=rp_s_c,
                from_pending_list=from_pending_list,
            )
            ws_wt_c, ws_br_c = _filter_wt_br_by_ws_mode(
                eff_ws_c,
                cand_d.get("worktree_path"),
                cand_d.get("branch_name"),
                rp_s_c,
            )
            out_base_c = dict(cand_d)
            out_base_c["worktree_path"] = ws_wt_c
            out_base_c["branch_name"] = ws_br_c
            if not is_ctrl_row:
                if not from_pending_list:
                    return out_base_c
                if hr2_tid and str(out_base_c.get("origin_task_id") or "") == hr2_tid and not out_base_c.get("stopped"):
                    return out_base_c
            rp_n_c = os.path.normpath(rp_s_c) if rp_s_c else ""
            w_c = str(out_base_c.get("worktree_path") or "").strip()
            b_c = str(out_base_c.get("branch_name") or "").strip()
            if not w_c and not b_c:
                return out_base_c
            out_c = dict(out_base_c)
            if w_c:
                corroborated_here_w = w_c in exec_repo_wts.get(rp_n_c, set())
                corroborated_elsewhere_w = any(
                    w_c in wset for rn, wset in exec_repo_wts.items() if rn != rp_n_c
                ) or (bool(rp_n_c) and "matrix-swarm-scratch" in w_c)
                if corroborated_elsewhere_w and not corroborated_here_w:
                    out_c["worktree_path"] = None
            if b_c:
                corroborated_here_b = b_c in exec_repo_brs.get(rp_n_c, set())
                corroborated_elsewhere_b = any(
                    b_c in bset for rn, bset in exec_repo_brs.items() if rn != rp_n_c
                )
                if (corroborated_elsewhere_b and not corroborated_here_b) or (
                    is_ctrl_row and not corroborated_here_b and mem_ws_mode_default not in ("worktree", "branch")
                ):
                    out_c["branch_name"] = None
            return out_c

        explicit_drv_sids_in_row: set[tuple[str, str]] = set()
        for pt in (r_obj2.get("pending_cleanup_targets") or []):
            if isinstance(pt, dict):
                eff_pt_drv = str(pt.get("driver") or row_drv).strip()
                pt_sid_s = str(pt.get("driver_session_id") or "").strip()
                if eff_pt_drv and pt_sid_s:
                    explicit_drv_sids_in_row.add((eff_pt_drv, pt_sid_s))
                _upsert_cand(
                    _strip_spliced_pending_fields(
                        {
                            "driver": eff_pt_drv,
                            "provider_model": pt.get("provider_model") or row_pm,
                            "model_family": pt.get("model_family") or row_fam,
                            **pt,
                            "task_seq": int(pt.get("task_seq") or exec_row_seq),
                        },
                        from_pending_list=True,
                    ),
                    is_explicit=True,
                    source_default_repo=row_default_repo2,
                )
        if r_act2 == "stop_worker":
            top_drv_of_row = str(r_obj2.get("resumable_driver") or r_obj2.get("driver") or "").strip()
        elif r_act2 == "kill_worker":
            top_drv_of_row = str(r_obj2.get("driver") or r_obj2.get("primary_target_driver") or r_params2.get("driver") or "").strip()
        else:
            top_drv_of_row = row_drv.strip()

        for ssid in (r_obj2.get("stopped_session_ids") or []):
            if not ssid:
                continue
            ssid_s = str(ssid).strip()
            # 跳过已删除的 Paseo stopped ID 或同回执已由 pending_cleanup_targets 明确登记的 Paseo 会话，防止删除后重复派生错仓无 ID 目标！
            if not ssid_s or ssid_s in deleted_paseo_sids or ("paseo", ssid_s) in explicit_drv_sids_in_row:
                continue
            existing_paseo_keys = [
                k for k in pending_map if len(k) == 3 and k[0] == "paseo" and k[1] == ssid_s
            ]
            if existing_paseo_keys:
                for epk in existing_paseo_keys:
                    pending_map[epk]["stopped"] = True
            else:
                # 严格仅当顶层驱动确认为 paseo 且 ID 相同时才允许继承顶层路径、分支和恢复仓，绝不把 CLI 的分支拼给 Paseo 的仓！
                ssid_matches_top = (
                    (top_drv_of_row == "paseo")
                    and bool(r_obj2.get("driver_session_id"))
                    and (ssid_s == str(r_obj2.get("driver_session_id")).strip())
                )
                stop_cand_d: dict[str, Any] = {
                    "driver": "paseo",
                    "driver_session_id": ssid_s,
                    "worktree_path": (None if row_bad_cwd else r_obj2.get("worktree_path")) if ssid_matches_top else None,
                    "branch_name": (None if row_bad_cwd else r_obj2.get("branch_name")) if ssid_matches_top else None,
                    "cwd_invalid": row_bad_cwd,
                    "task_seq": exec_row_seq,
                    "provider_model": row_pm,
                    "model_family": row_fam,
                    "stopped": True,
                }
                if row_bad_cwd:
                    stop_cand_d["repo_root"] = ""
                elif ("paseo", ssid_s) in known_sid_repos and ("paseo", ssid_s) not in conflicted_sid_repos:
                    stop_cand_d["repo_root"] = known_sid_repos[("paseo", ssid_s)]
                elif ssid_matches_top and "resumable_repo_root" in r_obj2 and r_obj2.get("resumable_repo_root") is not None:
                    stop_cand_d["repo_root"] = str(r_obj2.get("resumable_repo_root") or "").strip()
                elif ssid_matches_top and has_row_prim_repo:
                    stop_cand_d["repo_root"] = str(r_obj2.get("primary_target_repo_root") or "").strip()
                _upsert_cand(
                    _strip_spliced_pending_fields(stop_cand_d),
                    is_explicit=False,
                    source_default_repo=row_default_repo2,
                )
        if r_obj2.get("driver_session_id") and r_act2 in ("spawn_worker", "wake_worker", "switch_model", "stop_worker", "kill_worker"):
            r_sid_s = str(r_obj2["driver_session_id"]).strip()
            if r_act2 == "stop_worker":
                eff_res_seq = int(r_obj2.get("resumable_task_seq") or 0)
                eff_res_drv = str(r_obj2.get("resumable_driver") or r_obj2.get("driver") or "paseo")
                eff_res_pm = str(r_obj2.get("resumable_provider_model") or "")
                eff_res_fam = ""
            elif r_act2 == "kill_worker":
                eff_res_seq = 0
                eff_res_drv = str(r_obj2.get("driver") or r_obj2.get("primary_target_driver") or r_params2.get("driver") or mem_drv)
                eff_res_pm = ""
                eff_res_fam = ""
            else:
                eff_res_seq = row_seq
                eff_res_drv = row_drv
                eff_res_pm = row_pm
                eff_res_fam = row_fam
            # 严格按完整 (driver, sid) 二元组去重，杜绝不同驱动恰好同 ID 时漏登或串仓！
            already_tracked_sid = ((eff_res_drv, r_sid_s) in explicit_drv_sids_in_row) or (
                is_ctrl_row and any(len(k) == 3 and k[0] == eff_res_drv and k[1] == r_sid_s for k in pending_map)
            )
            if not already_tracked_sid:
                top_cand_d: dict[str, Any] = {
                    "driver": eff_res_drv,
                    "driver_session_id": r_sid_s,
                    "worktree_path": None if row_bad_cwd else r_obj2.get("worktree_path"),
                    "branch_name": None if row_bad_cwd else r_obj2.get("branch_name"),
                    "cwd_invalid": row_bad_cwd,
                    "task_seq": eff_res_seq,
                    "provider_model": eff_res_pm,
                    "model_family": eff_res_fam,
                }
                if row_bad_cwd:
                    top_cand_d["repo_root"] = ""
                elif not is_ctrl_row:
                    # 执行任务始终优先使用该执行任务自身的 repo_root（含显式空根 "" 及紧凑入参继承的群默认仓），绝不借用另一仓记录！
                    if has_exec_param_repo or bool(top_cand_d.get("worktree_path") or top_cand_d.get("branch_name")):
                        top_cand_d["repo_root"] = exec_param_repo_val
                    elif (eff_res_drv, r_sid_s) in known_sid_repos and (eff_res_drv, r_sid_s) not in conflicted_sid_repos:
                        top_cand_d["repo_root"] = known_sid_repos[(eff_res_drv, r_sid_s)]
                else:
                    if r_act2 == "stop_worker" and "resumable_repo_root" in r_obj2 and r_obj2.get("resumable_repo_root") is not None:
                        top_cand_d["repo_root"] = str(r_obj2.get("resumable_repo_root") or "").strip()
                    elif (eff_res_drv, r_sid_s) in known_sid_repos and (eff_res_drv, r_sid_s) not in conflicted_sid_repos:
                        top_cand_d["repo_root"] = known_sid_repos[(eff_res_drv, r_sid_s)]
                    elif has_row_prim_repo:
                        top_cand_d["repo_root"] = str(r_obj2.get("primary_target_repo_root") or "").strip()
                _upsert_cand(
                    _strip_spliced_pending_fields(top_cand_d),
                    is_explicit=False,
                    source_default_repo=row_default_repo2,
                )
        if r_obj2.get("progress_driver_session_id") and not is_ctrl_row:
            prog_drv = str(r_obj2.get("progress_driver") or row_drv)
            prog_cand_d: dict[str, Any] = {
                "driver": prog_drv,
                "driver_session_id": str(r_obj2["progress_driver_session_id"]),
                "worktree_path": r_obj2.get("progress_worktree_path"),
                "branch_name": r_obj2.get("progress_branch_name"),
                "task_seq": exec_row_seq,
                "provider_model": row_pm,
                "model_family": row_fam,
            }
            if has_exec_param_repo or bool(prog_cand_d.get("worktree_path") or prog_cand_d.get("branch_name")):
                prog_cand_d["repo_root"] = exec_param_repo_val
            _upsert_cand(
                _strip_spliced_pending_fields(prog_cand_d),
                is_explicit=False,
                source_default_repo=row_default_repo2,
            )

    # 仅将已获守护进程执行证据（或无执行任务历史的手工记录）证实创建/归属的成员表路径与分支纳入待清目标，防止预填的未创建请求分支误删人工既有分支
    has_exec_history = any(
        str(hr["action"] or "") in ("spawn_worker", "wake_worker", "switch_model")
        for hr in hist_rows
    )
    has_member_exec_evidence = bool(
        mem_row["driver_session_id"] or mem_row["head_commit"] or mem_row["diff_patch"]
    )
    raw_mem_wt_row = str(mem_row["worktree_path"] or "").strip()
    raw_mem_br_row = str(mem_row["branch_name"] or "").strip()
    mem_ws_mode = str(mem_row["workspace_mode"] or "inherit").strip()
    if mem_ws_mode not in ("worktree", "branch"):
        confirmed_mem_wt = None
        confirmed_mem_br = None
    elif has_exec_history:
        confirmed_mem_wt = (
            mem_row["worktree_path"]
            if (raw_mem_wt_row and (raw_mem_wt_row in exec_repo_wts.get(default_repo_norm_k, set()) or has_member_exec_evidence))
            else None
        )
        confirmed_mem_br = (
            mem_row["branch_name"]
            if (
                raw_mem_br_row
                and (
                    raw_mem_br_row in exec_repo_brs.get(default_repo_norm_k, set())
                    or bool(confirmed_mem_wt)
                    or has_member_exec_evidence
                )
            )
            else None
        )
    else:
        confirmed_mem_wt = mem_row["worktree_path"]
        confirmed_mem_br = mem_row["branch_name"]

    if mem_row["driver_session_id"]:
        mem_sid_s = str(mem_row["driver_session_id"]).strip()
        same_drv_keys = [k for k in pending_map if len(k) == 3 and k[0] == mem_drv and k[1] == mem_sid_s]
        already_in_same_drv = bool(same_drv_keys)
        already_cleaned_same_drv = _is_sid_cleaned(mem_drv, mem_sid_s)
        if not already_in_same_drv and not already_cleaned_same_drv:
            _upsert_cand(
                {
                    "driver": mem_drv,
                    "driver_session_id": mem_sid_s,
                    "worktree_path": confirmed_mem_wt,
                    "branch_name": confirmed_mem_br,
                    "repo_root": repo_root,
                    "provider_model": str(mem_row["provider_model"] or ""),
                    "model_family": str(mem_row["model_family"] or ""),
                },
                is_explicit=False,
            )
        elif (already_cleaned_same_drv or (mem_drv, mem_sid_s, default_repo_norm_k) not in pending_map) and (
            confirmed_mem_wt or confirmed_mem_br
        ):
            # 会话已删或当前会话归属异仓，但成员表默认仓关联的工作树/分支尚未确认清理时，作为默认仓独立无 ID 工作树目标保留（绝不跨仓拼接！）
            _upsert_cand(
                {
                    "driver": "cli",
                    "driver_session_id": "",
                    "worktree_path": confirmed_mem_wt,
                    "branch_name": confirmed_mem_br,
                    "repo_root": repo_root,
                },
                is_explicit=False,
            )
    elif confirmed_mem_wt or confirmed_mem_br:
        _upsert_cand(
            {
                "driver": "cli",
                "driver_session_id": "",
                "worktree_path": confirmed_mem_wt,
                "branch_name": confirmed_mem_br,
                "repo_root": repo_root,
            },
            is_explicit=False,
        )

    pair_repo_counts: dict[tuple[str, str], set[str]] = {}
    for pk_f in pending_map:
        if len(pk_f) == 3:
            pair_repo_counts.setdefault((pk_f[0], pk_f[1]), set()).add(pk_f[2])
    for pk_f, pv_f in pending_map.items():
        if len(pk_f) == 3:
            pair_f = (pk_f[0], pk_f[1])
            if pair_f in conflicted_sid_repos or len(pair_repo_counts.get(pair_f, set())) > 1:
                pv_f["repo_conflict"] = True

    mem_wt_chk = str(mem_row["worktree_path"] or "").strip()
    mem_br_chk = str(mem_row["branch_name"] or "").strip()
    if mem_wt_chk and mem_br_chk and (mem_wt_chk, mem_br_chk) in legacy_default_repo_wt_br_pairs:
        cleaned_repo_branches.add(f"{default_repo_stripped}|{mem_br_chk}")

    return (
        list(pending_map.values()),
        deleted_paseo_sids,
        cleaned_cli_sids,
        cleaned_wt_keys,
        cleaned_repo_branches,
        invalid_paths,
        explicit_pending_keys,
    )


async def _enqueue_closeout_worker_teardowns(
    tx_db: aiosqlite.Connection,
    bus: SwarmEventBus,
    *,
    swarm_row: aiosqlite.Row,
    mem_rows: Sequence[aiosqlite.Row],
    now: int,
    nodes_to_notify: set[str],
) -> list[str]:
    """在 Swarm [done] 结项事务内自动回收所有后台托管 Worker（paseo/cli/agy_ls）会话；若作者尚有未合入改动则仅销会话保留工作树分支。"""
    swarm_id = str(swarm_row["swarm_id"])
    default_repo_str = str(swarm_row["repo_root"] or "").strip()
    queued_members: list[str] = []

    for mem_row in mem_rows:
        member_name = str(mem_row["name"] or "").strip()
        if not member_name or member_name == "coordinator":
            continue
        mem_drv = str(mem_row["driver"] or "").strip()
        if mem_drv not in ("paseo", "cli", "agy_ls"):
            continue

        mem_state = str(mem_row["state"] or "").strip()
        mem_row = await _sanitize_legacy_polluted_member_workspace(
            tx_db,
            swarm_id,
            mem_row,
            default_repo_str,
        )
        (
            pending_targets,
            deleted_paseo_sids,
            cleaned_cli_sids,
            cleaned_wt_keys,
            cleaned_repo_branches,
            invalid_paths,
            explicit_pending_keys,
        ) = await _collect_member_pending_cleanup_targets(
            tx_db,
            swarm_id,
            mem_row,
            default_repo_str,
        )

        def _is_closeout_pt_done(pt_d: dict[str, Any]) -> bool:
            p_sid_c = str(pt_d.get("driver_session_id") or "").strip()
            if not p_sid_c:
                return not bool(pt_d.get("worktree_path") or pt_d.get("branch_name"))
            p_drv_c = str(pt_d.get("driver") or mem_drv or "paseo")
            return (p_sid_c in deleted_paseo_sids) if p_drv_c == "paseo" else (p_sid_c in cleaned_cli_sids)

        if mem_state == "killed":
            async with tx_db.execute(
                """
                SELECT status, expires_at FROM swarm_tasks
                WHERE swarm_id = ? AND member_name = ? AND action = 'kill_worker'
                ORDER BY task_seq DESC, rowid DESC
                LIMIT 1
                """,
                (swarm_id, member_name),
            ) as cur_lk:
                lk_row = await cur_lk.fetchone()
            if lk_row is not None:
                lk_st = str(lk_row["status"] or "")
                lk_exp = int(lk_row["expires_at"] or 0)
                if lk_st in ("queued", "running") and lk_exp > now:
                    continue
                if lk_st == "succeeded" and not explicit_pending_keys and not any(
                    not _is_closeout_pt_done(pt)
                    for pt in pending_targets
                    if pt.get("driver_session_id")
                ):
                    continue

        has_unmerged_work = (
            str(mem_row["workspace_mode"] or "") in ("worktree", "branch")
            and bool(mem_row["diff_patch"] or mem_row["head_commit"])
            and not mem_row["merged_commit"]
        )

        if mem_state != "killed":
            await tx_db.execute(
                """
                UPDATE swarm_members
                SET state = 'killed', block_reason = NULL, lease_ids_json = '[]', updated_at = ?
                WHERE swarm_id = ? AND name = ?
                """,
                (now, swarm_id, member_name),
            )

        eff_drv = mem_drv
        eff_sid = mem_row["driver_session_id"]
        own_closeout_done = deleted_paseo_sids if eff_drv == "paseo" else cleaned_cli_sids
        if eff_sid and str(eff_sid) in own_closeout_done:
            eff_sid = None
        if not eff_sid and pending_targets:
            last_sid_pt = next(
                (pt for pt in reversed(pending_targets) if str(pt.get("driver_session_id") or "").strip()),
                None,
            )
            if last_sid_pt is not None:
                eff_sid = last_sid_pt.get("driver_session_id")
                eff_drv = str(last_sid_pt.get("driver") or eff_drv)
            else:
                eff_sid = None
                eff_drv = "cli"
        elif eff_sid:
            hit_pt = next(
                (
                    pt
                    for pt in reversed(pending_targets)
                    if str(pt.get("driver") or eff_drv) == eff_drv
                    and str(pt.get("driver_session_id") or "") == str(eff_sid)
                ),
                None,
            )
            if hit_pt and hit_pt.get("driver"):
                eff_drv = str(hit_pt["driver"])

        raw_wt = str(mem_row["worktree_path"] or "").strip()
        raw_br = str(mem_row["branch_name"] or "").strip()
        corroborated_closeout_wt = any(
            not pt.get("cwd_invalid")
            and str(pt.get("repo_root") or "").strip() == default_repo_str
            and str(pt.get("worktree_path") or "").strip() == raw_wt
            for pt in pending_targets
        ) if raw_wt else False
        corroborated_closeout_br = any(
            not pt.get("cwd_invalid")
            and str(pt.get("repo_root") or "").strip() == default_repo_str
            and str(pt.get("branch_name") or "").strip() == raw_br
            for pt in pending_targets
        ) if raw_br else False
        if not corroborated_closeout_wt:
            raw_wt = ""
        if not corroborated_closeout_br:
            raw_br = ""
        if has_unmerged_work or raw_wt in invalid_paths:
            eff_wt = None
            eff_br = None
        else:
            wt_done = (not raw_wt) or any(
                bool(k.split("|", 1)[0]) and k.split("|", 1)[0] == raw_wt
                for k in cleaned_wt_keys
            )
            br_done = (not raw_br) or (
                f"{default_repo_str}|{raw_br}" in cleaned_repo_branches
                or (not cleaned_repo_branches and raw_wt and f"{raw_wt}|{raw_br}" in cleaned_wt_keys)
            )
            eff_wt = None if wt_done else raw_wt
            eff_br = None if br_done else raw_br
            same_repo_pt = next(
                (
                    pt
                    for pt in reversed(pending_targets)
                    if not pt.get("cwd_invalid")
                    and str(pt.get("repo_root") or "").strip() == default_repo_str
                    and (pt.get("worktree_path") or pt.get("branch_name"))
                ),
                None,
            )
            if not eff_wt and same_repo_pt:
                eff_wt = same_repo_pt.get("worktree_path")
            if not eff_br and same_repo_pt:
                eff_br = same_repo_pt.get("branch_name")

        has_inflight_or_handle = bool(
            mem_state in ("spawning", "working")
            or mem_row["active_task_id"]
            or eff_sid
            or eff_wt
            or eff_br
            or (pending_targets and (not has_unmerged_work or any(pt.get("driver_session_id") for pt in pending_targets)))
        )
        if not has_inflight_or_handle:
            continue

        target_node = str(mem_row["node_id"])
        await _enqueue_swarm_task(
            tx_db,
            bus,
            swarm_id=swarm_id,
            target_node=target_node,
            member_name=member_name,
            action="kill_worker",
            params={
                "driver": eff_drv,
                "driver_session_id": eff_sid,
                "worktree_path": eff_wt,
                "branch_name": eff_br,
                "repo_root": default_repo_str,
                "workspace_mode": str(mem_row["workspace_mode"] or "inherit"),
                "pending_cleanup_targets": pending_targets,
                "cleaned_worktree_keys": sorted(cleaned_wt_keys),
                "cleaned_repo_branches": sorted(cleaned_repo_branches),
                "preserve_worktree": has_unmerged_work,
                "reason": "swarm_completed",
            },
            now=now,
            notify_immediately=False,
        )
        nodes_to_notify.add(target_node)
        queued_members.append(member_name)

    return queued_members


async def update_or_control_member_impl(
    request: Request,
    swarm_id: str,
    member_name: str,
    payload: SwarmMemberUpdateRequest,
    *,
    actor: str,
    require_epoch_when_taken_over: bool = False,
) -> dict[str, Any]:
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    ws_manager: ConnectionManager | None = getattr(request.app.state, "ws_manager", None)
    now = int(time.time())

    def _check_epoch_in_lock(srow: aiosqlite.Row) -> None:
        if actor == "coordinator" or require_epoch_when_taken_over or payload.coordinator_epoch is not None:
            _verify_coordinator_epoch(
                srow,
                "coordinator",
                payload.coordinator_epoch,
                require_when_taken_over=require_epoch_when_taken_over,
            )

    if payload.action == "kill":
        if member_name == "coordinator":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="不能 kill coordinator")
        notify_kill_node: str | None = None
        already_killed_serialized: dict[str, Any] | None = None
        async with get_lease_lock(request):
            async with bus.write_lock:
                async with _savepoint_tx(db) as tx_db:
                    fresh_swarm = await _require_swarm_row(tx_db, swarm_id)
                    _check_epoch_in_lock(fresh_swarm)
                    async with tx_db.execute(
                        "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                        (swarm_id, member_name),
                    ) as cur:
                        mem_row = await cur.fetchone()
                    if mem_row is None:
                        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Member {member_name} not found")
                    if str(mem_row["state"]) == "killed":
                        # 若结项曾以 preserve_worktree=True 仅销毁会话而保留了未合入工作树，后续显式 kill 仍须传 force=true 才允许删工作树
                        killed_has_unmerged_work = (
                            str(mem_row["workspace_mode"]) in ("worktree", "branch")
                            and bool(mem_row["diff_patch"] or mem_row["head_commit"])
                            and not mem_row["merged_commit"]
                        )
                        # 已处于 killed 态时区分实际清理结果：
                        # - 若已有未过期的 queued/running，或已 succeeded 且无任何晚于该成功回执的未删除目标，则保持幂等不重复入队；
                        # - 若上次 kill_worker 为 failed / expired，或存在尚未 deleted 的迟到/待清理句柄，则显式重新入队 kill_worker 重试清理！
                        should_retry_kill = False
                        pending_targets: list[dict[str, Any]] = []
                        deleted_paseo_sids: set[str] = set()
                        cleaned_cli_sids: set[str] = set()
                        cleaned_wt_keys: set[str] = set()
                        cleaned_repo_branches: set[str] = set()
                        invalid_paths: set[str] = set()
                        default_repo_str = str(fresh_swarm["repo_root"] or "").strip()
                        if str(mem_row["driver"]) in ("paseo", "cli", "agy_ls"):
                            mem_row = await _sanitize_legacy_polluted_member_workspace(
                                tx_db,
                                swarm_id,
                                mem_row,
                                default_repo_str,
                            )
                            (
                                pending_targets,
                                deleted_paseo_sids,
                                cleaned_cli_sids,
                                cleaned_wt_keys,
                                cleaned_repo_branches,
                                invalid_paths,
                                explicit_pending_keys,
                            ) = await _collect_member_pending_cleanup_targets(
                                tx_db,
                                swarm_id,
                                mem_row,
                                default_repo_str,
                            )
                            async with tx_db.execute(
                                """
                                SELECT task_id, status, expires_at, params_json, result_json
                                FROM swarm_tasks
                                WHERE swarm_id = ? AND member_name = ? AND action = 'kill_worker'
                                ORDER BY task_seq DESC, rowid DESC
                                LIMIT 1
                                """,
                                (swarm_id, member_name),
                            ) as cur_lk:
                                lk_row = await cur_lk.fetchone()
                            if lk_row is None:
                                should_retry_kill = True
                            else:
                                lk_st = str(lk_row["status"] or "")
                                lk_exp = int(lk_row["expires_at"] or 0)
                                if lk_st in ("queued", "running") and lk_exp <= now:
                                    await tx_db.execute(
                                        "UPDATE swarm_tasks SET status = 'expired', finished_at = COALESCE(finished_at, ?) WHERE task_id = ?",
                                        (now, str(lk_row["task_id"])),
                                    )
                                    lk_st = "expired"
                                if lk_st in ("failed", "expired"):
                                    should_retry_kill = True
                                elif lk_st == "succeeded":
                                    lk_params = _safe_json_loads(lk_row["params_json"], {})
                                    lk_res = _safe_json_loads(lk_row["result_json"], {})
                                    lk_mock_covered: set[tuple[str, str]] = set()
                                    if isinstance(lk_res, dict) and (
                                        "deleted_session_ids" not in lk_res
                                        and "cleaned_cli_session_ids" not in lk_res
                                        and "cleaned_session_ids" not in lk_res
                                    ):
                                        if isinstance(lk_params, dict) and lk_params.get("driver_session_id"):
                                            lk_mock_covered.add(
                                                (str(lk_params.get("driver") or mem_row["driver"] or "paseo"), str(lk_params["driver_session_id"]))
                                            )

                                    def _is_pt_done_for_drv(pt_d: dict[str, Any]) -> bool:
                                        p_sid_u = str(pt_d.get("driver_session_id") or "").strip()
                                        if not p_sid_u:
                                            return not bool(pt_d.get("worktree_path") or pt_d.get("branch_name"))
                                        p_drv_u = str(pt_d.get("driver") or mem_row["driver"] or "paseo")
                                        if (p_drv_u, p_sid_u) in lk_mock_covered:
                                            return True
                                        return (p_sid_u in deleted_paseo_sids) if p_drv_u == "paseo" else (p_sid_u in cleaned_cli_sids)

                                    uncleaned_after_ok = bool(explicit_pending_keys) or any(
                                        not _is_pt_done_for_drv(pt)
                                        for pt in pending_targets
                                    )
                                    if uncleaned_after_ok:
                                        should_retry_kill = True
                        if should_retry_kill:
                            if killed_has_unmerged_work and not payload.force:
                                raise HTTPException(
                                    status_code=status.HTTP_409_CONFLICT,
                                    detail={
                                        "code": "UNMERGED_WORKTREE",
                                        "message": f"成员 @{member_name} 的隔离分支尚有未合入改动，请先合入或显式传 force=true 强制销毁",
                                    },
                                )
                            eff_retry_drv = str(mem_row["driver"])
                            eff_retry_sid = mem_row["driver_session_id"]
                            own_drv_done_sids = deleted_paseo_sids if eff_retry_drv == "paseo" else cleaned_cli_sids
                            if eff_retry_sid and str(eff_retry_sid) in own_drv_done_sids:
                                eff_retry_sid = None
                            if not eff_retry_sid and pending_targets:
                                last_sid_pt = next(
                                    (pt for pt in reversed(pending_targets) if str(pt.get("driver_session_id") or "").strip()),
                                    None,
                                )
                                if last_sid_pt is not None:
                                    eff_retry_sid = last_sid_pt.get("driver_session_id")
                                    eff_retry_drv = str(last_sid_pt.get("driver") or eff_retry_drv)
                                else:
                                    eff_retry_sid = None
                                    eff_retry_drv = "cli"
                            elif eff_retry_sid:
                                hit_pt = next(
                                    (
                                        pt
                                        for pt in reversed(pending_targets)
                                        if str(pt.get("driver") or eff_retry_drv) == eff_retry_drv
                                        and str(pt.get("driver_session_id") or "") == str(eff_retry_sid)
                                    ),
                                    None,
                                )
                                if hit_pt and hit_pt.get("driver"):
                                    eff_retry_drv = str(hit_pt["driver"])
                            # 顶层 worktree_path / branch_name 严格仅携带归属群默认仓且已核实创建/归属的成员自身路径/分支，绝不把未创建预填分支或异仓候选拼到群默认仓！
                            raw_mem_wt = str(mem_row["worktree_path"] or "").strip()
                            raw_mem_br = str(mem_row["branch_name"] or "").strip()
                            if raw_mem_wt and not any(
                                not pt.get("cwd_invalid")
                                and str(pt.get("repo_root") or "").strip() == default_repo_str
                                and str(pt.get("worktree_path") or "").strip() == raw_mem_wt
                                for pt in pending_targets
                            ):
                                raw_mem_wt = ""
                            if raw_mem_br and not any(
                                not pt.get("cwd_invalid")
                                and str(pt.get("repo_root") or "").strip() == default_repo_str
                                and str(pt.get("branch_name") or "").strip() == raw_mem_br
                                for pt in pending_targets
                            ):
                                raw_mem_br = ""
                            if raw_mem_wt in invalid_paths:
                                eff_retry_wt = None
                                eff_retry_br = None
                            else:
                                m_wt_done = (not raw_mem_wt) or any(
                                    bool(k.split("|", 1)[0]) and k.split("|", 1)[0] == raw_mem_wt
                                    for k in cleaned_wt_keys
                                )
                                m_br_done = (not raw_mem_br) or (
                                    f"{default_repo_str}|{raw_mem_br}" in cleaned_repo_branches
                                    or (not cleaned_repo_branches and raw_mem_wt and f"{raw_mem_wt}|{raw_mem_br}" in cleaned_wt_keys)
                                )
                                eff_retry_wt = None if m_wt_done else raw_mem_wt
                                eff_retry_br = None if m_br_done else raw_mem_br
                            same_repo_valid_pt = next(
                                (
                                    pt
                                    for pt in reversed(pending_targets)
                                    if not pt.get("cwd_invalid")
                                    and str(pt.get("repo_root") or "").strip() == default_repo_str
                                    and (pt.get("worktree_path") or pt.get("branch_name"))
                                ),
                                None,
                            )
                            if not eff_retry_wt and same_repo_valid_pt:
                                eff_retry_wt = same_repo_valid_pt.get("worktree_path")
                            if not eff_retry_br and same_repo_valid_pt:
                                eff_retry_br = same_repo_valid_pt.get("branch_name")
                            notify_kill_node = str(mem_row["node_id"])
                            await _enqueue_swarm_task(
                                tx_db,
                                bus,
                                swarm_id=swarm_id,
                                target_node=notify_kill_node,
                                member_name=member_name,
                                action="kill_worker",
                                params={
                                    "driver": eff_retry_drv,
                                    "driver_session_id": eff_retry_sid,
                                    "worktree_path": eff_retry_wt,
                                    "branch_name": eff_retry_br,
                                    "repo_root": default_repo_str,
                                    "workspace_mode": str(mem_row["workspace_mode"] or "inherit"),
                                    "pending_cleanup_targets": pending_targets,
                                    "cleaned_worktree_keys": sorted(cleaned_wt_keys),
                                    "cleaned_repo_branches": sorted(cleaned_repo_branches),
                                    "force": True,
                                },
                                now=now,
                                notify_immediately=False,
                            )
                            async with tx_db.execute(
                                "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                                (swarm_id, member_name),
                            ) as cur_uk:
                                updated_k = await cur_uk.fetchone()
                            assert updated_k is not None
                            serialized = _serialize_member_row(updated_k)
                            released_leases = []
                        else:
                            already_killed_serialized = _serialize_member_row(mem_row)
                    else:
                        # 保护未合入的独立 Worktree 变更，除非显式传 force=True
                        has_unmerged_work = (
                            str(mem_row["workspace_mode"]) in ("worktree", "branch")
                            and bool(mem_row["diff_patch"] or mem_row["head_commit"])
                            and not mem_row["merged_commit"]
                        )
                        if has_unmerged_work and not payload.force:
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail={
                                    "code": "UNMERGED_WORKTREE",
                                    "message": f"成员 @{member_name} 的隔离分支尚有未合入改动，请先合入或显式传 force=true 强制销毁",
                                },
                            )

                        released_leases = await release_leases_on_conn(
                            tx_db,
                            holder_exact=f"swarm:{swarm_id}:{member_name}",
                            actor=actor,
                            reason=payload.reason or "member_killed",
                            now=now,
                            commit=False,
                        )
                        await tx_db.execute(
                            """
                            UPDATE swarm_members
                            SET state = 'killed', block_reason = NULL, lease_ids_json = '[]', updated_at = ?
                            WHERE swarm_id = ? AND name = ?
                            """,
                            (now, swarm_id, member_name),
                        )
                        if str(mem_row["driver"]) in ("paseo", "cli", "agy_ls"):
                            first_default_repo = str(fresh_swarm["repo_root"] or "").strip()
                            mem_row = await _sanitize_legacy_polluted_member_workspace(
                                tx_db,
                                swarm_id,
                                mem_row,
                                first_default_repo,
                            )
                            (
                                first_pending_targets,
                                first_del_sids,
                                first_cli_sids,
                                first_wt_keys,
                                first_repo_branches,
                                first_inv_paths,
                                _first_exp,
                            ) = await _collect_member_pending_cleanup_targets(
                                tx_db,
                                swarm_id,
                                mem_row,
                                first_default_repo,
                            )
                            eff_first_drv = str(mem_row["driver"])
                            eff_first_sid = mem_row["driver_session_id"]
                            own_first_done_sids = first_del_sids if eff_first_drv == "paseo" else first_cli_sids
                            if eff_first_sid and str(eff_first_sid) in own_first_done_sids:
                                eff_first_sid = None
                            if not eff_first_sid and first_pending_targets:
                                first_sid_pt = next(
                                    (pt for pt in reversed(first_pending_targets) if str(pt.get("driver_session_id") or "").strip()),
                                    None,
                                )
                                if first_sid_pt is not None:
                                    eff_first_sid = first_sid_pt.get("driver_session_id")
                                    eff_first_drv = str(first_sid_pt.get("driver") or eff_first_drv)
                                else:
                                    eff_first_sid = None
                                    eff_first_drv = "cli"
                            elif eff_first_sid:
                                hit_fpt = next(
                                    (
                                        pt
                                        for pt in reversed(first_pending_targets)
                                        if str(pt.get("driver") or eff_first_drv) == eff_first_drv
                                        and str(pt.get("driver_session_id") or "") == str(eff_first_sid)
                                    ),
                                    None,
                                )
                                if hit_fpt and hit_fpt.get("driver"):
                                    eff_first_drv = str(hit_fpt["driver"])
                            raw_f_wt = str(mem_row["worktree_path"] or "").strip()
                            raw_f_br = str(mem_row["branch_name"] or "").strip()
                            if raw_f_wt and not any(
                                not pt.get("cwd_invalid")
                                and str(pt.get("repo_root") or "").strip() == first_default_repo
                                and str(pt.get("worktree_path") or "").strip() == raw_f_wt
                                for pt in first_pending_targets
                            ):
                                raw_f_wt = ""
                            if raw_f_br and not any(
                                not pt.get("cwd_invalid")
                                and str(pt.get("repo_root") or "").strip() == first_default_repo
                                and str(pt.get("branch_name") or "").strip() == raw_f_br
                                for pt in first_pending_targets
                            ):
                                raw_f_br = ""
                            if raw_f_wt in first_inv_paths:
                                eff_first_wt = None
                                eff_first_br = None
                            else:
                                f_wt_done = (not raw_f_wt) or any(
                                    bool(k.split("|", 1)[0]) and k.split("|", 1)[0] == raw_f_wt
                                    for k in first_wt_keys
                                )
                                f_br_done = (not raw_f_br) or (
                                    f"{first_default_repo}|{raw_f_br}" in first_repo_branches
                                    or (not first_repo_branches and raw_f_wt and f"{raw_f_wt}|{raw_f_br}" in first_wt_keys)
                                )
                                eff_first_wt = None if f_wt_done else raw_f_wt
                                eff_first_br = None if f_br_done else raw_f_br
                            first_same_repo_pt = next(
                                (
                                    pt
                                    for pt in reversed(first_pending_targets)
                                    if not pt.get("cwd_invalid")
                                    and str(pt.get("repo_root") or "").strip() == first_default_repo
                                    and (pt.get("worktree_path") or pt.get("branch_name"))
                                ),
                                None,
                            )
                            if not eff_first_wt and first_same_repo_pt:
                                eff_first_wt = first_same_repo_pt.get("worktree_path")
                            if not eff_first_br and first_same_repo_pt:
                                eff_first_br = first_same_repo_pt.get("branch_name")
                            notify_kill_node = str(mem_row["node_id"])
                            await _enqueue_swarm_task(
                                tx_db,
                                bus,
                                swarm_id=swarm_id,
                                target_node=notify_kill_node,
                                member_name=member_name,
                                action="kill_worker",
                                params={
                                    "driver": eff_first_drv,
                                    "driver_session_id": eff_first_sid,
                                    "worktree_path": eff_first_wt,
                                    "branch_name": eff_first_br,
                                    "repo_root": first_default_repo,
                                    "workspace_mode": str(mem_row["workspace_mode"] or "inherit"),
                                    "pending_cleanup_targets": first_pending_targets,
                                    "cleaned_worktree_keys": sorted(first_wt_keys),
                                    "cleaned_repo_branches": sorted(first_repo_branches),
                                    "force": payload.force,
                                },
                                now=now,
                                notify_immediately=False,
                            )
                        async with tx_db.execute(
                            "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                            (swarm_id, member_name),
                        ) as cur_u:
                            updated = await cur_u.fetchone()
                        assert updated is not None
                        serialized = _serialize_member_row(updated)

        if already_killed_serialized is not None:
            return {"ok": True, "member": already_killed_serialized, "released_leases": []}

        if notify_kill_node:
            bus.notify_node(notify_kill_node)
        bus.notify_swarm(swarm_id)
        await _broadcast_swarm_event(
            ws_manager,
            event="member_state",
            swarm_id=swarm_id,
            data={"member": serialized, "released_leases": released_leases},
            now=now,
        )
        return {"ok": True, "member": serialized, "released_leases": released_leases}

    if payload.action == "model":
        notify_model_node: str | None = None
        async with bus.write_lock:
            async with _savepoint_tx(db) as tx_db:
                fresh_swarm = await _require_swarm_row(tx_db, swarm_id)
                _check_epoch_in_lock(fresh_swarm)
                if str(fresh_swarm["status"]) in ("completed", "archived"):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Swarm 已处于 {fresh_swarm['status']} 状态，无法切换成员模型",
                    )
                async with tx_db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (swarm_id, member_name),
                ) as cur:
                    mem_row = await cur.fetchone()
                if mem_row is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Member {member_name} not found")
                if str(mem_row["state"]) == "killed":
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"成员 @{member_name} 已退役 (killed)，不可切换模型",
                    )
                if str(mem_row["state"]) == "working" and not payload.force:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"成员 @{member_name} 当前正在执行回合 (working)，请等待其进入 waiting/blocked 或先 stop 后再切换模型",
                    )
                mem_row = await _sanitize_legacy_polluted_member_workspace(
                    tx_db,
                    swarm_id,
                    mem_row,
                    str(fresh_swarm["repo_root"] or ""),
                )
                old_model = str(mem_row["provider_model"] or "")
                old_fam = str(mem_row["model_family"] or "")
                old_drv = str(mem_row["driver"] or "")
                prev_req_drv = await _resolve_member_requested_driver(tx_db, swarm_id, member_name, old_drv)
                req_drv_for_switch = (
                    "auto"
                    if prev_req_drv == "auto"
                    else ("paseo" if old_drv in ("paseo", "cli", "agy_ls") else old_drv)
                )
                new_pm, new_fam, new_ak, new_drv, _ = await resolve_member_model(
                    tx_db,
                    swarm_row=fresh_swarm,
                    target_node=str(mem_row["node_id"]),
                    role=str(mem_row["role"]),
                    driver=req_drv_for_switch,
                    requested_provider_model=payload.provider_model or "",
                    requested_agent_kind=payload.agent_kind,
                    reasoning_effort=payload.reasoning_effort,
                    force=payload.force,
                )
                keep_session = (
                    (new_drv == old_drv)
                    and (new_fam == old_fam)
                    and (new_drv != "paseo" or new_pm == old_model)
                )
                eff_session_id = mem_row["driver_session_id"] if keep_session else None
                next_state = (
                    "waiting"
                    if str(mem_row["state"]) in ("blocked", "stopped")
                    else str(mem_row["state"])
                )
                await tx_db.execute(
                    """
                    UPDATE swarm_members
                    SET provider_model = ?, model_family = ?, agent_kind = ?, driver = ?,
                        driver_session_id = ?,
                        state = ?, block_reason = CASE WHEN block_reason IN ('quota', 'error') THEN NULL ELSE block_reason END,
                        updated_at = ?
                    WHERE swarm_id = ? AND name = ?
                    """,
                    (new_pm, new_fam, new_ak, new_drv, eff_session_id, next_state, now, swarm_id, member_name),
                )
                if new_drv in ("paseo", "cli", "agy_ls"):
                    notify_model_node = str(mem_row["node_id"])
                    await _enqueue_swarm_task(
                        tx_db,
                        bus,
                        swarm_id=swarm_id,
                        target_node=notify_model_node,
                        member_name=member_name,
                        action="switch_model",
                        params={
                            "member_name": member_name,
                            "role": str(mem_row["role"]),
                            "old_model": old_model,
                            "provider_model": new_pm,
                            "model_family": new_fam,
                            "reasoning_effort": payload.reasoning_effort,
                            "agent_kind": new_ak,
                            "driver": new_drv,
                            "requested_driver": "auto" if prev_req_drv == "auto" else new_drv,
                            "driver_session_id": eff_session_id,
                            "workspace_mode": str(mem_row["workspace_mode"]),
                            "owned_paths": _safe_json_loads(mem_row["owned_paths_json"], []),
                            "worktree_path": mem_row["worktree_path"],
                            "branch_name": mem_row["branch_name"],
                            "base_commit": mem_row["base_commit"] or str(fresh_swarm["base_commit"] or ""),
                            "base_branch": str(fresh_swarm["base_branch"] or ""),
                            "repo_root": str(fresh_swarm["repo_root"] or ""),
                            "home_node": str(fresh_swarm["home_node"] or ""),
                            "since_seq": max(0, int(mem_row["last_seen_seq"] or 0) - 1),
                            "reason": payload.reason or "model_switch",
                        },
                        now=now,
                        notify_immediately=False,
                    )

        if notify_model_node:
            bus.notify_node(notify_model_node)
        await append_board_message(
            db,
            bus,
            ws_manager,
            swarm_id=swarm_id,
            channel="main",
            author="system",
            text=f"@{member_name} 模型已由 {old_model or 'default'} 切换为 {new_pm}（操作人: {actor}，原因: {payload.reason or 'quota/manual switch'}）。请继续未完成切片。",
            kind="system",
            meta={"old_model": old_model, "new_model": new_pm, "actor": actor},
            now=now,
        )
        async with db.execute(
            "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
            (swarm_id, member_name),
        ) as cur:
            updated = await cur.fetchone()
        assert updated is not None
        serialized = _serialize_member_row(updated)
        await _broadcast_swarm_event(
            ws_manager,
            event="member_state",
            swarm_id=swarm_id,
            data={"member": serialized},
            now=now,
        )
        return {"ok": True, "member": serialized}

    # 常规总控元数据/状态更新（锁内复核总控代际）
    prev_block_val = None
    prev_pm_val = ""
    async with bus.write_lock:
        async with _savepoint_tx(db) as tx_db:
            fresh_swarm = await _require_swarm_row(tx_db, swarm_id)
            _check_epoch_in_lock(fresh_swarm)
            async with tx_db.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                (swarm_id, member_name),
            ) as cur:
                mem_row = await cur.fetchone()
            if mem_row is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Member {member_name} not found")
            if str(mem_row["state"]) == "killed":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"成员 @{member_name} 已退役 (killed)，不可更新状态",
                )
            prev_block_val = mem_row["block_reason"]
            prev_pm_val = str(mem_row["provider_model"] or "")
            next_state = payload.state or str(mem_row["state"])
            next_block = (
                None
                if payload.clear_block
                else (payload.block_reason if payload.block_reason is not None else mem_row["block_reason"])
            )
            if next_block == "quota":
                next_state = "blocked"

            await tx_db.execute(
                """
                UPDATE swarm_members
                SET state = ?,
                    block_reason = ?,
                    driver = COALESCE(?, driver),
                    driver_session_id = COALESCE(?, driver_session_id),
                    worktree_path = COALESCE(?, worktree_path),
                    branch_name = COALESCE(?, branch_name),
                    head_commit = COALESCE(?, head_commit),
                    merged_commit = COALESCE(?, merged_commit),
                    last_seen_seq = CASE WHEN ? IS NOT NULL THEN MAX(last_seen_seq, ?) ELSE last_seen_seq END,
                    heartbeat_at = ?,
                    updated_at = ?
                WHERE swarm_id = ? AND name = ?
                """,
                (
                    next_state,
                    next_block,
                    payload.driver,
                    payload.driver_session_id,
                    payload.worktree_path,
                    payload.branch_name,
                    payload.head_commit,
                    payload.merged_commit,
                    payload.last_seen_seq,
                    payload.last_seen_seq or 0,
                    now,
                    now,
                    swarm_id,
                    member_name,
                ),
            )
            async with tx_db.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                (swarm_id, member_name),
            ) as cur_u:
                updated = await cur_u.fetchone()
            assert updated is not None
            serialized = _serialize_member_row(updated)

    if next_block == "quota" and prev_block_val != "quota":
        await append_board_message(
            db,
            bus,
            ws_manager,
            swarm_id=swarm_id,
            channel="main",
            author="system",
            text=f"@coordinator [quota] 成员 @{member_name} ({prev_pm_val}) 触发配额或速率限制已暂停，可在看板或通过 swarm(action='model') 一键热切备用模型。",
            kind="alert",
            meta={"member": member_name, "provider_model": prev_pm_val},
            now=now,
        )

    bus.notify_swarm(swarm_id)
    await _broadcast_swarm_event(
        ws_manager,
        event="member_state",
        swarm_id=swarm_id,
        data={"member": serialized},
        now=now,
    )
    return {"ok": True, "member": serialized}


async def push_member_artifact_impl(
    request: Request,
    swarm_id: str,
    member_name: str,
    payload: SwarmArtifactPushRequest,
    *,
    caller_node: str | None = None,
) -> dict[str, Any]:
    """接收节点上报的 <=64KB Diff、变更文件统计与日志尾，严格校验有效执行任务归属并自动审计 owned_paths 越界修改。"""
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    ws_manager: ConnectionManager | None = getattr(request.app.state, "ws_manager", None)

    clean_changed = [f.strip().replace("\\", "/") for f in payload.changed_files if f.strip()]
    sensitive_hits = [f for f in clean_changed if is_sensitive_path(f)]
    sanitized_patch = redact_sensitive_diff(payload.diff_patch)

    trimmed_logs: list[str] = []
    log_bytes = 0
    for line in payload.log_tail[-MAX_LOG_TAIL_LINES:]:
        s = str(line)
        b = len(s.encode("utf-8", errors="replace"))
        if log_bytes + b > MAX_LOG_TAIL_BYTES:
            break
        trimmed_logs.append(s)
        log_bytes += b

    expired_task_id: str | None = None
    out_of_scope: list[str] = []
    prev_out_of_scope: list[str] = []
    owned_paths: list[str] = []
    now = int(time.time())

    async with bus.write_lock:
        async with _isolated_tx_conn(db) as tx_db:
            now = int(time.time())
            await _require_swarm_row(tx_db, swarm_id)
            async with tx_db.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                (swarm_id, member_name),
            ) as cur:
                mem_row = await cur.fetchone()
            if mem_row is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Member {member_name} not found")
            if caller_node and str(mem_row["node_id"]) != caller_node:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Node mismatch for member artifact")
            if str(mem_row["state"]) == "killed":
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Member @{member_name} is already killed")

            cur_active_tid = dict(mem_row).get("active_task_id")
            cur_task_ep = int(dict(mem_row).get("task_epoch") or 0)
            bound_exec_running = False

            if payload.task_id:
                async with tx_db.execute("SELECT * FROM swarm_tasks WHERE task_id = ?", (payload.task_id,)) as cur_t:
                    trow = await cur_t.fetchone()
                if trow is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Swarm task not found for artifact")
                if caller_node and str(trow["target_node"]) != caller_node:
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Node mismatch for artifact task")
                if str(trow["swarm_id"]) != swarm_id or str(trow["member_name"]) != member_name:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Task member mismatch for artifact")
                t_status = str(trow["status"] or "")
                t_action = str(trow["action"] or "")
                t_seq = int(dict(trow).get("task_seq") or 0)
                if t_status == "expired" or int(trow["expires_at"]) <= now:
                    if t_status in ("queued", "running"):
                        await tx_db.execute(
                            "UPDATE swarm_tasks SET status = 'expired', finished_at = COALESCE(finished_at, ?) WHERE task_id = ?",
                            (now, payload.task_id),
                        )
                    expired_task_id = payload.task_id
                elif t_status != "running":
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={"code": "TASK_NOT_RUNNING", "message": f"Task {payload.task_id} is {t_status}, cannot push artifact"},
                    )
                elif t_action in ("spawn_worker", "wake_worker", "switch_model"):
                    if (cur_active_tid != payload.task_id) or (
                        t_seq > 0 and t_seq < cur_task_ep
                    ):
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail={"code": "TASK_SUPERSEDED", "message": f"Task {payload.task_id} has been superseded"},
                        )
                    bound_exec_running = True
                elif t_action == "refresh_diff":
                    if t_seq < cur_task_ep:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail={"code": "TASK_SUPERSEDED", "message": f"Refresh task {payload.task_id} has been superseded"},
                        )
                else:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={"code": "TASK_SUPERSEDED", "message": f"Task action {t_action} cannot push member artifact"},
                    )
            elif caller_node and str(mem_row["driver"] or "") in ("paseo", "cli", "agy_ls"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "ARTIFACT_TASK_ID_REQUIRED",
                        "message": f"Managed worker @{member_name} artifact push requires an active task_id",
                    },
                )

            if not expired_task_id:
                owned_paths = _safe_json_loads(mem_row["owned_paths_json"], [])
                prev_out_of_scope = _safe_json_loads(mem_row["diff_out_of_scope_json"], [])
                role = str(mem_row["role"])
                ws_mode = str(mem_row["workspace_mode"] or "inherit")
                if owned_paths:
                    out_of_scope = [f for f in clean_changed if not path_within_owned(owned_paths, f)]
                elif role in ("verifier", "visual-verifier") and ws_mode in ("worktree", "branch") and clean_changed:
                    out_of_scope = list(clean_changed)

                diff_stat = dict(payload.diff_stat or {})
                diff_stat["changed_files"] = clean_changed
                if "files_count" not in diff_stat or diff_stat.get("files_count") is None:
                    diff_stat["files_count"] = _safe_int(
                        diff_stat.get("files_changed"),
                        len(clean_changed),
                    ) or len(clean_changed)
                if "files_changed" not in diff_stat or diff_stat.get("files_changed") is None:
                    diff_stat["files_changed"] = diff_stat["files_count"]
                if sensitive_hits:
                    diff_stat["sensitive_redacted"] = sensitive_hits

                # 终态 waiting 严格仅由任务完成回执 (/result) 提交，防止产物推送在 result 校验前提前把 working 改为 waiting
                req_state = payload.state
                if bound_exec_running and req_state == "waiting":
                    req_state = None
                next_state = req_state or str(mem_row["state"])
                next_block = payload.block_reason if payload.block_reason is not None else mem_row["block_reason"]
                if out_of_scope and next_block is None:
                    next_block = "out_of_scope"

                await tx_db.execute(
                    """
                    UPDATE swarm_members
                    SET head_commit = COALESCE(?, head_commit),
                        branch_name = COALESCE(?, branch_name),
                        worktree_path = COALESCE(?, worktree_path),
                        diff_stat_json = ?,
                        diff_patch = ?,
                        diff_out_of_scope_json = ?,
                        log_tail_json = ?,
                        state = ?,
                        block_reason = ?,
                        heartbeat_at = ?,
                        updated_at = ?
                    WHERE swarm_id = ? AND name = ?
                    """,
                    (
                        payload.head_commit,
                        payload.branch_name,
                        payload.worktree_path,
                        json.dumps(diff_stat, ensure_ascii=False),
                        sanitized_patch,
                        json.dumps(out_of_scope, ensure_ascii=False),
                        json.dumps(trimmed_logs, ensure_ascii=False),
                        next_state,
                        next_block,
                        now,
                        now,
                        swarm_id,
                        member_name,
                    ),
                )

    if expired_task_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "TASK_EXPIRED", "message": f"Swarm task {expired_task_id} has expired"},
        )

    if out_of_scope and set(out_of_scope) != set(prev_out_of_scope):
        preview = ", ".join(out_of_scope[:5])
        await append_board_message(
            db,
            bus,
            ws_manager,
            swarm_id=swarm_id,
            channel="main",
            author="system",
            text=f"@coordinator [out-of-scope] 成员 @{member_name} 修改了声明范围 ({owned_paths or ['read-only']}) 之外的文件: {preview}，合入前请重点核验。",
            kind="alert",
            meta={"member": member_name, "out_of_scope_files": out_of_scope},
            now=now,
        )

    async with db.execute(
        "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
        (swarm_id, member_name),
    ) as cur:
        updated = await cur.fetchone()
    assert updated is not None
    serialized = _serialize_member_row(updated)
    await _broadcast_swarm_event(
        ws_manager,
        event="artifact",
        swarm_id=swarm_id,
        data={"member": serialized},
        now=now,
    )
    return {
        "ok": True,
        "out_of_scope_files": out_of_scope,
        "sensitive_redacted": sensitive_hits,
        "member": serialized,
    }


async def trigger_member_control_action_impl(
    request: Request,
    swarm_id: str,
    member_name: str,
    payload: SwarmMemberActionRequest,
    *,
    actor: str,
    require_epoch_when_taken_over: bool = False,
) -> dict[str, Any]:
    """统一处理 Web 驾驶舱与 MCP 发起的成员动作（wake / stop / kill / switch_model / refresh_diff / approve_merge / clear_block）。"""
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    ws_manager: ConnectionManager | None = getattr(request.app.state, "ws_manager", None)
    now = int(time.time())

    swarm_row = await _require_swarm_row(db, swarm_id)
    if actor == "coordinator" or require_epoch_when_taken_over:
        _verify_coordinator_epoch(
            swarm_row,
            "coordinator" if actor == "coordinator" else actor,
            payload.coordinator_epoch,
            require_when_taken_over=require_epoch_when_taken_over,
        )

    if payload.action == "kill":
        return await update_or_control_member_impl(
            request,
            swarm_id,
            member_name,
            SwarmMemberUpdateRequest(
                action="kill",
                force=payload.force,
                reason=payload.reason,
                actor=actor,
                coordinator_epoch=payload.coordinator_epoch,
            ),
            actor=actor,
            require_epoch_when_taken_over=require_epoch_when_taken_over,
        )

    if payload.action == "switch_model":
        return await update_or_control_member_impl(
            request,
            swarm_id,
            member_name,
            SwarmMemberUpdateRequest(
                action="model",
                provider_model=payload.provider_model,
                reasoning_effort=payload.reasoning_effort,
                force=payload.force,
                reason=payload.reason or "web_model_switch",
                actor=actor,
                coordinator_epoch=payload.coordinator_epoch,
            ),
            actor=actor,
            require_epoch_when_taken_over=require_epoch_when_taken_over,
        )

    if payload.action == "clear_block":
        return await update_or_control_member_impl(
            request,
            swarm_id,
            member_name,
            SwarmMemberUpdateRequest(
                action="update",
                state="waiting",
                clear_block=True,
                actor=actor,
                coordinator_epoch=payload.coordinator_epoch,
            ),
            actor=actor,
            require_epoch_when_taken_over=require_epoch_when_taken_over,
        )

    def _verify_ctrl_epoch_in_lock(srow: aiosqlite.Row) -> None:
        if actor == "coordinator" or require_epoch_when_taken_over or payload.coordinator_epoch is not None:
            _verify_coordinator_epoch(
                srow,
                "coordinator",
                payload.coordinator_epoch,
                require_when_taken_over=require_epoch_when_taken_over,
            )

    if payload.action == "wake":
        wake_text = payload.prompt.strip() or "请检查黑板最新进展并继续推进当前负责的切片。"
        wake_rep: dict[str, Any] = {}
        wake_fx: dict[str, Any] = {"nodes_to_notify": set(), "ws_posts": []}
        blocked_reply: dict[str, Any] | None = None
        msg: dict[str, Any] | None = None
        async with bus.write_lock:
            async with _savepoint_tx(db) as tx_db:
                fresh_swarm = await _require_swarm_row(tx_db, swarm_id)
                _verify_ctrl_epoch_in_lock(fresh_swarm)
                if str(fresh_swarm["status"]) in ("completed", "archived"):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Swarm 已处于 {fresh_swarm['status']} 状态，无法唤醒成员",
                    )
                async with tx_db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (swarm_id, member_name),
                ) as cur_m:
                    mem_row = await cur_m.fetchone()
                if mem_row is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Member {member_name} not found")
                m_state = str(mem_row["state"] or "")
                m_block = str(mem_row["block_reason"] or "").strip()
                if m_state == "killed":
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"成员 @{member_name} 已退役 (killed)，不可唤醒")
                can_wake, _ = _can_auto_wake_member(m_state, m_block, allow_transient_error=True)
                if not can_wake:
                    if payload.force and m_block not in ("quota", "out_of_scope") and m_state in ("waiting", "stopped", "blocked"):
                        await tx_db.execute(
                            """
                            UPDATE swarm_members
                            SET state = CASE WHEN state = 'blocked' THEN 'waiting' ELSE state END,
                                block_reason = NULL,
                                updated_at = ?
                            WHERE swarm_id = ? AND name = ?
                            """,
                            (now, swarm_id, member_name),
                        )
                    else:
                        blocked_reply = {
                            "ok": False,
                            "action": "wake",
                            "posted": False,
                            "queued_wake": False,
                            "blocked_reason": m_block or m_state or "blocked",
                        }
                if blocked_reply is None:
                    explicit_wake_to = _extract_timeout_overrides(payload)
                    msg = await append_board_message(
                        db,
                        bus,
                        ws_manager,
                        swarm_id=swarm_id,
                        channel="main",
                        author=actor,
                        text=f"@{member_name} {wake_text}",
                        kind="post",
                        now=now,
                        coordinator_epoch=payload.coordinator_epoch,
                        require_epoch_when_taken_over=require_epoch_when_taken_over,
                        wake_report=wake_rep,
                        wake_param_overrides=({member_name: explicit_wake_to} if explicit_wake_to else None),
                        _tx_db=tx_db,
                        _deferred_side_effects=wake_fx,
                    )
        if blocked_reply is not None:
            return blocked_reply
        for nid in wake_fx.get("nodes_to_notify", set()):
            bus.notify_node(str(nid))
        bus.notify_swarm(swarm_id)
        for post_ev in wake_fx.get("ws_posts", []):
            await _broadcast_swarm_event(
                ws_manager,
                event="post",
                swarm_id=swarm_id,
                data=post_ev,
                now=now,
            )
        return {
            "ok": True,
            "action": "wake",
            "posted": True,
            "queued_wake": member_name in (wake_rep.get("queued") or []),
            "blocked_reason": (wake_rep.get("blocked") or {}).get(member_name),
            "message": msg,
        }

    if payload.action == "stop":
        notify_stop_node: str | None = None
        async with bus.write_lock:
            async with _savepoint_tx(db) as tx_db:
                fresh_swarm = await _require_swarm_row(tx_db, swarm_id)
                _verify_ctrl_epoch_in_lock(fresh_swarm)
                async with tx_db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (swarm_id, member_name),
                ) as cur_m:
                    mem_row = await cur_m.fetchone()
                if mem_row is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Member {member_name} not found")
                if str(mem_row["state"]) == "killed":
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"成员 @{member_name} 已退役 (killed)，不可停止",
                    )
                await tx_db.execute(
                    "UPDATE swarm_members SET state = 'stopped', updated_at = ? WHERE swarm_id = ? AND name = ?",
                    (now, swarm_id, member_name),
                )
                task = None
                if str(mem_row["driver"]) in ("paseo", "cli", "agy_ls"):
                    stop_def_repo = str(fresh_swarm["repo_root"] or "").strip()
                    mem_row = await _sanitize_legacy_polluted_member_workspace(
                        tx_db,
                        swarm_id,
                        mem_row,
                        stop_def_repo,
                    )
                    (
                        stop_pending_targets,
                        stop_del_sids,
                        stop_cli_sids,
                        stop_wt_keys,
                        stop_repo_branches,
                        stop_inv_paths,
                        _stop_exp,
                    ) = await _collect_member_pending_cleanup_targets(
                        tx_db,
                        swarm_id,
                        mem_row,
                        stop_def_repo,
                    )
                    min_resumable_seq = await _get_member_min_resumable_seq(tx_db, swarm_id, member_name)
                    # 严格将清理列表与恢复句柄分离：stop 顶层 driver_session_id 仅取当前成员已绑定的有效句柄，绝不回填切模前的旧会话！
                    eff_stop_sid = mem_row["driver_session_id"]
                    own_stop_done_sids = stop_del_sids if str(mem_row["driver"]) == "paseo" else stop_cli_sids
                    if eff_stop_sid and (
                        str(eff_stop_sid) in own_stop_done_sids
                        or any(
                            pt.get("repo_conflict")
                            and str(pt.get("driver") or "") == str(mem_row["driver"])
                            and str(pt.get("driver_session_id") or "") == str(eff_stop_sid)
                            for pt in stop_pending_targets
                        )
                    ):
                        eff_stop_sid = None
                    raw_s_wt = str(mem_row["worktree_path"] or "").strip()
                    raw_s_br = str(mem_row["branch_name"] or "").strip()
                    if raw_s_wt in stop_inv_paths:
                        eff_stop_wt = None
                        eff_stop_br = None
                    else:
                        s_wt_done = (not raw_s_wt) or any(
                            bool(k.split("|", 1)[0]) and k.split("|", 1)[0] == raw_s_wt
                            for k in stop_wt_keys
                        )
                        s_br_done = (not raw_s_br) or (
                            f"{stop_def_repo}|{raw_s_br}" in stop_repo_branches
                            or (not stop_repo_branches and raw_s_wt and f"{raw_s_wt}|{raw_s_br}" in stop_wt_keys)
                        )
                        eff_stop_wt = None if s_wt_done else raw_s_wt
                        eff_stop_br = None if s_br_done else raw_s_br
                    notify_stop_node = str(mem_row["node_id"])
                    task = await _enqueue_swarm_task(
                        tx_db,
                        bus,
                        swarm_id=swarm_id,
                        target_node=notify_stop_node,
                        member_name=member_name,
                        action="stop_worker",
                        params={
                            "driver": str(mem_row["driver"]),
                            "driver_session_id": eff_stop_sid,
                            "worktree_path": eff_stop_wt,
                            "branch_name": eff_stop_br,
                            "repo_root": str(fresh_swarm["repo_root"] or ""),
                            "current_provider_model": str(mem_row["provider_model"] or ""),
                            "current_model_family": str(mem_row["model_family"] or ""),
                            "min_resumable_seq": min_resumable_seq,
                            "pending_cleanup_targets": stop_pending_targets,
                        },
                        now=now,
                        notify_immediately=False,
                    )
                async with tx_db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (swarm_id, member_name),
                ) as cur_u:
                    updated = await cur_u.fetchone()
                assert updated is not None
                serialized = _serialize_member_row(updated)
        if notify_stop_node:
            bus.notify_node(notify_stop_node)
        await _broadcast_swarm_event(
            ws_manager,
            event="member_state",
            swarm_id=swarm_id,
            data={"member": serialized},
            now=now,
        )
        return {"ok": True, "action": "stop", "member": serialized, "task": task}

    if payload.action == "refresh_diff":
        notify_rd_node: str | None = None
        async with bus.write_lock:
            async with _savepoint_tx(db) as tx_db:
                fresh_swarm = await _require_swarm_row(tx_db, swarm_id)
                _verify_ctrl_epoch_in_lock(fresh_swarm)
                async with tx_db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (swarm_id, member_name),
                ) as cur_m:
                    mem_row = await cur_m.fetchone()
                if mem_row is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Member {member_name} not found")
                if str(mem_row["state"]) == "killed":
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"成员 @{member_name} 已退役 (killed)，不可刷新产物",
                    )
                notify_rd_node = str(mem_row["node_id"])
                task = await _enqueue_swarm_task(
                    tx_db,
                    bus,
                    swarm_id=swarm_id,
                    target_node=notify_rd_node,
                    member_name=member_name,
                    action="refresh_diff",
                    params={
                        "worktree_path": mem_row["worktree_path"],
                        "branch_name": mem_row["branch_name"],
                        "base_commit": mem_row["base_commit"] or str(fresh_swarm["base_commit"] or ""),
                        "repo_root": str(fresh_swarm["repo_root"] or ""),
                        "driver_session_id": mem_row["driver_session_id"],
                        "driver": str(mem_row["driver"]),
                        "role": str(mem_row["role"]),
                        "workspace_mode": str(mem_row["workspace_mode"]),
                        "owned_paths": _safe_json_loads(mem_row["owned_paths_json"], []),
                    },
                    now=now,
                    notify_immediately=False,
                )
        if notify_rd_node:
            bus.notify_node(notify_rd_node)
        return {"ok": True, "action": "refresh_diff", "task": task}

    if payload.action == "approve_merge":
        home_node = ""
        async with bus.write_lock:
            async with _savepoint_tx(db) as tx_db:
                fresh_swarm = await _require_swarm_row(tx_db, swarm_id)
                _verify_ctrl_epoch_in_lock(fresh_swarm)
                if str(fresh_swarm["status"]) in ("completed", "archived"):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Swarm 已处于 {fresh_swarm['status']} 状态，无法合入切片",
                    )
                async with tx_db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (swarm_id, member_name),
                ) as cur_m:
                    mem_row = await cur_m.fetchone()
                if mem_row is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Member {member_name} not found")
                if str(mem_row["state"]) == "killed":
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="已销毁成员不可执行合入")
                out_of_scope = _safe_json_loads(mem_row["diff_out_of_scope_json"], [])
                if out_of_scope and not payload.force:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "OUT_OF_SCOPE_REQUIRES_FORCE",
                            "message": f"成员 @{member_name} 含范围外变更 {out_of_scope}，确认无误后请勾选强制合入 (force=true)",
                            "out_of_scope_files": out_of_scope,
                        },
                    )
                home_node = str(fresh_swarm["home_node"])
                await tx_db.execute(
                    """
                    UPDATE swarm_members
                    SET state = 'merging', block_reason = NULL, updated_at = ?
                    WHERE swarm_id = ? AND name = ?
                    """,
                    (now, swarm_id, member_name),
                )
                task = await _enqueue_swarm_task(
                    tx_db,
                    bus,
                    swarm_id=swarm_id,
                    target_node=home_node,
                    member_name=member_name,
                    action="merge_slice",
                    params={
                        "member_name": member_name,
                        "source_node": str(mem_row["node_id"]),
                        "home_node": home_node,
                        "repo_root": str(fresh_swarm["repo_root"] or ""),
                        "base_branch": str(fresh_swarm["base_branch"] or ""),
                        "branch_name": mem_row["branch_name"],
                        "worktree_path": mem_row["worktree_path"],
                        "head_commit": mem_row["head_commit"],
                        "diff_patch": str(mem_row["diff_patch"] or ""),
                        "cleanup_worktree": True,
                        "approved_by": actor,
                    },
                    now=now,
                    notify_immediately=False,
                )
                async with tx_db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (swarm_id, member_name),
                ) as cur_u:
                    updated = await cur_u.fetchone()
                assert updated is not None
                serialized = _serialize_member_row(updated)
        if home_node:
            bus.notify_node(home_node)
        await _broadcast_swarm_event(
            ws_manager,
            event="member_state",
            swarm_id=swarm_id,
            data={"member": serialized, "task": task},
            now=now,
        )
        return {"ok": True, "action": "approve_merge", "member": serialized, "task": task}

    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unsupported action {payload.action}")


async def channel_op_impl(
    request: Request,
    swarm_id: str,
    payload: SwarmChannelOpRequest,
    *,
    require_epoch_when_taken_over: bool = False,
) -> dict[str, Any]:
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    now = int(time.time())
    if payload.op == "list":
        async with read_db_scope(db) as rdb:
            await _require_swarm_row(rdb, swarm_id)
            async with rdb.execute(
                "SELECT * FROM swarm_channels WHERE swarm_id = ? ORDER BY CASE WHEN channel = 'main' THEN 0 ELSE 1 END, channel ASC",
                (swarm_id,),
            ) as cur:
                ch_rows = await cur.fetchall()
            async with rdb.execute(
                "SELECT name, channels_json FROM swarm_members WHERE swarm_id = ? AND state != 'killed'",
                (swarm_id,),
            ) as cur:
                m_rows = await cur.fetchall()
        channels_out = []
        for r in ch_rows:
            item = _serialize_channel_row(r)
            ch_name = item["channel"]
            subs = [
                str(mr["name"])
                for mr in m_rows
                if ch_name == "main" or ch_name in _safe_json_loads(mr["channels_json"], ["main"])
            ]
            item["subscribers"] = subs
            item["subscriber_count"] = len(subs)
            channels_out.append(item)
        return {"ok": True, "channels": channels_out}

    srow = await _require_swarm_row(db, swarm_id)
    if payload.actor == "coordinator":
        _verify_coordinator_epoch(
            srow,
            "coordinator",
            payload.coordinator_epoch,
            require_when_taken_over=require_epoch_when_taken_over,
        )

    if not payload.channel:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="channel 参数必填")

    ch = payload.channel
    async with bus.write_lock:
        async with _savepoint_tx(db) as tx_db:
            fresh_srow = await _require_swarm_row(tx_db, swarm_id)
            if payload.actor == "coordinator" or require_epoch_when_taken_over or payload.coordinator_epoch is not None:
                _verify_coordinator_epoch(
                    fresh_srow,
                    "coordinator" if payload.actor == "coordinator" else payload.actor,
                    payload.coordinator_epoch,
                    require_when_taken_over=require_epoch_when_taken_over,
                )
            if str(fresh_srow["status"]) in ("completed", "archived") and payload.op != "archive":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Swarm 已处于 {fresh_srow['status']} 状态，无法修改频道",
                )
            if payload.op == "create":
                await tx_db.execute(
                    """
                    INSERT INTO swarm_channels (swarm_id, channel, topic, archived, created_by, created_at)
                    VALUES (?, ?, ?, 0, ?, ?)
                    ON CONFLICT(swarm_id, channel) DO UPDATE SET
                        topic = CASE WHEN excluded.topic != '' THEN excluded.topic ELSE swarm_channels.topic END,
                        archived = 0
                    """,
                    (swarm_id, ch, payload.topic.strip(), payload.actor, now),
                )
            elif payload.op == "archive":
                if ch == "main":
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="不能归档 #main 主频道")
                await tx_db.execute(
                    "UPDATE swarm_channels SET archived = 1 WHERE swarm_id = ? AND channel = ?",
                    (swarm_id, ch),
                )
            elif payload.op in ("subscribe", "unsubscribe"):
                if not payload.name:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="name 参数必填")
                if ch == "main" and payload.op == "unsubscribe":
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="所有成员必须常驻 #main 频道")
                async with tx_db.execute(
                    "SELECT channels_json FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (swarm_id, payload.name),
                ) as cur:
                    mrow = await cur.fetchone()
                if mrow is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Member {payload.name} not found")
                cur_channels: list[str] = _safe_json_loads(mrow["channels_json"], ["main"])
                if "main" not in cur_channels:
                    cur_channels.insert(0, "main")
                if payload.op == "subscribe":
                    async with tx_db.execute(
                        "SELECT archived FROM swarm_channels WHERE swarm_id = ? AND channel = ?",
                        (swarm_id, ch),
                    ) as cur_ca:
                        ca_row = await cur_ca.fetchone()
                    if ca_row is not None and bool(ca_row["archived"]):
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=f"频道 #{ch} 已归档，不可订阅",
                        )
                    await tx_db.execute(
                        "INSERT OR IGNORE INTO swarm_channels (swarm_id, channel, topic, archived, created_by, created_at) VALUES (?, ?, '', 0, ?, ?)",
                        (swarm_id, ch, payload.actor, now),
                    )
                    if ch not in cur_channels:
                        cur_channels.append(ch)
                else:
                    cur_channels = [c for c in cur_channels if c != ch]
                await tx_db.execute(
                    "UPDATE swarm_members SET channels_json = ?, updated_at = ? WHERE swarm_id = ? AND name = ?",
                    (json.dumps(cur_channels, ensure_ascii=False), now, swarm_id, payload.name),
                )

    return await channel_op_impl(request, swarm_id, SwarmChannelOpRequest(op="list"))


async def check_swarms_once(
    db: aiosqlite.Connection,
    ws_manager: ConnectionManager | None,
    *,
    bus: SwarmEventBus | None = None,
    lease_lock: asyncio.Lock | None = None,
    now: int | None = None,
) -> dict[str, int]:
    """0 Token 确定性巡检：回收过期任务、释放失联 Worker 租约、90s 静默自动发送 @coordinator [stall] 破死锁。"""
    current = int(time.time()) if now is None else now
    eff_bus = bus or SwarmEventBus()
    eff_write_lock = _resolve_write_lock(db, bus)
    eff_lease_lock = lease_lock or asyncio.Lock()

    # 1 & 2a. 过期超时任务与停靠满 90s 的交互式会话状态归位（统一在 write_lock 内提交，避免与共享连接其他写事务交错）
    async with eff_write_lock:
        c_tasks = await db.execute(
            """
            UPDATE swarm_tasks
            SET status = 'expired', finished_at = COALESCE(finished_at, ?)
            WHERE status IN ('queued', 'running') AND expires_at <= ?
            """,
            (current, current),
        )
        expired_tasks = c_tasks.rowcount if c_tasks.rowcount is not None else 0
        await db.execute(
            """
            UPDATE swarm_members
            SET state = 'waiting', updated_at = ?
            WHERE driver IN ('attach', 'web')
              AND state = 'working'
              AND (? - heartbeat_at) >= ?
            """,
            (current, current, STALL_THRESHOLD_SEC),
        )
        await db.commit()

    # 2b. 检查所属节点已离线或后台心跳失联的 running Worker，将其安全置为 stopped 并释放占用的 GPU 租约
    async with db.execute(
        """
        SELECT m.swarm_id, m.name, m.node_id, m.driver, m.heartbeat_at, n.status AS node_status
        FROM swarm_members m
        JOIN swarms s ON s.swarm_id = m.swarm_id
        LEFT JOIN nodes n ON n.id = m.node_id
        WHERE s.status = 'active'
          AND m.name != 'coordinator'
          AND m.driver IN ('paseo', 'cli', 'agy_ls')
          AND m.state IN ('spawning', 'working', 'merging')
        """
    ) as cur:
        running_workers = await cur.fetchall()

    reaped_workers = 0
    for rw in running_workers:
        hb_age = current - int(rw["heartbeat_at"] or 0)
        node_offline = str(rw["node_status"] or "") == "offline"
        if node_offline or hb_age >= WORKER_HEARTBEAT_TIMEOUT_SEC:
            sid = str(rw["swarm_id"])
            mname = str(rw["name"])
            async with eff_write_lock:
                await db.execute(
                    """
                    UPDATE swarm_members
                    SET state = 'stopped', updated_at = ?
                    WHERE swarm_id = ? AND name = ? AND state IN ('spawning', 'working', 'merging')
                    """,
                    (current, sid, mname),
                )
                await db.commit()
            await release_leases_for_holder(
                db,
                eff_lease_lock,
                holder_exact=f"swarm:{sid}:{mname}",
                actor="system_monitor",
                reason="worker_heartbeat_timeout_or_node_offline",
                now=current,
            )
            reaped_workers += 1
            eff_bus.notify_swarm(sid)
            async with db.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                (sid, mname),
            ) as cur:
                mrow = await cur.fetchone()
            if mrow is not None:
                await _broadcast_swarm_event(
                    ws_manager,
                    event="member_state",
                    swarm_id=sid,
                    data={"member": _serialize_member_row(mrow, include_patch=False)},
                    now=current,
                )

    # 3. 90s 全员空闲未完结 Stall 零 Token 破局（锁内原子复核板头去重水位 + 显式限定 @coordinator 单一收件人防前缀误唤醒）
    async with db.execute("SELECT swarm_id FROM swarms WHERE status = 'active'") as cur:
        active_swarms = await cur.fetchall()

    stalls_triggered = 0
    for srow in active_swarms:
        sid = str(srow["swarm_id"])
        emitted_stall_fx: dict[str, Any] | None = None

        async with eff_write_lock:
            async with _savepoint_tx(db) as tx_db:
                async with tx_db.execute("SELECT * FROM swarms WHERE swarm_id = ? AND status = 'active'", (sid,)) as cur_s:
                    fresh_s = await cur_s.fetchone()
                if fresh_s is None:
                    continue
                head_seq = int(fresh_s["head_seq"])
                last_stall_seq = int(fresh_s["last_stall_seq"])
                idle_sec = current - int(fresh_s["last_activity_at"])
                if idle_sec < STALL_THRESHOLD_SEC or head_seq <= last_stall_seq or head_seq == 0:
                    continue

                async with tx_db.execute(
                    "SELECT name, state, block_reason, updated_at FROM swarm_members WHERE swarm_id = ? AND state != 'killed'",
                    (sid,),
                ) as cur_m:
                    mrows = await cur_m.fetchall()

                task_workers = [m for m in mrows if str(m["name"]) != "coordinator"]
                if not task_workers:
                    continue
                if any(str(m["state"]) in ("spawning", "working", "merging") for m in mrows):
                    continue

                async with tx_db.execute(
                    """
                    SELECT 1 FROM swarm_tasks
                    WHERE swarm_id = ?
                      AND status IN ('queued', 'running')
                      AND expires_at > ?
                      AND (
                          action NOT IN ('spawn_worker', 'wake_worker', 'switch_model', 'stop_worker', 'kill_worker')
                          OR task_id = (
                              SELECT active_task_id FROM swarm_members m
                              WHERE m.swarm_id = swarm_tasks.swarm_id AND m.name = swarm_tasks.member_name
                          )
                      )
                    LIMIT 1
                    """,
                    (sid, current),
                ) as cur_t:
                    if await cur_t.fetchone() is not None:
                        continue

                async with tx_db.execute(
                    "SELECT seq, author, kind, tag, mentions_json, created_at FROM swarm_messages WHERE swarm_id = ? ORDER BY seq DESC LIMIT 1",
                    (sid,),
                ) as cur_lm:
                    last_msg = await cur_lm.fetchone()
                if last_msg is not None:
                    if str(last_msg["kind"] or "") == "stall" and str(last_msg["author"] or "") == "monitor":
                        continue
                    l_author = str(last_msg["author"] or "")
                    l_tag = str(last_msg["tag"] or "")
                    l_mentions = _safe_json_loads(last_msg["mentions_json"], [])
                    l_ts = int(last_msg["created_at"] or 0)
                    has_newer_urgent_block = any(
                        str(m["block_reason"] or "") in ("error", "out_of_scope")
                        and int(m["updated_at"] or 0) > l_ts
                        for m in task_workers
                    )
                    if (
                        not has_newer_urgent_block
                        and l_author == "coordinator"
                        and not l_mentions
                        and l_tag in ("[checkpoint]", "[epoch]", "[merged]", "[done]")
                    ):
                        continue

                blocked_summary = [
                    f"`{m['name']}`({m['block_reason'] or 'blocked'})"
                    for m in task_workers
                    if str(m["state"]) == "blocked" or m["block_reason"]
                ]
                hint = f" 阻塞项: {', '.join(blocked_summary)}。" if blocked_summary else ""
                side_fx: dict[str, Any] = {"nodes_to_notify": set(), "ws_posts": []}
                # 板头复核、发帖入库与 last_stall_seq=next_seq 更新置于同一写锁原子事务内，任一异常全量回滚
                await append_board_message(
                    db,
                    eff_bus,
                    ws_manager,
                    swarm_id=sid,
                    channel="main",
                    author="monitor",
                    text=(
                        f"@coordinator [stall] 全队已静默 {idle_sec}s（黑板停在 #{head_seq}），当前无正在执行的任务回合。{hint}"
                        "请检查最新报告指派下一步、合入已完成切片，或以无 @ 的 [done] 结项。"
                    ),
                    kind="stall",
                    meta={"idle_sec": idle_sec, "prior_head_seq": head_seq},
                    now=current,
                    explicit_mentions=["coordinator"],
                    _tx_db=tx_db,
                    _deferred_side_effects=side_fx,
                )
                emitted_stall_fx = side_fx

        if emitted_stall_fx is not None:
            for nid in emitted_stall_fx.get("nodes_to_notify", set()):
                eff_bus.notify_node(str(nid))
            eff_bus.notify_swarm(sid)
            for post_ev in emitted_stall_fx.get("ws_posts", []):
                await _broadcast_swarm_event(
                    ws_manager,
                    event="post",
                    swarm_id=sid,
                    data=post_ev,
                    now=current,
                )
            stalls_triggered += 1

    return {
        "expired_tasks": expired_tasks,
        "reaped_workers": reaped_workers,
        "stalls_triggered": stalls_triggered,
    }


async def prune_old_swarms_once(
    db: aiosqlite.Connection,
    now: int | None = None,
    *,
    bus: SwarmEventBus | None = None,
) -> dict[str, int]:
    """清理超过 30 天的已完成/归档 Swarm 的大体积 diff_patch 及历史已完成任务记录。"""
    current = int(time.time()) if now is None else now
    cutoff_30d = current - 30 * 86400
    cutoff_90d = current - 90 * 86400
    eff_write_lock = _resolve_write_lock(db, bus)

    async with eff_write_lock:
        c1 = await db.execute(
            """
            UPDATE swarm_members
            SET diff_patch = ''
            WHERE diff_patch IS NOT NULL AND diff_patch != ''
              AND swarm_id IN (
                  SELECT swarm_id FROM swarms
                  WHERE status IN ('completed', 'archived') AND last_activity_at < ?
              )
            """,
            (cutoff_30d,),
        )
        c2 = await db.execute(
            """
            DELETE FROM swarm_tasks
            WHERE status IN ('succeeded', 'failed', 'expired') AND created_at < ?
            """,
            (cutoff_30d,),
        )
        c3 = await db.execute(
            "DELETE FROM swarms WHERE status = 'archived' AND last_activity_at < ?",
            (cutoff_90d,),
        )
        await db.commit()
    return {
        "swarm_patches_trimmed": c1.rowcount if c1.rowcount is not None else 0,
        "swarm_tasks_deleted": c2.rowcount if c2.rowcount is not None else 0,
        "archived_swarms_deleted": c3.rowcount if c3.rowcount is not None else 0,
    }


# ==================== /ingest/v1/swarm/* (节点与 MCP Bearer Token 鉴权) ====================


@ingest_swarm_router.get("/models")
async def ingest_get_swarm_models(
    request: Request,
    node_id: str | None = Query(default=None),
    _node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    items = await list_model_catalog_impl(request.app.state.db, node_id=node_id)
    return {"server_time": int(time.time()), "models": items}


@ingest_swarm_router.post("/models")
async def ingest_sync_swarm_models(
    payload: NodeModelCatalogSyncRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    caller_node = str(node_row["id"])
    async with get_swarm_bus(request).write_lock:
        items = await sync_node_model_catalog(
            request.app.state.db,
            node_id=caller_node,
            items=payload.items,
            replace_all=payload.replace_all,
        )
    await _broadcast_swarm_event(
        getattr(request.app.state, "ws_manager", None),
        event="catalog_update",
        swarm_id="*",
        data={"node_id": caller_node, "models": items},
    )
    return {"ok": True, "node_id": caller_node, "models": items}


@ingest_swarm_router.post("")
async def ingest_create_swarm(
    payload: SwarmCreateRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    caller_node = str(node_row["id"])
    return await create_swarm_impl(
        request,
        payload,
        created_by=f"node:{caller_node}",
        default_home_node=caller_node,
    )


@ingest_swarm_router.get("")
async def ingest_list_swarms(
    request: Request,
    status: str = Query(default="active"),
    project: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    _node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await list_swarms_impl(
        request.app.state.db,
        status_filter=status,
        project=project,
        limit=limit,
    )


async def resolve_workgroup_impl(
    db: aiosqlite.Connection,
    *,
    swarm_id: str | None = None,
    query: str = "",
    project: str = "",
    repo_root: str = "",
) -> dict[str, Any]:
    """按精确 swarm_id、当前仓库路径、项目名或标题关键词智能定位活跃工作群。"""
    sid = (swarm_id or "").strip()
    q = (query or "").strip()
    if sid.startswith("swm_"):
        row = await _require_swarm_row(db, sid)
        return {"matched": _serialize_swarm_row(row), "candidates": [_serialize_swarm_row(row)]}
    if q.startswith("swm_"):
        row = await _require_swarm_row(db, q)
        return {"matched": _serialize_swarm_row(row), "candidates": [_serialize_swarm_row(row)]}

    listing = await list_swarms_impl(db, status_filter="active", limit=50)
    active_list = listing["swarms"]
    if not active_list:
        all_listing = await list_swarms_impl(db, status_filter="all", limit=20)
        return {"matched": None, "candidates": all_listing["swarms"]}

    clean_repo = (repo_root or "").strip().rstrip("/")
    clean_proj = (project or "").strip().lower()
    q_low = q.lower()

    if q_low in ("latest", "last", "最新", "最近"):
        return {"matched": active_list[0], "candidates": active_list[:8]}

    scored: list[tuple[int, dict[str, Any]]] = []
    for item in active_list:
        sc = 0
        it_repo = str(item.get("repo_root") or "").rstrip("/")
        it_proj = str(item.get("project") or "").lower()
        it_title = str(item.get("title") or "").lower()

        if q_low:
            # 调用方显式指定了搜索词时，必须命中该关键词，禁止被当前工作目录 repo_root 误导串入无关工作群！
            if q_low == it_proj or q_low == str(item.get("swarm_id")).lower():
                sc += 140
            elif q_low in it_title or q_low in it_proj or q_low in it_repo.lower():
                sc += 85
            else:
                continue

        if clean_repo and it_repo:
            if clean_repo == it_repo:
                sc += 120
            elif clean_repo.startswith(f"{it_repo}/") or it_repo.startswith(f"{clean_repo}/"):
                sc += 85
        if clean_proj and it_proj == clean_proj:
            sc += 80
        if not q_low and not clean_repo and not clean_proj and len(active_list) == 1:
            sc += 40

        if sc > 0:
            scored.append((sc, item))

    scored.sort(key=lambda pair: (pair[0], int(pair[1].get("last_activity_at") or 0)), reverse=True)
    matched = scored[0][1] if scored else (active_list[0] if len(active_list) == 1 and not q_low else None)
    return {
        "matched": matched,
        "candidates": [s[1] for s in scored[:8]] if scored else active_list[:8],
    }


async def takeover_coordinator_impl(
    request: Request,
    swarm_id: str,
    *,
    target_node: str,
    agent_kind: AgentKind,
    provider_model: str = "",
    from_member: str | None = None,
    claim_from_member: str | None = None,
    claim_epoch: int | None = None,
    force: bool = False,
    allow_model_override: bool = False,
    auto_triggered: bool = False,
    reason: str = "",
    actor: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """平滑移交或超时自动接管工作群总控 (@coordinator)，同一锁序与单事务原子更新席位、过户有效租约、递增代际并记录交接公告。"""
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    lease_lock = get_lease_lock(request)
    ws_manager: ConnectionManager | None = getattr(request.app.state, "ws_manager", None)
    current = int(time.time()) if now is None else now

    raw_from = (from_member or "").strip().lower()
    if raw_from in ("coordinator", "system", "monitor", "all"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"from_member 不能指定保留名称 {raw_from!r}",
        )
    clean_from = validate_swarm_identifier(raw_from, "from_member") if raw_from else ""
    raw_claim_from = (claim_from_member or "").strip().lower()
    clean_claim_from = validate_swarm_identifier(raw_claim_from, "from_member") if raw_claim_from else ""
    explicit_node = target_node.strip()

    # 统一锁顺序：lease_lock -> bus.write_lock，并在独立隔离 SQLite 事务连接 (_isolated_tx_conn) 内完成校验、租约过户、代际递增与系统公告入库
    async with lease_lock:
        async with bus.write_lock:
            # 单赢家会话绑定认领：必须显式出示 claim_from_member 与 claim_epoch（且节点/类型匹配），共用带异常回滚的隔离认领事务！
            if clean_claim_from:
                if claim_epoch is None:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail={
                            "code": "INVALID_CLAIM_TOKEN",
                            "message": "认领升格总控必须同时携带目标代际 claim_epoch（或使用 claim:<peer>:<epoch>）",
                        },
                    )
                swarm_row_c = await _require_swarm_row(db, swarm_id)
                if str(swarm_row_c["status"]) in ("completed", "archived"):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"工作群已处于 {swarm_row_c['status']} 状态，无法移交总控",
                    )
                async with db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = 'coordinator'",
                    (swarm_id,),
                ) as cur_c0:
                    coord_row_c = await cur_c0.fetchone()
                presence_c = compute_coordinator_presence(swarm_row_c, coord_row_c, bus, current)
                cur_ep_claim = int(dict(swarm_row_c).get("coordinator_epoch") or 1)
                if int(claim_epoch) != cur_ep_claim:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "COORDINATOR_EPOCH_STALE",
                            "message": f"认领代际 #{claim_epoch} 已过期（当前最新总控代际为 #{cur_ep_claim}）",
                            "provided_epoch": claim_epoch,
                            "current_epoch": cur_ep_claim,
                        },
                    )
                added_tag_cur = str(coord_row_c["added_by"] or "") if coord_row_c is not None else ""
                valid_tags = (
                    f"pending_takeover:{clean_claim_from}:{cur_ep_claim}",
                    f"claimed_by:{clean_claim_from}:{cur_ep_claim}",
                )
                req_node = explicit_node or str(swarm_row_c["home_node"])
                if (
                    coord_row_c is None
                    or added_tag_cur not in valid_tags
                    or req_node != str(coord_row_c["node_id"])
                    or agent_kind != str(coord_row_c["agent_kind"])
                ):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "COORDINATOR_CLAIM_MISMATCH",
                            "message": (
                                f"总控升格认领校验未通过：当前代际 #{cur_ep_claim} 并非待 @{clean_claim_from} "
                                f"({req_node}/{agent_kind}) 认领状态，已阻止串会话误接管。"
                            ),
                            "current_epoch": cur_ep_claim,
                            "coordinator_presence": presence_c,
                        },
                    )
                cur_head_claim = int(swarm_row_c["head_seq"])
                await _execute_promoted_claim_tx(
                    db,
                    swarm_id=swarm_id,
                    peer_name=clean_claim_from,
                    epoch=cur_ep_claim,
                    now=current,
                    min_last_seen_seq=cur_head_claim,
                )
                detail_claim = await get_swarm_detail_impl(db, swarm_id, include_patches=False, bus=bus)
                coord_claim = next((m for m in detail_claim["members"] if m["name"] == "coordinator"), None)
                if coord_claim is not None:
                    await _broadcast_swarm_event(
                        ws_manager,
                        event="member_state",
                        swarm_id=swarm_id,
                        data={"member": coord_claim},
                        now=current,
                    )
                await _broadcast_swarm_event(
                    ws_manager,
                    event="swarm_status",
                    swarm_id=swarm_id,
                    data={"swarm": detail_claim["swarm"], "coordinator_presence": detail_claim["coordinator_presence"]},
                    now=current,
                )
                return {
                    "ok": True,
                    "claimed_pending": True,
                    "swarm_id": swarm_id,
                    "coordinator_epoch": cur_ep_claim,
                    "previous_epoch": cur_ep_claim,
                    "auto_triggered": False,
                    "coordinator": coord_claim,
                    "coordinator_presence": detail_claim["coordinator_presence"],
                    "handover_message": None,
                    "swarm": detail_claim["swarm"],
                    "members": detail_claim["members"],
                }

            race_lost_presence: dict[str, Any] | None = None
            async with _isolated_tx_conn(db) as tx_db:
                swarm_row = await _require_swarm_row(tx_db, swarm_id)
                if str(swarm_row["status"]) in ("completed", "archived"):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"工作群已处于 {swarm_row['status']} 状态，无法移交总控",
                    )
                async with tx_db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = 'coordinator'",
                    (swarm_id,),
                ) as cur:
                    coord_row = await cur.fetchone()

                presence = compute_coordinator_presence(swarm_row, coord_row, bus, current)
                if presence["is_online"]:
                    if auto_triggered:
                        race_lost_presence = presence
                    elif not force:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail={
                                "code": "COORDINATOR_STILL_ACTIVE",
                                "message": (
                                    f"当前总控 @coordinator 仍处于在线活跃状态（节点: {presence['node_id']} · "
                                    f"状态: {presence['status']} · 距上次心跳 {presence['idle_sec']}s < {COORDINATOR_ACTIVE_TTL_SEC}s），"
                                    "已拦截误抢占。如需多窗口并存请作为对等席位 join；若确认原总控已关闭需立即强制移交，请传 force=true。"
                                ),
                                "coordinator_presence": presence,
                            },
                        )

                if race_lost_presence is None:
                    from_row = None
                    if clean_from:
                        async with tx_db.execute(
                            "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                            (swarm_id, clean_from),
                        ) as cur:
                            from_row = await cur.fetchone()
                        if from_row is None:
                            raise HTTPException(
                                status_code=status.HTTP_404_NOT_FOUND,
                                detail={"code": "FROM_MEMBER_NOT_FOUND", "message": f"指定的来源对等席位 @{clean_from} 不存在"},
                            )
                        if str(from_row["state"]) == "killed":
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail={"code": "FROM_MEMBER_RETIRED", "message": f"来源席位 @{clean_from} 已退役 (killed)，无法升格为总控"},
                            )
                        if str(from_row["driver"]) not in ("attach", "web"):
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail={
                                    "code": "FROM_MEMBER_NOT_INTERACTIVE",
                                    "message": f"仅交互式挂载席位 (attach/web) 可升格为总控，@{clean_from} 当前驱动为 {from_row['driver']}",
                                },
                            )
                        if explicit_node and explicit_node != str(from_row["node_id"]):
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail={
                                    "code": "FROM_MEMBER_NODE_MISMATCH",
                                    "message": f"来源席位 @{clean_from} 所在节点为 {from_row['node_id']}，与请求节点 {explicit_node} 不一致",
                                },
                            )

                    eff_node = (
                        str(from_row["node_id"])
                        if from_row is not None
                        else (explicit_node or str(swarm_row["home_node"]))
                    )
                    eff_ak: AgentKind = (
                        str(from_row["agent_kind"])  # type: ignore[assignment]
                        if (
                            from_row is not None
                            and not provider_model.strip()
                            and str(from_row["agent_kind"]) in ("antigravity", "claude", "codex", "human", "cli")
                        )
                        else agent_kind
                    )
                    raw_pm = provider_model.strip() or (
                        str(from_row["provider_model"] or "") if from_row is not None else ""
                    )
                    if raw_pm and not raw_pm.endswith(("/interactive", "/coordinator", "/peer", "/web")):
                        try:
                            pol = resolve_explicit_model_spec(raw_pm)
                        except ModelPolicyError as exc:
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail={"code": exc.code, "message": exc.message},
                            ) from exc
                        if pol is not None:
                            p_prov, p_mod, p_base, p_fam, _ = pol
                            goal_body = ""
                            async with tx_db.execute(
                                "SELECT body FROM swarm_messages WHERE swarm_id = ? AND seq = 1",
                                (swarm_id,),
                            ) as cur_g:
                                g_row = await cur_g.fetchone()
                                if g_row is not None:
                                    goal_body = str(g_row["body"] or "")
                            takeover_ctx = f"{swarm_row['title']} {swarm_row['project']} {goal_body}"
                            tk_guard = check_keyword_model_guards(takeover_ctx, p_base)
                            if tk_guard is not None and not allow_model_override:
                                raise HTTPException(
                                    status_code=status.HTTP_409_CONFLICT,
                                    detail={
                                        "code": tk_guard["code"],
                                        "message": f"合规保护拦截（{tk_guard['guard_id']}）：检测到命中关键词 {tk_guard['detected_keyword']!r}，禁止使用 {p_base} 担任总控。{tk_guard['warning']}",
                                    },
                                )
                            eff_pm = f"{p_prov}/{p_mod}"
                            eff_fam: SwarmModelFamily = p_fam  # type: ignore[assignment]
                        else:
                            eff_pm = raw_pm
                            eff_fam = infer_model_family(eff_pm, eff_ak)
                    else:
                        eff_pm = raw_pm if raw_pm else f"{eff_ak}/coordinator"
                        eff_fam = infer_model_family(eff_pm, eff_ak)

                    old_epoch = int(dict(swarm_row).get("coordinator_epoch") or 1)
                    new_epoch = old_epoch + 1
                    old_node = presence["node_id"]
                    old_ak = presence["agent_kind"]
                    old_idle = presence["idle_sec"]
                    next_seq = int(swarm_row["head_seq"]) + 1

                    new_holder = f"swarm:{swarm_id}:coordinator"
                    if from_row is not None:
                        old_holder = f"swarm:{swarm_id}:{clean_from}"
                        await tx_db.execute(
                            """
                            UPDATE resource_leases
                            SET holder = ?
                            WHERE holder = ? AND status = 'active' AND expires_at > ?
                            """,
                            (new_holder, old_holder, current),
                        )
                        await tx_db.execute(
                            "UPDATE swarm_members SET state = 'killed', lease_ids_json = '[]', added_by = ?, updated_at = ? WHERE swarm_id = ? AND name = ?",
                            (f"promoted_to_coordinator:{new_epoch}", current, swarm_id, clean_from),
                        )

                    async with tx_db.execute(
                        """
                        SELECT lease_id FROM resource_leases
                        WHERE holder = ? AND status = 'active' AND expires_at > ?
                        ORDER BY acquired_at ASC
                        """,
                        (new_holder, current),
                    ) as cur_l:
                        live_coord_leases = [str(r["lease_id"]) for r in await cur_l.fetchall()]
                    live_leases_json = json.dumps(live_coord_leases)
                    coord_added_by = (
                        f"pending_takeover:{clean_from}:{new_epoch}"
                        if from_row is not None
                        else (actor or eff_node)
                    )

                    if coord_row is not None:
                        await tx_db.execute(
                            """
                            UPDATE swarm_members
                            SET node_id = ?, agent_kind = ?, driver = 'attach',
                                provider_model = ?, model_family = ?, role = 'coordinator',
                                lease_ids_json = ?, state = 'waiting', block_reason = NULL,
                                added_by = ?,
                                last_seen_seq = MAX(last_seen_seq, ?),
                                heartbeat_at = ?, updated_at = ?
                            WHERE swarm_id = ? AND name = 'coordinator'
                            """,
                            (eff_node, eff_ak, eff_pm, eff_fam, live_leases_json, coord_added_by, next_seq, current, current, swarm_id),
                        )
                    else:
                        await tx_db.execute(
                            """
                            INSERT INTO swarm_members (
                                swarm_id, name, node_id, agent_kind, driver, provider_model, model_family,
                                role, workspace_mode, owned_paths_json, channels_json, lease_ids_json,
                                state, last_seen_seq, heartbeat_at, added_by, created_at, updated_at
                            ) VALUES (?, 'coordinator', ?, ?, 'attach', ?, ?, 'coordinator', 'inherit', '[]', '["main"]', ?, 'waiting', ?, ?, ?, ?, ?)
                            """,
                            (swarm_id, eff_node, eff_ak, eff_pm, eff_fam, live_leases_json, next_seq, current, coord_added_by, current, current),
                        )

                    mode_desc = (
                        f"原总控静默 {old_idle // 60}m 超时自动接管"
                        if auto_triggered
                        else ("强制移交接管" if (presence["is_online"] and force) else "显式接管")
                    )
                    from_note = f"（由 @{clean_from} 晋升）" if clean_from else ""
                    safe_reason = re.sub(r"[\r\n\x00-\x1f]+", " ", reason.strip()).replace("@#", "#")[:200]
                    reason_note = f" · 备注: {safe_reason}" if safe_reason else ""
                    sys_body = (
                        f"总控席位 `coordinator` 已平滑移交（epoch #{old_epoch} -> #{new_epoch} · {mode_desc}）："
                        f"`{old_node}/{old_ak}` -> `{eff_node}/{eff_ak}` ({eff_pm}){from_note}{reason_note}。"
                    )
                    sys_meta = {
                        "event": "coordinator_takeover",
                        "old_epoch": old_epoch,
                        "new_epoch": new_epoch,
                        "old_node": old_node,
                        "new_node": eff_node,
                        "new_agent_kind": eff_ak,
                        "from_member": clean_from or None,
                        "auto_triggered": auto_triggered,
                    }
                    await tx_db.execute(
                        """
                        INSERT INTO swarm_messages (
                            swarm_id, seq, channel, author, kind, tag,
                            mentions_json, refs_json, body, meta_json, created_at
                        ) VALUES (?, ?, 'main', 'system', 'system', NULL, '[]', '[]', ?, ?, ?)
                        """,
                        (swarm_id, next_seq, sys_body, json.dumps(sys_meta, ensure_ascii=False), current),
                    )
                    await tx_db.execute(
                        """
                        UPDATE swarms
                        SET head_seq = ?, coordinator_epoch = ?, last_activity_at = ?
                        WHERE swarm_id = ?
                        """,
                        (next_seq, new_epoch, current, swarm_id),
                    )
                    async with tx_db.execute(
                        "SELECT * FROM swarm_messages WHERE swarm_id = ? AND seq = ?",
                        (swarm_id, next_seq),
                    ) as cur_m:
                        sys_msg_row = await cur_m.fetchone()
                    assert sys_msg_row is not None
                    sys_msg = _serialize_message_row(sys_msg_row)

            if race_lost_presence is not None:
                return {
                    "ok": False,
                    "race_lost": True,
                    "coordinator_presence": race_lost_presence,
                }

    bus.notify_swarm(swarm_id)
    detail = await get_swarm_detail_impl(db, swarm_id, include_patches=False, bus=bus)
    await _broadcast_swarm_event(
        ws_manager,
        event="post",
        swarm_id=swarm_id,
        data={"message": sys_msg, "swarm_completed": False},
        now=current,
    )
    if clean_from:
        retired_mem = next((m for m in detail["members"] if m["name"] == clean_from), None)
        if retired_mem is not None:
            await _broadcast_swarm_event(
                ws_manager,
                event="member_state",
                swarm_id=swarm_id,
                data={"member": retired_mem},
                now=current,
            )
    coord_mem = next((m for m in detail["members"] if m["name"] == "coordinator"), None)
    if coord_mem is not None:
        await _broadcast_swarm_event(
            ws_manager,
            event="member_state",
            swarm_id=swarm_id,
            data={"member": coord_mem},
            now=current,
        )
    await _broadcast_swarm_event(
        ws_manager,
        event="swarm_status",
        swarm_id=swarm_id,
        data={"swarm": detail["swarm"], "coordinator_presence": detail["coordinator_presence"]},
        now=current,
    )
    return {
        "ok": True,
        "swarm_id": swarm_id,
        "coordinator_epoch": new_epoch,
        "previous_epoch": old_epoch,
        "auto_triggered": auto_triggered,
        "coordinator": coord_mem,
        "coordinator_presence": detail["coordinator_presence"],
        "handover_message": sys_msg,
        "swarm": detail["swarm"],
        "members": detail["members"],
    }


async def join_workgroup_impl(
    request: Request,
    payload: SwarmWorkgroupJoinRequest,
    *,
    caller_node: str,
) -> dict[str, Any]:
    """供任意外部交互新会话（Codex / Claude / Antigravity）一键接入已有“工作群”并自适应处理总控在岗/离线移交。"""
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    ws_manager: ConnectionManager | None = getattr(request.app.state, "ws_manager", None)
    now = int(time.time())

    resolved = await resolve_workgroup_impl(
        db,
        swarm_id=payload.swarm_id,
        query=payload.query,
        project=payload.project,
        repo_root=payload.repo_root,
    )
    target_swarm = resolved.get("matched")
    if target_swarm is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "WORKGROUP_NOT_RESOLVED",
                "message": "未能唯一匹配活跃工作群，请从 candidates 中指定 swarm_id 或提供项目关键词",
                "candidates": resolved.get("candidates", []),
            },
        )

    sid = str(target_swarm["swarm_id"])
    swarm_row = await _require_swarm_row(db, sid)
    async with db.execute(
        "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = 'coordinator'",
        (sid,),
    ) as cur:
        coord_row = await cur.fetchone()
    prior_presence = compute_coordinator_presence(swarm_row, coord_row, bus, now)

    raw_name = (payload.name or "").strip().lower()
    is_peer_sentinel = raw_name == "peer"
    is_force_coord_sentinel = raw_name == "coordinator-force"
    claim_from = (payload.from_member or "").strip().lower()
    claim_ep = payload.claim_epoch
    is_claim_sentinel = False
    if raw_name.startswith("claim:"):
        is_claim_sentinel = True
        c_parts = raw_name.split(":")
        if len(c_parts) != 3 or not c_parts[1] or not c_parts[2].isdigit() or int(c_parts[2]) < 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "INVALID_CLAIM_TOKEN", "message": "claim 口令格式须为 claim:<peer_name>:<epoch>（必须显式携带正整数代际）"},
            )
        claim_from = validate_swarm_identifier(c_parts[1], "from_member")
        claim_ep = int(c_parts[2])
    elif claim_from:
        if claim_ep is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "INVALID_CLAIM_TOKEN", "message": "传 from_member 认领升格总控时必须同时指定 claim_epoch"},
            )
        claim_from = validate_swarm_identifier(claim_from, "from_member")

    wants_takeover = bool(
        payload.takeover is True
        or payload.takeover_mode == "takeover"
        or payload.as_coordinator
        or is_force_coord_sentinel
        or is_claim_sentinel
        or bool(claim_from)
    )
    wants_never = bool(payload.takeover is False or payload.takeover_mode == "never" or is_peer_sentinel)
    if wants_takeover and wants_never:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "CONFLICTING_TAKEOVER_ARGS",
                "message": "冲突的总控接管参数：takeover_mode='never' / takeover=false / peer 哨兵不能与 takeover 模式或认领参数同时传入",
            },
        )
    explicit_custom_name = bool(
        raw_name
        and not is_claim_sentinel
        and raw_name not in ("auto", "peer", "coordinator", "coordinator-force", "system", "monitor", "all")
    )

    eff_force = bool(payload.force or is_force_coord_sentinel)
    if wants_takeover:
        eff_takeover_mode = "takeover"
    elif wants_never:
        eff_takeover_mode = "never"
    else:
        eff_takeover_mode = payload.takeover_mode

    did_takeover = False
    granted_epoch: int | None = None
    takeover_info: dict[str, Any] | None = None

    if eff_takeover_mode == "takeover":
        takeover_info = await takeover_coordinator_impl(
            request,
            sid,
            target_node=caller_node,
            agent_kind=payload.agent_kind,
            provider_model=payload.provider_model,
            claim_from_member=claim_from or None,
            claim_epoch=claim_ep,
            force=eff_force,
            allow_model_override=False,
            auto_triggered=False,
            actor=f"join:{caller_node}",
            now=now,
        )
        eff_name = "coordinator"
        did_takeover = True
        granted_epoch = int(takeover_info["coordinator_epoch"])
        is_first_join = False
        eff_role = "coordinator"
    elif eff_takeover_mode == "auto" and not explicit_custom_name and not prior_presence["is_online"]:
        # 锁内复核在岗态，绝不传 force=True：若并发另一会话已抢先接管（race_lost），本会话自动降级为对等席位！
        cand_takeover = await takeover_coordinator_impl(
            request,
            sid,
            target_node=caller_node,
            agent_kind=payload.agent_kind,
            provider_model=payload.provider_model,
            force=False,
            allow_model_override=False,
            auto_triggered=True,
            actor=f"auto_join:{caller_node}",
            now=now,
        )
        if cand_takeover.get("ok"):
            takeover_info = cand_takeover
            eff_name = "coordinator"
            did_takeover = True
            granted_epoch = int(cand_takeover["coordinator_epoch"])
            is_first_join = False
            eff_role = "coordinator"

    if not did_takeover:
        if explicit_custom_name:
            base_peer_name = validate_swarm_identifier(raw_name, "member name")
        else:
            ak_short = "agy" if payload.agent_kind == "antigravity" else payload.agent_kind
            base_handle = re.sub(r"[^a-z0-9_-]", "-", f"{ak_short}-{caller_node}".lower())[:20].strip("-") or "peer"
            base_peer_name = validate_swarm_identifier(base_handle, "member name")

        eff_role = "verifier" if payload.role == "coordinator" else payload.role
        eff_name = base_peer_name
        is_first_join = True

        for _attempt in range(16):
            async with db.execute(
                "SELECT name, state, node_id FROM swarm_members WHERE swarm_id = ? AND name = ?",
                (sid, base_peer_name),
            ) as cur:
                existing_mem = await cur.fetchone()

            can_rejoin_same_node = bool(
                explicit_custom_name
                and existing_mem is not None
                and str(existing_mem["state"]) != "killed"
                and str(existing_mem["node_id"]) == caller_node
            )
            if existing_mem is None:
                eff_name = base_peer_name
                is_first_join = True
                use_rejoin = False
            elif can_rejoin_same_node:
                eff_name = base_peer_name
                is_first_join = False
                use_rejoin = True
            else:
                chosen_cand: str | None = None
                for suffix in range(2, 65):
                    cand = validate_swarm_identifier(f"{base_peer_name[:20]}-{suffix}", "member name")
                    async with db.execute(
                        "SELECT 1 FROM swarm_members WHERE swarm_id = ? AND name = ?",
                        (sid, cand),
                    ) as cur2:
                        if await cur2.fetchone() is None:
                            chosen_cand = cand
                            break
                if chosen_cand is None:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "PEER_HANDLE_EXHAUSTED",
                            "message": f"群昵称前缀 {base_peer_name!r} 的可用后缀 (-2..-64) 已全部占满，请指定新的自定义群昵称",
                        },
                    )
                eff_name = chosen_cand
                is_first_join = True
                use_rejoin = False

            if eff_name == "coordinator":
                break
            try:
                await add_swarm_members_impl(
                    request,
                    sid,
                    SwarmMemberAddRequest(
                        name=eff_name,
                        node_id=caller_node,
                        role=eff_role,  # type: ignore[arg-type]
                        driver="attach",
                        agent_kind=payload.agent_kind,
                        provider_model=payload.provider_model or f"{payload.agent_kind}/interactive",
                        workspace_mode="inherit",
                        owned_paths=payload.owned_paths,
                        channels=payload.channels,
                        brief="",
                        rejoin=use_rejoin,
                        added_by=eff_name,
                    ),
                    caller_node=caller_node,
                )
                break
            except HTTPException as exc:
                err_code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
                if (
                    exc.status_code == status.HTTP_409_CONFLICT
                    and err_code in ("MEMBER_KILLED_NAME_RESERVED", "MEMBER_ALREADY_EXISTS", "MEMBER_NODE_CONFLICT")
                    and _attempt < 15
                ):
                    continue
                raise

    intro_text = payload.intro.strip()
    if intro_text:
        await append_board_message(
            db,
            bus,
            ws_manager,
            swarm_id=sid,
            channel="main",
            author=eff_name,
            text=intro_text,
            kind="post",
            now=now,
            coordinator_epoch=granted_epoch if did_takeover else None,
            require_epoch_when_taken_over=did_takeover,
        )
    elif is_first_join and payload.announce and eff_name != "coordinator":
        await append_board_message(
            db,
            bus,
            ws_manager,
            swarm_id=sid,
            channel="main",
            author="system",
            text=f"外部交互会话 @{eff_name} 已接入工作群（角色: {eff_role} · 节点: {caller_node} · 挂载模式: attach）。",
            kind="system",
            meta={"joined_member": eff_name, "node_id": caller_node, "agent_kind": payload.agent_kind},
            now=now,
        )

    detail = await get_swarm_detail_impl(db, sid, include_patches=False, message_limit=120, bus=bus)
    smart_digest = await query_visible_messages_smart(
        db,
        swarm_id=sid,
        since=0,
        channel="*",
        limit=20,
        max_bytes=DEFAULT_READ_MAX_BYTES,
        full=False,
    )
    digest_msgs: list[dict[str, Any]] = smart_digest["messages"]
    milestone_posts = [m for m in digest_msgs if _is_milestone_msg(m)][-8:]
    recent_messages = digest_msgs[-12:]
    cur_epoch = int(detail["swarm"].get("coordinator_epoch") or 1)

    return {
        "ok": True,
        "swarm_id": sid,
        "joined_as": eff_name,
        "coordinator_takeover": did_takeover,
        "coordinator_epoch": granted_epoch if did_takeover else None,
        "swarm_coordinator_epoch": cur_epoch,
        "coordinator_presence": detail.get("coordinator_presence"),
        "handover_message": takeover_info.get("handover_message") if takeover_info else None,
        "head_seq": int(detail["swarm"]["head_seq"]),
        "compact_seq": int(detail["swarm"].get("compact_seq") or 0),
        "swarm": detail["swarm"],
        "channels": detail["channels"],
        "members": detail["members"],
        "join_digest": {
            "milestone_posts": milestone_posts,
            "recent_messages": recent_messages,
            "total_messages": int(detail["swarm"]["head_seq"]),
            "compact_seq": int(detail["swarm"].get("compact_seq") or 0),
            "omitted_count": int(smart_digest["omitted_count"]),
        },
        "assignment_summary": detail.get("assignment_summary"),
        "open_board": f"{request.app.state.settings.public_url.rstrip('/')}/#swarm={sid}",
    }


@ingest_swarm_router.get("/resolve")
async def ingest_resolve_workgroup(
    request: Request,
    swarm_id: str | None = Query(default=None),
    query: str = Query(default=""),
    project: str = Query(default=""),
    repo_root: str = Query(default=""),
    _node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await resolve_workgroup_impl(
        request.app.state.db,
        swarm_id=swarm_id,
        query=query,
        project=project,
        repo_root=repo_root,
    )


@ingest_swarm_router.post("/join")
async def ingest_join_workgroup(
    payload: SwarmWorkgroupJoinRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await join_workgroup_impl(
        request,
        payload,
        caller_node=str(node_row["id"]),
    )


@ingest_swarm_router.post("/{swarm_id}/takeover")
async def ingest_takeover_swarm_coordinator(
    swarm_id: str,
    payload: SwarmCoordinatorTakeoverRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    caller_node = str(node_row["id"])
    eff_target_node = payload.node_id or ("" if payload.from_member else caller_node)
    return await takeover_coordinator_impl(
        request,
        swarm_id,
        target_node=eff_target_node,
        agent_kind=payload.agent_kind,
        provider_model=payload.provider_model,
        from_member=payload.from_member,
        force=payload.force,
        auto_triggered=False,
        reason=payload.reason,
        actor=f"node:{caller_node}",
    )


@ingest_swarm_router.get("/{swarm_id}")
async def ingest_get_swarm_detail(
    swarm_id: str,
    request: Request,
    include_patches: bool = Query(default=False),
    compact: bool = Query(default=False),
    verbose: bool = Query(default=False),
    include_retired: bool | None = Query(default=None),
    member: str | None = Query(default=None),
    member_offset: int = Query(default=0, ge=0),
    max_compact_bytes: int = Query(default=3850, ge=1024, le=262144),
    _node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await get_swarm_detail_impl(
        request.app.state.db,
        swarm_id,
        include_patches=include_patches,
        bus=get_swarm_bus(request),
        compact=compact,
        verbose=verbose,
        include_retired=include_retired,
        target_member=member,
        member_offset=member_offset,
        max_compact_bytes=max_compact_bytes,
    )


@ingest_swarm_router.patch("/{swarm_id}")
async def ingest_update_swarm(
    swarm_id: str,
    payload: SwarmUpdateRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await _update_swarm_common(
        request,
        swarm_id,
        payload,
        actor=f"node:{node_row['id']}",
        require_epoch_when_taken_over=True,
    )


async def _update_swarm_common(
    request: Request,
    swarm_id: str,
    payload: SwarmUpdateRequest,
    *,
    actor: str,
    require_epoch_when_taken_over: bool = False,
) -> dict[str, Any]:
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    ws_manager: ConnectionManager | None = getattr(request.app.state, "ws_manager", None)
    now = int(time.time())

    released: list[str] = []
    async with get_lease_lock(request):
        async with bus.write_lock:
            async with _savepoint_tx(db) as tx_db:
                srow = await _require_swarm_row(tx_db, swarm_id)
                if require_epoch_when_taken_over or payload.coordinator_epoch is not None:
                    _verify_coordinator_epoch(
                        srow,
                        "coordinator",
                        payload.coordinator_epoch,
                        require_when_taken_over=require_epoch_when_taken_over,
                    )
                next_title = payload.title.strip() if payload.title else str(srow["title"])
                next_status = payload.status or str(srow["status"])
                next_merge = payload.merge_policy or str(srow["merge_policy"])
                next_routing = payload.model_routing or str(srow["model_routing"])
                closed_at = (
                    now
                    if next_status in ("completed", "archived") and srow["closed_at"] is None
                    else srow["closed_at"]
                )
                await tx_db.execute(
                    """
                    UPDATE swarms
                    SET title = ?, status = ?, merge_policy = ?, model_routing = ?,
                        closed_at = ?, last_activity_at = ?
                    WHERE swarm_id = ?
                    """,
                    (next_title, next_status, next_merge, next_routing, closed_at, now, swarm_id),
                )
                if payload.status in ("completed", "archived"):
                    released = await release_leases_on_conn(
                        tx_db,
                        holder_prefix=f"swarm:{swarm_id}:",
                        actor=actor,
                        reason=f"swarm_{payload.status}",
                        now=now,
                        commit=False,
                    )

    detail = await get_swarm_detail_impl(db, swarm_id, include_patches=False)
    bus.notify_swarm(swarm_id)
    await _broadcast_swarm_event(
        ws_manager,
        event="swarm_status",
        swarm_id=swarm_id,
        data={"swarm": detail["swarm"], "released_leases": released},
        now=now,
    )
    return {"ok": True, "swarm": detail["swarm"], "released_leases": released}


@ingest_swarm_router.post("/{swarm_id}/channels")
async def ingest_swarm_channel_op(
    swarm_id: str,
    payload: SwarmChannelOpRequest,
    request: Request,
    _node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await channel_op_impl(
        request,
        swarm_id,
        payload,
        require_epoch_when_taken_over=True,
    )


@ingest_swarm_router.post("/{swarm_id}/members")
async def ingest_add_swarm_members(
    swarm_id: str,
    payload: SwarmMemberAddRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await add_swarm_members_impl(
        request,
        swarm_id,
        payload,
        caller_node=str(node_row["id"]),
        require_epoch_when_taken_over=True,
    )


@ingest_swarm_router.patch("/{swarm_id}/members/{member_name}")
async def ingest_update_swarm_member(
    swarm_id: str,
    member_name: str,
    payload: SwarmMemberUpdateRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    caller_node = str(node_row["id"])
    # 严格拆分守护进程任务态句柄上报与总控控制操作：
    # 1) 携带有效 running task_id 的守护进程进度上报仅校验 (task_id, swarm_id, member_name, caller_node)，不耦合总控代际；
    # 2) 其他一切通过 PATCH /members/{name} 发起的动作（model/kill/clear_block/手动更新）均视作总控操作并强制核验 coordinator_epoch。
    if (
        payload.action == "update"
        and payload.task_id
        and not payload.clear_block
        and payload.block_reason is None
        and payload.provider_model is None
        and payload.merged_commit is None
        and payload.last_seen_seq is None
        and (payload.state in (None, "spawning", "working"))
    ):
        db: aiosqlite.Connection = request.app.state.db
        async with db.execute("SELECT swarm_id, member_name FROM swarm_tasks WHERE task_id = ?", (payload.task_id,)) as cur_t:
            t_chk = await cur_t.fetchone()
        if t_chk is None or str(t_chk["swarm_id"]) != swarm_id or str(t_chk["member_name"]) != member_name:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Task/member mismatch for daemon update")
        return await apply_daemon_task_progress_impl(
            request,
            task_id=payload.task_id,
            caller_node=caller_node,
            state=payload.state or "working",
            driver=payload.driver,
            driver_session_id=payload.driver_session_id,
            worktree_path=payload.worktree_path,
            branch_name=payload.branch_name,
            head_commit=payload.head_commit,
        )

    eff_actor = payload.actor.strip() or "coordinator"
    return await update_or_control_member_impl(
        request,
        swarm_id,
        member_name,
        payload,
        actor=eff_actor,
        require_epoch_when_taken_over=True,
    )


@ingest_swarm_router.post("/{swarm_id}/members/{member_name}/action")
async def ingest_trigger_member_action(
    swarm_id: str,
    member_name: str,
    payload: SwarmMemberActionRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await trigger_member_control_action_impl(
        request,
        swarm_id,
        member_name,
        payload,
        actor="coordinator",
        require_epoch_when_taken_over=True,
    )


@ingest_swarm_router.post("/{swarm_id}/members/{member_name}/artifact")
async def ingest_push_member_artifact(
    swarm_id: str,
    member_name: str,
    payload: SwarmArtifactPushRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await push_member_artifact_impl(
        request,
        swarm_id,
        member_name,
        payload,
        caller_node=str(node_row["id"]),
    )


@ingest_swarm_router.post("/{swarm_id}/messages")
async def ingest_post_swarm_message(
    swarm_id: str,
    payload: SwarmPostRequest,
    request: Request,
    _node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    msg = await append_board_message(
        request.app.state.db,
        get_swarm_bus(request),
        getattr(request.app.state, "ws_manager", None),
        swarm_id=swarm_id,
        channel=payload.channel,
        author=payload.author,
        text=payload.text,
        kind=payload.kind,
        meta=payload.meta,
        lease_lock=get_lease_lock(request),
        coordinator_epoch=payload.coordinator_epoch,
        require_epoch_when_taken_over=True,
        task_id=payload.task_id,
    )
    out: dict[str, Any] = {"ok": True, "message": msg}
    if payload.author == "coordinator":
        srow = await _require_swarm_row(request.app.state.db, swarm_id)
        out.update(
            _build_compaction_advisory(
                int(srow["head_seq"]),
                int(dict(srow).get("compact_seq") or 0),
            )
        )
    return out


async def compact_swarm_board_impl(
    request: Request,
    swarm_id: str,
    payload: SwarmCompactRequest,
    *,
    default_author: str = "coordinator",
    require_epoch_when_taken_over: bool = False,
) -> dict[str, Any]:
    """发布 `[epoch]` 阶段归档基线总结帖并推进 `swarms.compact_seq` 水位线，切断长 Loop 陈旧上下文堆积。"""
    db: aiosqlite.Connection = request.app.state.db
    raw_summary = payload.summary.strip()
    eff_text = raw_summary if "[epoch]" in raw_summary.lower() else f"[epoch] {raw_summary}"
    eff_author = payload.author.strip() or default_author
    msg = await append_board_message(
        db,
        get_swarm_bus(request),
        getattr(request.app.state, "ws_manager", None),
        swarm_id=swarm_id,
        channel=payload.channel,
        author=eff_author,
        text=eff_text,
        kind="epoch",
        meta={"compacted": True},
        lease_lock=get_lease_lock(request),
        coordinator_epoch=payload.coordinator_epoch,
        require_epoch_when_taken_over=require_epoch_when_taken_over,
    )
    new_seq = int(msg["seq"])
    return {
        "ok": True,
        "swarm_id": swarm_id,
        "compact_seq": new_seq,
        "message": msg,
    }


@ingest_swarm_router.post("/{swarm_id}/compact")
async def ingest_compact_swarm_board(
    swarm_id: str,
    payload: SwarmCompactRequest,
    request: Request,
    _node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await compact_swarm_board_impl(
        request,
        swarm_id,
        payload,
        default_author="coordinator",
        require_epoch_when_taken_over=True,
    )


@ingest_swarm_router.get("/{swarm_id}/messages")
async def ingest_read_swarm_messages(
    swarm_id: str,
    request: Request,
    since: int = Query(default=0, ge=0),
    seq: int | None = Query(default=None, ge=1),
    pin_seq: int | None = Query(default=None, ge=1),
    channel: str | None = Query(default=None),
    member_name: str | None = Query(default=None),
    coordinator_epoch: int | None = Query(default=None, ge=1),
    limit: int = Query(default=80, ge=1, le=500),
    max_bytes: int = Query(default=DEFAULT_READ_MAX_BYTES, ge=1024, le=524288),
    full: bool = Query(default=False),
    advance_cursor: bool = Query(default=True),
    mode: str = Query(default="auto"),
    _node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    db: aiosqlite.Connection = request.app.state.db
    prot_seqs = {int(pin_seq)} if pin_seq is not None else None
    smart = await query_visible_messages_smart(
        db,
        swarm_id=swarm_id,
        since=since,
        seq=seq,
        channel=channel,
        member_name=member_name,
        mentions_only=False,
        limit=limit,
        max_bytes=None if full else max_bytes,
        full=full,
        protected_seqs=prot_seqs,
        mode=mode,
    )
    messages = smart["messages"]
    if advance_cursor and seq is None and member_name and messages:
        highest = max(m["seq"] for m in messages)
        bus = get_swarm_bus(request)
        async with bus.write_lock:
            allow_cursor_update = True
            clear_pending = False
            if member_name == "coordinator":
                srow = await _require_swarm_row(db, swarm_id)
                cur_ep = int(dict(srow).get("coordinator_epoch") or 1)
                if coordinator_epoch is not None:
                    allow_cursor_update = int(coordinator_epoch) == cur_ep
                    clear_pending = allow_cursor_update
                else:
                    allow_cursor_update = cur_ep == 1
            else:
                async with db.execute(
                    "SELECT driver FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (swarm_id, member_name),
                ) as cur_md:
                    md_row = await cur_md.fetchone()
                if md_row is not None and str(md_row["driver"] or "") in ("paseo", "cli", "agy_ls"):
                    # 受管后台 Worker 游标严格仅由守护进程任务成功回执推进，禁止任何直接/临时读板提前吞掉派单
                    allow_cursor_update = False
            if allow_cursor_update:
                await db.execute(
                    """
                    UPDATE swarm_members
                    SET last_seen_seq = MAX(last_seen_seq, ?),
                        heartbeat_at = ?,
                        added_by = CASE
                            WHEN ? AND name = 'coordinator' AND added_by LIKE 'pending_takeover:%'
                            THEN 'claimed_by:' || SUBSTR(added_by, 18)
                            ELSE added_by
                        END
                    WHERE swarm_id = ? AND name = ?
                    """,
                    (highest, int(time.time()), 1 if clear_pending else 0, swarm_id, member_name),
                )
                await db.commit()
    get_reply = {
        "swarm_id": swarm_id,
        "head": smart["head_seq"],
        "compact_seq": smart["compact_seq"],
        "omitted_count": smart["omitted_count"],
        "budget_truncated_count": smart["budget_truncated_count"],
        "messages": messages,
    }
    if not full and max_bytes is not None and int(max_bytes) > 0:
        target_get_b = int(max_bytes)
        if _utf8_compact_json_bytes(get_reply) > target_get_b and messages:
            exact_get_env = _utf8_compact_json_bytes({**get_reply, "messages": []})
            tight_msgs, extra_trunc = apply_message_byte_budget(
                messages,
                max_bytes=max(260, target_get_b - exact_get_env + 220),
                compact_seq=int(smart["compact_seq"]),
                viewer_member=member_name,
            )
            get_reply["messages"] = tight_msgs
            get_reply["budget_truncated_count"] = int(get_reply["budget_truncated_count"]) + extra_trunc
    return get_reply


@ingest_swarm_router.post("/{swarm_id}/wait")
async def ingest_wait_swarm_board(
    swarm_id: str,
    payload: SwarmWaitRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    """零 Token 阻塞挂起（最长 25s 单段，兼容 Nginx 60s 超时）：一有命中新帖立即唤醒返回，全程在短临界区内复核代际防脑裂。"""
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    ws_manager: ConnectionManager | None = getattr(request.app.state, "ws_manager", None)
    caller_node = str(node_row["id"])
    now = int(time.time())

    def _is_coord_superseded(cur_ep: int) -> bool:
        if payload.member_name != "coordinator":
            return False
        if payload.coordinator_epoch is not None:
            return int(payload.coordinator_epoch) != cur_ep
        return cur_ep >= 2

    def _superseded_reply(cur_ep: int, cur_head: int, provided_ep: int | None = None) -> dict[str, Any]:
        return {
            "woke": False,
            "coordinator_superseded": True,
            "provided_epoch": payload.coordinator_epoch if provided_ep is None else provided_ep,
            "current_epoch": cur_ep,
            "swarm_id": swarm_id,
            "head": cur_head,
            "trigger_messages": [],
            "messages": [],
        }

    async def _try_claim_promoted_peer_in_lock(
        peer_row: aiosqlite.Row | None,
        cur_srow: aiosqlite.Row,
        claim_ts: int,
    ) -> dict[str, Any] | None:
        if peer_row is None or str(peer_row["state"]) != "killed":
            return None
        p_added = str(peer_row["added_by"] or "")
        if not (p_added.startswith("promoted_to_coordinator:") or p_added.startswith("promoted_claimed:")):
            return None
        prom_ep = int(p_added.split(":", 1)[1])
        cur_ep = int(dict(cur_srow).get("coordinator_epoch") or 1)
        cur_head = int(cur_srow["head_seq"])
        if prom_ep != cur_ep or str(peer_row["node_id"]) != caller_node:
            return {
                "woke": False,
                "promoted_to_coordinator": False,
                "coordinator_superseded": True,
                "provided_epoch": prom_ep,
                "current_epoch": cur_ep,
                "swarm_id": swarm_id,
                "head": cur_head,
                "trigger_messages": [],
                "messages": [],
            }
        async with db.execute(
            "SELECT added_by, node_id FROM swarm_members WHERE swarm_id = ? AND name = 'coordinator'",
            (swarm_id,),
        ) as cur_c:
            c_row = await cur_c.fetchone()
        c_added = str(c_row["added_by"] or "") if c_row is not None else ""
        valid_c_tags = (
            f"pending_takeover:{payload.member_name}:{cur_ep}",
            f"claimed_by:{payload.member_name}:{cur_ep}",
        )
        if c_row is None or c_added not in valid_c_tags or str(c_row["node_id"]) != caller_node:
            return {
                "woke": False,
                "promoted_to_coordinator": False,
                "coordinator_superseded": True,
                "provided_epoch": prom_ep,
                "current_epoch": cur_ep,
                "swarm_id": swarm_id,
                "head": cur_head,
                "trigger_messages": [],
                "messages": [],
            }
        if c_added.startswith("pending_takeover:") or p_added.startswith("promoted_to_coordinator:"):
            await _execute_promoted_claim_tx(
                db,
                swarm_id=swarm_id,
                peer_name=payload.member_name,
                epoch=cur_ep,
                now=claim_ts,
            )
        return {
            "woke": True,
            "promoted_to_coordinator": True,
            "previous_member": payload.member_name,
            "new_member": "coordinator",
            "coordinator_epoch": prom_ep,
            "swarm_id": swarm_id,
            "head": cur_head,
            "trigger_seqs": [],
            "trigger_messages": [],
            "messages": [],
        }

    # 1. 统一锁序 lease_lock -> bus.write_lock 内原子复核代际、续租并切换状态至 waiting（杜绝过期会话在退位前越权续租或改写心跳）
    broadcast_waiting_member: dict[str, Any] | None = None
    async with get_lease_lock(request):
        async with bus.write_lock:
            now = int(time.time())
            init_srow = await _require_swarm_row(db, swarm_id)
            init_epoch = int(dict(init_srow).get("coordinator_epoch") or 1)
            if _is_coord_superseded(init_epoch):
                return _superseded_reply(init_epoch, int(init_srow["head_seq"]))

            async with db.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                (swarm_id, payload.member_name),
            ) as cur:
                mrow = await cur.fetchone()
            prom_reply = await _try_claim_promoted_peer_in_lock(mrow, init_srow, now)
            if prom_reply is not None:
                return prom_reply
            is_managed_wait_target = bool(
                mrow is not None
                and payload.member_name != "coordinator"
                and str(mrow["driver"] or "") in ("paseo", "cli", "agy_ls")
            )
            if mrow is not None and not is_managed_wait_target and str(mrow["state"]) not in ("killed", "blocked"):
                prev_state = str(mrow["state"])
                prev_added = str(mrow["added_by"] or "")
                await db.execute(
                    """
                    UPDATE swarm_members
                    SET state = 'waiting', heartbeat_at = ?, updated_at = ?,
                        last_seen_seq = MAX(last_seen_seq, ?),
                        added_by = CASE
                            WHEN name = 'coordinator' AND added_by LIKE 'pending_takeover:%'
                            THEN 'claimed_by:' || SUBSTR(added_by, 18)
                            ELSE added_by
                        END
                    WHERE swarm_id = ? AND name = ?
                    """,
                    (now, now, payload.since, swarm_id, payload.member_name),
                )
                await db.execute(
                    """
                    UPDATE resource_leases
                    SET heartbeat_at = ?, expires_at = ? + ttl_sec
                    WHERE holder = ? AND status = 'active' AND expires_at > ?
                    """,
                    (now, now, f"swarm:{swarm_id}:{payload.member_name}", now),
                )
                await db.commit()
                if prev_state != "waiting" or prev_added.startswith("pending_takeover:"):
                    async with db.execute(
                        "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                        (swarm_id, payload.member_name),
                    ) as cur_u:
                        u = await cur_u.fetchone()
                    if u is not None:
                        broadcast_waiting_member = _serialize_member_row(u, include_patch=False)

    if broadcast_waiting_member is not None:
        await _broadcast_swarm_event(
            ws_manager,
            event="member_state",
            swarm_id=swarm_id,
            data={"member": broadcast_waiting_member},
            now=now,
        )

    wait_epoch = init_epoch if payload.member_name == "coordinator" else 0
    deadline = time.monotonic() + min(max(float(payload.timeout_sec), 0.0), 25.0)
    bus.enter_wait(swarm_id, payload.member_name, wait_epoch)
    try:
        while True:
            ev = bus.get_swarm_event(swarm_id)
            if payload.member_name == "coordinator":
                cur_srow = await _require_swarm_row(db, swarm_id)
                cur_ep = int(dict(cur_srow).get("coordinator_epoch") or 1)
                if _is_coord_superseded(cur_ep):
                    return _superseded_reply(cur_ep, int(cur_srow["head_seq"]))
            else:
                async with bus.write_lock:
                    async with db.execute(
                        "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                        (swarm_id, payload.member_name),
                    ) as cur_pm:
                        pm_row = await cur_pm.fetchone()
                    cur_srow_p = await _require_swarm_row(db, swarm_id)
                    prom_loop_reply = await _try_claim_promoted_peer_in_lock(pm_row, cur_srow_p, int(time.time()))
                if prom_loop_reply is not None:
                    return prom_loop_reply

            head_seq, matched = await query_visible_messages(
                db,
                swarm_id=swarm_id,
                since=payload.since,
                channel=payload.channel,
                member_name=payload.member_name,
                mentions_only=payload.mentions_only,
                limit=200,
            )
            if matched:
                wake_ts = int(time.time())
                eff_matched = list(matched)
                if not payload.full:
                    stall_trig_seqs = [
                        int(m["seq"]) for m in eff_matched if _is_monitor_stall_msg(m)
                    ]
                    if len(stall_trig_seqs) > 1:
                        latest_st = stall_trig_seqs[-1]
                        eff_matched = [
                            m
                            for m in eff_matched
                            if not (_is_monitor_stall_msg(m) and int(m["seq"]) != latest_st)
                        ]
                trigger_seqs = [int(m["seq"]) for m in eff_matched]
                smart_vis = await query_visible_messages_smart(
                    db,
                    swarm_id=swarm_id,
                    since=payload.since,
                    channel=payload.channel,
                    member_name=payload.member_name,
                    mentions_only=False,
                    limit=80,
                    max_bytes=None if payload.full else payload.max_bytes,
                    full=payload.full,
                    protected_seqs=set(trigger_seqs),
                )
                all_visible = smart_vis["messages"]
                vis_seq_set = {int(m["seq"]) for m in all_visible}
                coalesced_owner_by_seq: dict[int, int] = {}
                for vm in all_visible:
                    v_owner = int(vm["seq"])
                    for cs_item in (vm.get("coalesced_seqs") or []):
                        coalesced_owner_by_seq[int(cs_item)] = v_owner

                slim_triggers: list[dict[str, Any]] = []
                for tm in eff_matched:
                    tcopy = dict(tm)
                    t_seq = int(tcopy["seq"])
                    t_body = str(tcopy.get("body") or "")
                    t_body_b = len(t_body.encode("utf-8", errors="replace"))
                    if not payload.full:
                        in_vis = t_seq in vis_seq_set
                        in_coal = t_seq in coalesced_owner_by_seq
                        if in_vis or in_coal:
                            if _utf8_compact_json_bytes(tcopy.get("meta") or {}) > 2:
                                tcopy["meta"] = {}
                                tcopy["deduped_in_messages"] = True
                            if len(tcopy.get("refs") or []) > 6:
                                tcopy["refs"] = list(tcopy.get("refs") or [])[:6]
                            if len(tcopy.get("mentions") or []) > 4:
                                raw_m_list = [str(x) for x in (tcopy.get("mentions") or []) if str(x)]
                                if payload.member_name and payload.member_name in raw_m_list:
                                    tcopy["mentions"] = [
                                        payload.member_name,
                                        *[x for x in raw_m_list if x != payload.member_name][:3],
                                    ]
                                else:
                                    tcopy["mentions"] = raw_m_list[:4]
                                tcopy["deduped_in_messages"] = True
                        if t_body_b > 72:
                            if in_vis:
                                tcopy["body"] = f"{t_body[:24].rstrip()}… [详见 messages #{t_seq}]"
                                tcopy["deduped_in_messages"] = True
                            elif in_coal:
                                tcopy["body"] = (
                                    f"{t_body[:24].rstrip()}… [已索引于 messages #{coalesced_owner_by_seq[t_seq]} "
                                    f"-> read_board(seq={t_seq},full=true)]"
                                )
                                tcopy["deduped_in_messages"] = True
                    slim_triggers.append(tcopy)

                if not payload.full and payload.max_bytes and int(payload.max_bytes) > 0:
                    total_wait_budget = int(payload.max_bytes)
                    trig_cap = min(max(240, total_wait_budget // 4), 4096)
                    slim_triggers, _ = apply_message_byte_budget(
                        slim_triggers,
                        max_bytes=trig_cap + 220,
                        compact_seq=int(smart_vis["compact_seq"]),
                        tail_keep=2,
                        viewer_member=payload.member_name,
                    )
                    fixed_overhead = (
                        _utf8_compact_json_bytes(slim_triggers)
                        + _utf8_compact_json_bytes(trigger_seqs)
                        + 420
                    )
                    rem_for_msgs = max(260, total_wait_budget - fixed_overhead + 220)
                    all_visible, _ = apply_message_byte_budget(
                        all_visible,
                        max_bytes=rem_for_msgs,
                        compact_seq=int(smart_vis["compact_seq"]),
                        protected_seqs=set(trigger_seqs),
                        viewer_member=payload.member_name,
                    )

                highest = max(m["seq"] for m in all_visible) if all_visible else head_seq
                broadcast_woke_member: dict[str, Any] | None = None
                # 2. 唤醒落盘前在短临界区内二次复核代际：若查询期间发生移交，绝不把新总控 waiting 误改为 working！
                async with bus.write_lock:
                    wake_ts = int(time.time())
                    cur_srow2 = await _require_swarm_row(db, swarm_id)
                    cur_ep2 = int(dict(cur_srow2).get("coordinator_epoch") or 1)
                    if _is_coord_superseded(cur_ep2):
                        return _superseded_reply(cur_ep2, int(cur_srow2["head_seq"]))
                    async with db.execute(
                        "SELECT driver FROM swarm_members WHERE swarm_id = ? AND name = ?",
                        (swarm_id, payload.member_name),
                    ) as cur_mw:
                        mw_row = await cur_mw.fetchone()
                    managed_on_wake = bool(
                        mw_row is not None
                        and payload.member_name != "coordinator"
                        and str(mw_row["driver"] or "") in ("paseo", "cli", "agy_ls")
                    )
                    if mw_row is not None and not managed_on_wake:
                        await db.execute(
                            """
                            UPDATE swarm_members
                            SET state = CASE WHEN state = 'waiting' THEN 'working' ELSE state END,
                                last_seen_seq = MAX(last_seen_seq, ?),
                                heartbeat_at = ?,
                                updated_at = ?
                            WHERE swarm_id = ? AND name = ?
                            """,
                            (highest, wake_ts, wake_ts, swarm_id, payload.member_name),
                        )
                        await db.commit()
                        async with db.execute(
                            "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                            (swarm_id, payload.member_name),
                        ) as cur_u2:
                            u2 = await cur_u2.fetchone()
                        if u2 is not None:
                            broadcast_woke_member = _serialize_member_row(u2, include_patch=False)

                if broadcast_woke_member is not None:
                    await _broadcast_swarm_event(
                        ws_manager,
                        event="member_state",
                        swarm_id=swarm_id,
                        data={"member": broadcast_woke_member},
                        now=wake_ts,
                    )
                woke_reply: dict[str, Any] = {
                    "woke": True,
                    "swarm_id": swarm_id,
                    "head": head_seq,
                    "compact_seq": smart_vis["compact_seq"],
                    "omitted_count": smart_vis["omitted_count"],
                    "trigger_seqs": trigger_seqs,
                    "trigger_messages": slim_triggers,
                    "messages": all_visible,
                }
                if payload.member_name == "coordinator":
                    woke_reply.update(
                        _build_compaction_advisory(head_seq, int(smart_vis["compact_seq"]))
                    )
                if not payload.full and payload.max_bytes and int(payload.max_bytes) > 0:
                    target_w_b = int(payload.max_bytes)
                    if _utf8_compact_json_bytes(woke_reply) > target_w_b:
                        if target_w_b < 2048:
                            for adv_k in ("compaction_recommended", "uncompacted_span", "compaction_hint"):
                                woke_reply.pop(adv_k, None)
                        if _utf8_compact_json_bytes(woke_reply) > target_w_b and len(woke_reply["trigger_seqs"]) > 16:
                            woke_reply["trigger_count"] = len(woke_reply["trigger_seqs"])
                            woke_reply["trigger_seqs"] = woke_reply["trigger_seqs"][-12:]
                        if _utf8_compact_json_bytes(woke_reply) > target_w_b and woke_reply["trigger_messages"]:
                            last_tm = dict(woke_reply["trigger_messages"][-1])
                            last_tseq = int(last_tm["seq"])
                            woke_reply["trigger_messages"] = [
                                {
                                    "swarm_id": last_tm.get("swarm_id"),
                                    "seq": last_tseq,
                                    "channel": last_tm.get("channel", "main"),
                                    "author": last_tm.get("author", "system"),
                                    "kind": last_tm.get("kind", "post"),
                                    "tag": last_tm.get("tag"),
                                    "mentions": list(last_tm.get("mentions") or [])[:2],
                                    "refs": [],
                                    "body": f"[#{last_tseq} -> messages]",
                                    "deduped_in_messages": True,
                                    "truncated": True,
                                    "meta": {},
                                    "created_at": last_tm.get("created_at", 0),
                                }
                            ]
                        if _utf8_compact_json_bytes(woke_reply) > target_w_b and woke_reply["messages"]:
                            env_no_msgs = _utf8_compact_json_bytes({**woke_reply, "messages": []})
                            rem_m = target_w_b - env_no_msgs
                            if rem_m < 280 and woke_reply["trigger_messages"]:
                                woke_reply["trigger_messages"] = []
                                env_no_msgs = _utf8_compact_json_bytes({**woke_reply, "messages": []})
                                rem_m = target_w_b - env_no_msgs
                            tight_vis, _ = apply_message_byte_budget(
                                woke_reply["messages"],
                                max_bytes=max(260, rem_m + 220),
                                compact_seq=int(smart_vis["compact_seq"]),
                                protected_seqs=set(woke_reply["trigger_seqs"]),
                                viewer_member=payload.member_name,
                            )
                            woke_reply["messages"] = tight_vis
                        if _utf8_compact_json_bytes(woke_reply) > target_w_b and woke_reply["trigger_messages"]:
                            woke_reply["trigger_messages"] = []
                return woke_reply

            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                if payload.member_name == "coordinator":
                    end_srow = await _require_swarm_row(db, swarm_id)
                    end_ep = int(dict(end_srow).get("coordinator_epoch") or 1)
                    if _is_coord_superseded(end_ep):
                        return _superseded_reply(end_ep, int(end_srow["head_seq"]))
                return {
                    "woke": False,
                    "swarm_id": swarm_id,
                    "head": head_seq,
                    "trigger_messages": [],
                    "messages": [],
                }
            try:
                await asyncio.wait_for(ev.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                if payload.member_name == "coordinator":
                    end_srow2 = await _require_swarm_row(db, swarm_id)
                    end_ep2 = int(dict(end_srow2).get("coordinator_epoch") or 1)
                    if _is_coord_superseded(end_ep2):
                        return _superseded_reply(end_ep2, int(end_srow2["head_seq"]))
                head_seq, _ = await query_visible_messages(
                    db,
                    swarm_id=swarm_id,
                    since=payload.since,
                    channel=payload.channel,
                    member_name=payload.member_name,
                    mentions_only=payload.mentions_only,
                    limit=1,
                )
                return {
                    "woke": False,
                    "swarm_id": swarm_id,
                    "head": head_seq,
                    "trigger_messages": [],
                    "messages": [],
                }
    finally:
        bus.leave_wait(swarm_id, payload.member_name, wait_epoch)


@ingest_swarm_router.post("/daemon/poll")
async def ingest_swarm_daemon_poll(
    payload: SwarmDaemonPollRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    """节点用户态 matrix-swarmd 心跳、租约续期、模型目录同步与 <=25s 任务认领长轮询。"""
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    caller_node = str(node_row["id"])
    now = int(time.time())

    # 记录守护进程在线心跳、Paseo 就绪态、模型目录与活跃成员续租（统一按 lease_lock -> bus.write_lock 串行化共享连接写事务）
    lease_lock = get_lease_lock(request)
    async with lease_lock:
        async with bus.write_lock:
            now = int(time.time())
            prev_hb = None
            if payload.local_repos is None or payload.paseo_ready is None:
                async with db.execute(
                    "SELECT paseo_ready, local_repos_json, version FROM swarm_daemon_heartbeats WHERE node_id = ?",
                    (caller_node,),
                ) as cur:
                    prev_hb = await cur.fetchone()
            eff_paseo_ready = (
                int(bool(payload.paseo_ready))
                if payload.paseo_ready is not None
                else (int(prev_hb["paseo_ready"]) if prev_hb else 0)
            )
            eff_repos_json = (
                json.dumps([str(p).rstrip("/") for p in payload.local_repos[:120]], ensure_ascii=False)
                if payload.local_repos is not None
                else (str(prev_hb["local_repos_json"]) if prev_hb else "[]")
            )
            eff_ver = payload.daemon_version.strip() or (str(prev_hb["version"]) if prev_hb else "")
            await db.execute(
                """
                INSERT INTO swarm_daemon_heartbeats (node_id, last_poll_at, paseo_ready, local_repos_json, version)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    last_poll_at = excluded.last_poll_at,
                    paseo_ready = excluded.paseo_ready,
                    local_repos_json = excluded.local_repos_json,
                    version = excluded.version
                """,
                (caller_node, now, eff_paseo_ready, eff_repos_json, eff_ver),
            )
            await db.commit()

            if payload.catalog is not None:
                await sync_node_model_catalog(
                    db,
                    node_id=caller_node,
                    items=payload.catalog,
                    replace_all=True,
                    now=now,
                )

            # 刷新本机活跃托管成员的心跳并原子续期其关联租约（严格校验当前有效 task_id，旧代残留线程绝不误续新任务）
            for item in payload.active_members:
                sid = str(item.get("swarm_id") or "").strip()
                mname = str(item.get("member_name") or "").strip()
                hb_tid = str(item.get("task_id") or "").strip()
                if not sid or not mname:
                    continue
                async with db.execute(
                    "SELECT active_task_id, task_epoch, state, driver FROM swarm_members WHERE swarm_id = ? AND name = ? AND node_id = ?",
                    (sid, mname, caller_node),
                ) as cur_hb_m:
                    hb_m_row = await cur_hb_m.fetchone()
                if hb_m_row is None:
                    continue
                cur_act_hb = hb_m_row["active_task_id"]
                cur_ep_hb = int(dict(hb_m_row).get("task_epoch") or 0)
                cur_st_hb = str(hb_m_row["state"] or "")
                # 受管席位心跳必须显式携带匹配当前 active_task_id 的 task_id；已停止/已退役、active_task_id 为空或省略 task_id 一律拒绝续期
                if cur_st_hb in ("killed", "stopped") or cur_act_hb is None:
                    continue
                eff_check_tid = str(cur_act_hb)
                if not hb_tid or hb_tid != eff_check_tid:
                    continue
                async with db.execute(
                    """
                    SELECT action, status, expires_at, task_seq FROM swarm_tasks
                    WHERE task_id = ? AND swarm_id = ? AND member_name = ? AND target_node = ?
                    """,
                    (eff_check_tid, sid, mname, caller_node),
                ) as cur_ht:
                    ht_row = await cur_ht.fetchone()
                if ht_row is None:
                    continue
                ht_act = str(ht_row["action"] or "")
                ht_st = str(ht_row["status"] or "")
                ht_exp = int(ht_row["expires_at"] or 0)
                ht_seq = int(dict(ht_row).get("task_seq") or 0)
                if ht_exp <= now:
                    if ht_st in ("queued", "running"):
                        await db.execute(
                            "UPDATE swarm_tasks SET status = 'expired', finished_at = COALESCE(finished_at, ?) WHERE task_id = ?",
                            (now, eff_check_tid),
                        )
                    continue
                if ht_st != "running" or ht_act not in ("spawn_worker", "wake_worker", "switch_model"):
                    continue
                if ht_seq > 0 and ht_seq < cur_ep_hb:
                    continue
                if hb_tid:
                    await db.execute(
                        """
                        UPDATE swarm_tasks
                        SET expires_at = MAX(expires_at, ?)
                        WHERE task_id = ? AND status = 'running' AND expires_at > ?
                        """,
                        (now + DEFAULT_TASK_TTL_SEC, hb_tid, now),
                    )

                await db.execute(
                    "UPDATE swarm_members SET heartbeat_at = ? WHERE swarm_id = ? AND name = ? AND node_id = ?",
                    (now, sid, mname, caller_node),
                )
                await db.execute(
                    """
                    UPDATE resource_leases
                    SET heartbeat_at = ?, expires_at = ? + ttl_sec
                    WHERE holder = ? AND status = 'active' AND expires_at > ?
                    """,
                    (now, now, f"swarm:{sid}:{mname}", now),
                )
            if payload.active_members or db.in_transaction:
                await db.commit()

    deadline = time.monotonic() + min(max(float(payload.timeout_sec), 0.0), 25.0)
    while True:
        ev = bus.get_node_event(caller_node)
        async with bus.write_lock:
            claim_ts = int(time.time())
            # 认领前仅在确实存在与当前 active_task_id 不一致的陈旧受围栏 queued 任务时执行退役并立即提交，绝不遗留未提交写事务
            cur_exp_stale = await db.execute(
                """
                UPDATE swarm_tasks
                SET status = 'expired',
                    finished_at = COALESCE(finished_at, ?),
                    result_json = COALESCE(result_json, '{"superseded":true}')
                WHERE target_node = ? AND status = 'queued'
                  AND action IN ('spawn_worker', 'wake_worker', 'switch_model', 'stop_worker', 'kill_worker')
                  AND COALESCE(task_id, '') != COALESCE(
                      (SELECT active_task_id FROM swarm_members m
                       WHERE m.swarm_id = swarm_tasks.swarm_id AND m.name = swarm_tasks.member_name),
                      ''
                  )
                """,
                (claim_ts, caller_node),
            )
            retired_stale_cnt = int(cur_exp_stale.rowcount or 0)
            async with db.execute(
                """
                SELECT * FROM swarm_tasks
                WHERE target_node = ? AND status = 'queued' AND expires_at > ?
                  AND (
                      action NOT IN ('spawn_worker', 'wake_worker', 'switch_model', 'stop_worker', 'kill_worker')
                      OR task_id = (
                          SELECT active_task_id FROM swarm_members m
                          WHERE m.swarm_id = swarm_tasks.swarm_id AND m.name = swarm_tasks.member_name
                      )
                  )
                ORDER BY created_at ASC
                LIMIT 10
                """,
                (caller_node, claim_ts),
            ) as cur:
                queued_rows = await cur.fetchall()

            claimed: list[dict[str, Any]] = []
            for r in queued_rows:
                tid = str(r["task_id"])
                new_exp = max(int(r["expires_at"]), claim_ts + DEFAULT_TASK_TTL_SEC)
                await db.execute(
                    "UPDATE swarm_tasks SET status = 'running', started_at = ?, expires_at = ? WHERE task_id = ?",
                    (claim_ts, new_exp, tid),
                )
                d = _serialize_task_row(r)
                d["status"] = "running"
                d["started_at"] = claim_ts
                d["expires_at"] = new_exp
                claimed.append(d)
            if claimed or retired_stale_cnt > 0 or db.in_transaction:
                await db.commit()

        if bus.pop_quota_refresh(caller_node):
            return {
                "ok": True,
                "node_id": caller_node,
                "server_time": claim_ts,
                "tasks": claimed,
                "refresh_quotas": True,
            }

        if claimed:
            return {"ok": True, "node_id": caller_node, "server_time": claim_ts, "tasks": claimed}

        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return {
                "ok": True,
                "node_id": caller_node,
                "server_time": claim_ts,
                "tasks": [],
                "refresh_quotas": bus.pop_quota_refresh(caller_node),
            }
        try:
            await asyncio.wait_for(ev.wait(), timeout=remaining)
        except asyncio.TimeoutError:
            return {
                "ok": True,
                "node_id": caller_node,
                "server_time": int(time.time()),
                "tasks": [],
                "refresh_quotas": bus.pop_quota_refresh(caller_node),
            }


@ingest_swarm_router.post("/daemon/tasks/{task_id}/progress")
async def ingest_report_swarm_task_progress(
    task_id: str,
    payload: SwarmTaskProgressRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    """守护进程专用任务运行态与会话句柄上报接口（核验 running 任务及所属节点，不受总控移交代际影响）。"""
    return await apply_daemon_task_progress_impl(
        request,
        task_id=task_id,
        caller_node=str(node_row["id"]),
        state=payload.state,
        driver=payload.driver,
        driver_session_id=payload.driver_session_id,
        worktree_path=payload.worktree_path,
        branch_name=payload.branch_name,
        head_commit=payload.head_commit,
    )


@ingest_swarm_router.post("/daemon/tasks/{task_id}/result")
async def ingest_report_swarm_task_result(
    task_id: str,
    payload: SwarmTaskResultRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    db: aiosqlite.Connection = request.app.state.db
    bus = get_swarm_bus(request)
    ws_manager: ConnectionManager | None = getattr(request.app.state, "ws_manager", None)
    caller_node = str(node_row["id"])
    now = int(time.time())

    is_cwd_invalid_payload = bool(payload.data.get("cwd_invalid"))
    raw_invalid_wt_payload = str(payload.worktree_path or "").strip() if is_cwd_invalid_payload else ""
    safe_payload_wt = None if is_cwd_invalid_payload else payload.worktree_path
    safe_payload_br = None if is_cwd_invalid_payload else payload.branch_name

    result_obj = {
        "message": payload.message,
        "merged_commit": payload.merged_commit,
        "head_commit": payload.head_commit,
        "driver": payload.driver,
        "driver_session_id": payload.driver_session_id,
        "worktree_path": safe_payload_wt,
        "branch_name": safe_payload_br,
        **payload.data,
    }
    if is_cwd_invalid_payload:
        result_obj["worktree_path"] = None
        result_obj["branch_name"] = None
        if raw_invalid_wt_payload:
            result_obj["invalid_worktree_path"] = raw_invalid_wt_payload

    expired_on_report = False
    idempotent_replay_status: str | None = None
    superseded_member_update = False
    catchup_notify_node: str | None = None
    sid = ""
    mname = ""
    t_action = ""
    task_params_dict: dict[str, Any] = {}

    async with bus.write_lock:
        async with _isolated_tx_conn(db) as tx_db:
            now = int(time.time())
            async with tx_db.execute("SELECT * FROM swarm_tasks WHERE task_id = ?", (task_id,)) as cur:
                trow = await cur.fetchone()
            if trow is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Swarm task not found")
            if str(trow["target_node"]) != caller_node:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Node mismatch for task")

            cur_status = str(trow["status"] or "")
            if cur_status in ("succeeded", "failed"):
                if cur_status == payload.status:
                    idempotent_replay_status = cur_status
                else:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "TASK_ALREADY_FINALIZED",
                            "message": f"Swarm task {task_id} already finalized as {cur_status}",
                        },
                    )
            elif cur_status == "expired" or int(trow["expires_at"]) <= now:
                if cur_status in ("queued", "running"):
                    await tx_db.execute(
                        "UPDATE swarm_tasks SET status = 'expired', finished_at = COALESCE(finished_at, ?) WHERE task_id = ?",
                        (now, task_id),
                    )
                expired_on_report = True
            elif cur_status != "running":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "TASK_NOT_RUNNING",
                        "message": f"Swarm task {task_id} is {cur_status}, expected running",
                    },
                )
            else:
                sid = str(trow["swarm_id"])
                mname = str(trow["member_name"])
                t_action = str(trow["action"])
                t_seq = int(dict(trow).get("task_seq") or 0)
                task_params_dict = _safe_json_loads(trow["params_json"], {})

                prev_trow_res = _safe_json_loads(trow["result_json"], {})
                if isinstance(prev_trow_res, dict) and prev_trow_res:
                    for pk in ("progress_driver", "progress_driver_session_id", "progress_worktree_path", "progress_branch_name"):
                        if prev_trow_res.get(pk) and pk not in result_obj:
                            result_obj[pk] = prev_trow_res[pk]
                    prev_pts = prev_trow_res.get("pending_cleanup_targets")
                    if isinstance(prev_pts, list) and prev_pts:
                        cur_res_pts = list(result_obj.get("pending_cleanup_targets") or [])

                        def _pt_dedup_k(item_d: dict[str, Any]) -> tuple[str, ...]:
                            sid_v = str(item_d.get("driver_session_id") or "").strip()
                            has_rp_d = ("repo_root" in item_d) and (item_d.get("repo_root") is not None)
                            rp_s_d = str(item_d.get("repo_root") or "").strip()
                            if item_d.get("cwd_invalid"):
                                rp_slot_d = "__bad__"
                            elif has_rp_d:
                                rp_slot_d = os.path.normpath(rp_s_d) if rp_s_d else ""
                            else:
                                rp_slot_d = "__implicit__"
                            if sid_v:
                                return (str(item_d.get("driver") or ""), sid_v, rp_slot_d)
                            return (
                                str(item_d.get("driver") or ""),
                                "",
                                rp_slot_d,
                                str(item_d.get("worktree_path") or ""),
                                str(item_d.get("branch_name") or ""),
                            )

                        seen_pt_keys = {
                            _pt_dedup_k(x)
                            for x in cur_res_pts
                            if isinstance(x, dict)
                        }
                        for ppt in prev_pts:
                            if isinstance(ppt, dict):
                                k_ppt = _pt_dedup_k(ppt)
                                if k_ppt not in seen_pt_keys:
                                    seen_pt_keys.add(k_ppt)
                                    cur_res_pts.append(ppt)
                        result_obj["pending_cleanup_targets"] = cur_res_pts

                if t_action in ("spawn_worker", "wake_worker", "switch_model"):
                    res_task_ws = str(
                        (task_params_dict.get("workspace_mode") if isinstance(task_params_dict, dict) else None)
                        or "inherit"
                    ).strip()
                    res_has_tp_rp = isinstance(task_params_dict, dict) and "repo_root" in task_params_dict and task_params_dict.get("repo_root") is not None
                    res_tp_rp_s = str(task_params_dict.get("repo_root") or "").strip() if res_has_tp_rp else ""
                    res_tp_rp_n = os.path.normpath(res_tp_rp_s) if res_tp_rp_s else ""
                    if res_task_ws not in ("worktree", "branch") or (
                        safe_payload_wt and "matrix-swarm-scratch" in str(safe_payload_wt)
                    ):
                        safe_payload_br = None
                        result_obj["branch_name"] = None
                        result_obj.pop("progress_branch_name", None)
                        raw_res_pts = result_obj.get("pending_cleanup_targets")
                        top_inh_sid = str(payload.driver_session_id or result_obj.get("progress_driver_session_id") or "").strip()
                        top_inh_drv = str(
                            payload.driver
                            or result_obj.get("executed_driver")
                            or result_obj.get("progress_driver")
                            or (task_params_dict.get("driver") if isinstance(task_params_dict, dict) else "")
                            or ""
                        ).strip()
                        if isinstance(raw_res_pts, list):
                            cleaned_res_pts: list[Any] = []
                            for rpt in raw_res_pts:
                                if isinstance(rpt, dict):
                                    rpt_ws = str(rpt.get("workspace_mode") or "").strip()
                                    rpt_orig = str(rpt.get("origin_task_id") or "").strip()
                                    rpt_sid = str(rpt.get("driver_session_id") or "").strip()
                                    rpt_drv = str(rpt.get("driver") or top_inh_drv).strip()
                                    rpt_wt_s = str(rpt.get("worktree_path") or "").strip()
                                    rpt_has_rp = "repo_root" in rpt and rpt.get("repo_root") is not None
                                    rpt_rp_s = str(rpt.get("repo_root") or "").strip() if rpt_has_rp else res_tp_rp_s
                                    rpt_rp_n = os.path.normpath(rpt_rp_s) if rpt_rp_s else ""
                                    rpt_is_main_wt = bool(
                                        rpt_rp_s
                                        and rpt_wt_s
                                        and os.path.normpath(rpt_wt_s) == rpt_rp_n
                                    )
                                    matches_this_inh_session = bool(
                                        top_inh_sid
                                        and rpt_sid == top_inh_sid
                                        and (not top_inh_drv or rpt_drv == top_inh_drv)
                                        and rpt_rp_n == res_tp_rp_n
                                        and (not rpt_orig or rpt_orig == task_id)
                                    )
                                    if (
                                        (rpt_ws and rpt_ws not in ("worktree", "branch"))
                                        or (not rpt_ws and rpt_orig == task_id)
                                        or (not rpt_ws and matches_this_inh_session)
                                        or rpt_is_main_wt
                                        or ("matrix-swarm-scratch" in rpt_wt_s)
                                    ):
                                        rpt = {**rpt, "branch_name": None}
                                cleaned_res_pts.append(rpt)
                            result_obj["pending_cleanup_targets"] = cleaned_res_pts

                await tx_db.execute(
                    """
                    UPDATE swarm_tasks
                    SET status = ?, result_json = ?, finished_at = ?
                    WHERE task_id = ?
                    """,
                    (payload.status, json.dumps(result_obj, ensure_ascii=False), now, task_id),
                )

                async with tx_db.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                    (sid, mname),
                ) as cur_mc:
                    mem_cur = await cur_mc.fetchone()
                async with tx_db.execute(
                    "SELECT repo_root FROM swarms WHERE swarm_id = ?",
                    (sid,),
                ) as cur_sr:
                    srow_for_res = await cur_sr.fetchone()
                default_swarm_repo = str(srow_for_res["repo_root"] or "").strip() if srow_for_res is not None else ""
                default_swarm_repo_norm = os.path.normpath(default_swarm_repo) if default_swarm_repo else ""
                if mem_cur is not None:
                    mem_cur = await _sanitize_legacy_polluted_member_workspace(
                        tx_db, sid, mem_cur, default_swarm_repo
                    )
                has_payload_target_repo = "primary_target_repo_root" in result_obj and result_obj.get("primary_target_repo_root") is not None
                payload_target_repo = str(result_obj.get("primary_target_repo_root") or "").strip()
                payload_target_repo_norm = os.path.normpath(payload_target_repo) if payload_target_repo else ""
                is_foreign_repo_payload = bool(
                    has_payload_target_repo
                    and (payload_target_repo_norm != default_swarm_repo_norm)
                )

                async def _is_session_foreign_to_default_repo(
                    cand_drv_hint: str,
                    cand_sid_val: str | None,
                ) -> bool:
                    if is_foreign_repo_payload:
                        return True
                    # 执行任务始终优先核对该执行任务自身的 repo_root（含显式空根 ""），绝不被另一驱动同 ID 历史记录误判！
                    if t_action in ("spawn_worker", "wake_worker", "switch_model") and "repo_root" in task_params_dict and task_params_dict.get("repo_root") is not None:
                        tp_rp = str(task_params_dict.get("repo_root") or "").strip()
                        tp_norm = os.path.normpath(tp_rp) if tp_rp else ""
                        return tp_norm != default_swarm_repo_norm
                    matched_norms: set[str] = set()
                    if t_action == "stop_worker" and "resumable_repo_root" in result_obj and result_obj.get("resumable_repo_root") is not None and cand_sid_val:
                        rr_s = str(result_obj.get("resumable_repo_root") or "").strip()
                        rr_norm = os.path.normpath(rr_s) if rr_s else ""
                        if rr_norm != default_swarm_repo_norm:
                            return True
                        matched_norms.add(rr_norm)
                    sid_clean = str(cand_sid_val or "").strip()
                    drv_clean = str(cand_drv_hint or "").strip()
                    if sid_clean:
                        cur_tp_has_rp = isinstance(task_params_dict, dict) and "repo_root" in task_params_dict and task_params_dict.get("repo_root") is not None
                        cur_tp_rp_s = str(task_params_dict.get("repo_root") or "").strip() if cur_tp_has_rp else default_swarm_repo
                        cur_tp_rp_n = os.path.normpath(cur_tp_rp_s) if cur_tp_rp_s else ""
                        search_lists: list[tuple[list[Any], str, str]] = [
                            (list(result_obj.get("pending_cleanup_targets") or []), cur_tp_rp_n, drv_clean),
                            (list(task_params_dict.get("pending_cleanup_targets") or []), cur_tp_rp_n, drv_clean),
                        ]
                        async with tx_db.execute(
                            "SELECT action, params_json, result_json FROM swarm_tasks WHERE swarm_id = ? AND member_name = ? ORDER BY created_at DESC",
                            (sid, mname),
                        ) as cur_hr_rp:
                            hr_rp_rows = await cur_hr_rp.fetchall()
                        for hr_rp in hr_rp_rows:
                            hr_act = str(hr_rp["action"] or "")
                            ro_h = _safe_json_loads(hr_rp["result_json"], {})
                            po_h = _safe_json_loads(hr_rp["params_json"], {})
                            po_has_rp = isinstance(po_h, dict) and "repo_root" in po_h and po_h.get("repo_root") is not None
                            po_rp_s = str(po_h.get("repo_root") or "").strip() if po_has_rp else default_swarm_repo
                            po_rp_n = os.path.normpath(po_rp_s) if po_rp_s else ""
                            ro_drv_h = str(
                                (ro_h.get("driver") or ro_h.get("executed_driver") or ro_h.get("progress_driver"))
                                if isinstance(ro_h, dict)
                                else ""
                            ).strip() or (str(po_h.get("driver") or "").strip() if isinstance(po_h, dict) and hr_act not in ("stop_worker", "kill_worker") else "")
                            if isinstance(ro_h, dict) and isinstance(ro_h.get("pending_cleanup_targets"), list):
                                search_lists.append((ro_h["pending_cleanup_targets"], po_rp_n, ro_drv_h))
                            if isinstance(po_h, dict) and isinstance(po_h.get("pending_cleanup_targets"), list):
                                search_lists.append((po_h["pending_cleanup_targets"], po_rp_n, ro_drv_h))
                            if (
                                hr_act in ("spawn_worker", "wake_worker", "switch_model")
                                and isinstance(po_h, dict)
                                and "repo_root" in po_h
                                and po_h.get("repo_root") is not None
                                and isinstance(ro_h, dict)
                            ):
                                ex_rp_s = str(po_h.get("repo_root") or "").strip()
                                ex_rp_n = os.path.normpath(ex_rp_s) if ex_rp_s else ""
                                for sid_fk, drv_fk in (
                                    ("driver_session_id", str(ro_h.get("driver") or ro_h.get("executed_driver") or po_h.get("driver") or "").strip()),
                                    ("progress_driver_session_id", str(ro_h.get("progress_driver") or ro_h.get("driver") or po_h.get("driver") or "").strip()),
                                ):
                                    if str(ro_h.get(sid_fk) or "").strip() == sid_clean and (not drv_clean or drv_fk == drv_clean):
                                        matched_norms.add(ex_rp_n)
                        for pt_list, list_def_rp_n, list_drv_h in search_lists:
                            for pt_item in pt_list:
                                if not isinstance(pt_item, dict):
                                    continue
                                if str(pt_item.get("driver_session_id") or "").strip() != sid_clean:
                                    continue
                                pt_d = str(pt_item.get("driver") or list_drv_h).strip()
                                # 已知驱动时严格按完整 (driver, sid) 二元组匹配，绝不跨驱动借用另一驱动的仓！
                                if drv_clean:
                                    if pt_d != drv_clean:
                                        continue
                                if pt_item.get("repo_conflict"):
                                    return True
                                if "repo_root" in pt_item and pt_item.get("repo_root") is not None:
                                    found_rp = str(pt_item.get("repo_root") or "").strip()
                                    found_norm = os.path.normpath(found_rp) if found_rp else ""
                                    matched_norms.add(found_norm)
                                elif not pt_item.get("cwd_invalid") and (
                                    str(pt_item.get("worktree_path") or "").strip()
                                    or str(pt_item.get("branch_name") or "").strip()
                                ):
                                    matched_norms.add(list_def_rp_n)
                        if len(matched_norms) > 1:
                            # 同一二元组出现跨仓归属冲突，禁止恢复或回填
                            return True
                        if len(matched_norms) == 1:
                            return next(iter(matched_norms)) != default_swarm_repo_norm
                    return False

                cur_active_tid = dict(mem_cur).get("active_task_id") if mem_cur is not None else None
                cur_task_ep = int(dict(mem_cur).get("task_epoch") or 0) if mem_cur is not None else 0
                is_exec_action = t_action in ("spawn_worker", "wake_worker", "switch_model")
                is_ctrl_action = t_action in ("stop_worker", "kill_worker")
                is_fenced_lifecycle = t_action in ("spawn_worker", "wake_worker", "switch_model", "stop_worker", "kill_worker")
                is_stale_exec = (
                    is_fenced_lifecycle
                    and (
                        (cur_active_tid != task_id)
                        or (t_seq > 0 and t_seq < cur_task_ep)
                    )
                ) or (t_action == "refresh_diff" and t_seq < cur_task_ep)

                min_res_seq_hub = await _get_member_min_resumable_seq(tx_db, sid, mname)

                if (
                    mem_cur is None
                    or (t_action != "merge_slice" and str(mem_cur["node_id"]) != caller_node)
                    or is_stale_exec
                ):
                    superseded_member_update = True
                    # 已处于 killed 态时允许回填群默认仓的执行任务待删句柄（严禁用控制任务失败目标或异仓目标改写成员工作区归属）；
                    # 已处于 stopped 态时仅允许回填严格匹配当前模型、驱动与切模代际的有效恢复句柄（旧代句柄仅留存于任务账本供 kill 清理）！
                    if (
                        mem_cur is not None
                        and str(mem_cur["node_id"]) == caller_node
                        and str(mem_cur["state"]) in ("killed", "stopped")
                        and not mem_cur["driver_session_id"]
                        and payload.driver_session_id
                        and not is_foreign_repo_payload
                        and not (is_ctrl_action and payload.status == "failed")
                        and t_action != "kill_worker"
                    ):
                        allow_backfill_sid = True
                        rep_drv_bf_all = str(
                            result_obj.get("resumable_driver")
                            or payload.driver
                            or result_obj.get("executed_driver")
                            or task_params_dict.get("driver")
                            or ""
                        )
                        if await _is_session_foreign_to_default_repo(rep_drv_bf_all, payload.driver_session_id):
                            allow_backfill_sid = False
                        if str(mem_cur["state"]) == "stopped":
                            rep_drv_bf = str(payload.driver or result_obj.get("executed_driver") or task_params_dict.get("driver") or "")
                            rep_pm_bf = str(task_params_dict.get("provider_model") or "")
                            if is_cwd_invalid_payload:
                                allow_backfill_sid = False
                            elif min_res_seq_hub > 0 and (t_seq <= 0 or t_seq < min_res_seq_hub):
                                allow_backfill_sid = False
                            elif rep_drv_bf and rep_drv_bf != str(mem_cur["driver"] or ""):
                                allow_backfill_sid = False
                            elif str(mem_cur["driver"] or "") == "paseo" and rep_pm_bf and str(mem_cur["provider_model"] or "") and rep_pm_bf != str(mem_cur["provider_model"]):
                                allow_backfill_sid = False
                        if allow_backfill_sid:
                            await tx_db.execute(
                                """
                                UPDATE swarm_members
                                SET driver_session_id = COALESCE(driver_session_id, ?),
                                    worktree_path = COALESCE(worktree_path, ?),
                                    branch_name = COALESCE(branch_name, ?)
                                WHERE swarm_id = ? AND name = ? AND state IN ('killed', 'stopped')
                                """,
                                (
                                    payload.driver_session_id,
                                    safe_payload_wt,
                                    safe_payload_br,
                                    sid,
                                    mname,
                                ),
                            )
                else:
                    next_state = payload.member_state
                    next_block = payload.block_reason
                    if next_state is None:
                        if payload.status == "failed":
                            if next_block == "quota":
                                next_state = "blocked"
                            elif t_action == "merge_slice":
                                next_state = "blocked"
                                next_block = next_block or "error"
                            elif t_action in ("spawn_worker", "wake_worker"):
                                next_state = "blocked"
                                next_block = next_block or "error"
                        else:
                            if t_action in ("spawn_worker", "wake_worker", "switch_model", "merge_slice"):
                                next_state = "waiting"

                    eff_adv_cursor = (
                        int(payload.last_seen_seq)
                        if (payload.status == "succeeded" and payload.last_seen_seq is not None)
                        else None
                    )
                    clear_active_tid = 1 if (payload.status == "succeeded" and t_action in ("stop_worker", "kill_worker")) else 0
                    eff_member_drv = payload.driver if is_exec_action else None
                    eff_member_sid = payload.driver_session_id
                    if t_action == "kill_worker" or (t_action == "stop_worker" and payload.status == "failed") or is_foreign_repo_payload:
                        # 严禁用控制任务失败目标或异仓目标改写成员表的工作区归属或当前会话句柄（所有待清目标由任务账本 pending_cleanup_targets 携带原始 repo_root 传递）
                        eff_member_sid = None
                    elif t_action == "stop_worker" and eff_member_sid:
                        rep_res_seq = int(result_obj.get("resumable_task_seq") or 0)
                        rep_res_pm = str(result_obj.get("resumable_provider_model") or "")
                        rep_res_drv = str(result_obj.get("resumable_driver") or payload.driver or "")
                        if is_cwd_invalid_payload:
                            eff_member_sid = None
                        elif await _is_session_foreign_to_default_repo(rep_res_drv, eff_member_sid):
                            eff_member_sid = None
                        elif min_res_seq_hub > 0 and (rep_res_seq <= 0 or rep_res_seq < min_res_seq_hub):
                            eff_member_sid = None
                        elif rep_res_drv and mem_cur is not None and rep_res_drv != str(mem_cur["driver"] or ""):
                            eff_member_sid = None
                        elif (
                            mem_cur is not None
                            and str(mem_cur["driver"] or "") == "paseo"
                            and rep_res_pm
                            and str(mem_cur["provider_model"] or "")
                            and rep_res_pm != str(mem_cur["provider_model"])
                        ):
                            eff_member_sid = None
                    elif is_exec_action and is_cwd_invalid_payload and str(mem_cur["state"] if mem_cur is not None else "") != "killed":
                        # 当前代因 cwd_invalid 失败的无效会话绝不能写为可被后续 wake 恢复的成员句柄（仅存于任务账本供 kill 删除）
                        eff_member_sid = None

                    # 控制任务（kill_worker / stop_worker）严禁覆写成员表既有的工作区归属；
                    # 仅允许同仓执行任务更新，或成功 stop_worker 在成员表尚无路径/分支且恢复句柄合法时按空值补填！
                    if is_foreign_repo_payload or t_action == "kill_worker" or (is_ctrl_action and payload.status == "failed"):
                        eff_member_wt = None
                        eff_member_br = None
                    elif t_action == "stop_worker":
                        if eff_member_sid and mem_cur is not None:
                            eff_member_wt = safe_payload_wt if not mem_cur["worktree_path"] else None
                            eff_member_br = safe_payload_br if not mem_cur["branch_name"] else None
                        else:
                            eff_member_wt = None
                            eff_member_br = None
                    else:
                        eff_member_wt = safe_payload_wt
                        eff_member_br = safe_payload_br

                    clear_bad_wt = 1 if (is_cwd_invalid_payload and raw_invalid_wt_payload and mem_cur is not None and str(mem_cur["worktree_path"] or "") == raw_invalid_wt_payload) else 0
                    clear_conflicted_stop_sid = 0
                    if (
                        t_action == "stop_worker"
                        and payload.status == "succeeded"
                        and eff_member_sid is None
                        and mem_cur is not None
                        and mem_cur["driver_session_id"]
                        and await _is_session_foreign_to_default_repo(
                            str(mem_cur["driver"] or ""),
                            str(mem_cur["driver_session_id"]),
                        )
                    ):
                        clear_conflicted_stop_sid = 1
                    res_drv_changed = 1 if (clear_conflicted_stop_sid or (eff_member_drv and mem_cur is not None and mem_cur["driver"] and str(eff_member_drv) != str(mem_cur["driver"]))) else 0
                    # 发生跨驱动切换（如 Paseo 会话降级到 CLI 执行）时，将原驱动句柄持久化入本任务待清账本并清空成员表上的不兼容恢复句柄！
                    if (not clear_conflicted_stop_sid) and res_drv_changed and mem_cur is not None and mem_cur["driver_session_id"]:
                        old_m_drv = str(mem_cur["driver"])
                        old_m_sid = str(mem_cur["driver_session_id"])
                        cur_pts = list(result_obj.get("pending_cleanup_targets") or [])
                        if not any(
                            isinstance(x, dict)
                            and str(x.get("driver") or "") == old_m_drv
                            and str(x.get("driver_session_id") or "") == old_m_sid
                            for x in cur_pts
                        ):
                            cur_pts.append(
                                {
                                    "driver": old_m_drv,
                                    "driver_session_id": old_m_sid,
                                    "worktree_path": mem_cur["worktree_path"],
                                    "branch_name": mem_cur["branch_name"],
                                }
                            )
                            result_obj["pending_cleanup_targets"] = cur_pts
                            await tx_db.execute(
                                "UPDATE swarm_tasks SET result_json = ? WHERE task_id = ?",
                                (json.dumps(result_obj, ensure_ascii=False), task_id),
                            )
                    await tx_db.execute(
                        """
                        UPDATE swarm_members
                        SET driver = COALESCE(?, driver),
                            driver_session_id = CASE WHEN ? THEN ? ELSE COALESCE(?, driver_session_id) END,
                            worktree_path = CASE WHEN ? THEN NULL ELSE COALESCE(?, worktree_path) END,
                            branch_name = CASE WHEN ? THEN NULL ELSE COALESCE(?, branch_name) END,
                            head_commit = COALESCE(?, head_commit),
                            merged_commit = COALESCE(?, merged_commit),
                            last_seen_seq = CASE WHEN ? IS NOT NULL THEN MAX(last_seen_seq, ?) ELSE last_seen_seq END,
                            state = CASE WHEN state = 'killed' THEN 'killed' ELSE COALESCE(?, state) END,
                            block_reason = CASE WHEN ? IS NOT NULL THEN ? ELSE block_reason END,
                            active_task_id = CASE WHEN ? THEN NULL ELSE active_task_id END,
                            heartbeat_at = ?,
                            updated_at = ?
                        WHERE swarm_id = ? AND name = ?
                        """,
                        (
                            eff_member_drv,
                            res_drv_changed,
                            eff_member_sid,
                            eff_member_sid,
                            clear_bad_wt,
                            eff_member_wt,
                            clear_bad_wt,
                            eff_member_br,
                            payload.head_commit,
                            payload.merged_commit,
                            eff_adv_cursor,
                            eff_adv_cursor,
                            next_state,
                            next_block,
                            next_block,
                            clear_active_tid,
                            now,
                            now,
                            sid,
                            mname,
                        ),
                    )

                    if t_action == "stop_worker" and payload.status == "succeeded":
                        async with tx_db.execute(
                            "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                            (sid, mname),
                        ) as cur_ms_heal:
                            mem_stop_heal = await cur_ms_heal.fetchone()
                        if mem_stop_heal is not None:
                            await _sanitize_legacy_polluted_member_workspace(
                                tx_db,
                                sid,
                                mem_stop_heal,
                                default_swarm_repo,
                            )

                    # Item 4b 补偿闭环：若本轮任务成功收尾进入 waiting，但运行期间有新帖（seq > last_seen_seq）@了该成员且被在途去重跳过，原子补派下一轮 wake_worker！
                    if payload.status == "succeeded" and is_exec_action:
                        async with tx_db.execute(
                            "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
                            (sid, mname),
                        ) as cur_ma:
                            mem_after = await cur_ma.fetchone()
                        async with tx_db.execute("SELECT * FROM swarms WHERE swarm_id = ?", (sid,)) as cur_sa:
                            srow_after = await cur_sa.fetchone()
                        if (
                            mem_after is not None
                            and srow_after is not None
                            and str(srow_after["status"]) == "active"
                            and str(mem_after["driver"]) in ("paseo", "cli", "agy_ls")
                            and _can_auto_wake_member(
                                str(mem_after["state"] or ""),
                                mem_after["block_reason"],
                                allow_transient_error=False,
                            )[0]
                        ):
                            mem_after = await _sanitize_legacy_polluted_member_workspace(
                                tx_db,
                                sid,
                                mem_after,
                                str(srow_after["repo_root"] or ""),
                            )
                            async with tx_db.execute(
                                """
                                SELECT 1 FROM swarm_tasks
                                WHERE swarm_id = ? AND member_name = ?
                                  AND action IN ('spawn_worker', 'wake_worker', 'switch_model')
                                  AND status IN ('queued', 'running')
                                  AND task_seq > ?
                                LIMIT 1
                                """,
                                (sid, mname, t_seq),
                            ) as cur_tq:
                                has_pending_task = await cur_tq.fetchone() is not None
                            if not has_pending_task:
                                cur_cursor = int(mem_after["last_seen_seq"] or 0)
                                async with tx_db.execute(
                                    "SELECT seq, channel, author, mentions_json FROM swarm_messages WHERE swarm_id = ? AND seq > ? ORDER BY seq ASC",
                                    (sid, cur_cursor),
                                ) as cur_um:
                                    unread_rows = await cur_um.fetchall()
                                pending_hit = None
                                for ur in unread_rows:
                                    u_auth = str(ur["author"] or "")
                                    if u_auth in ("monitor", "system", mname):
                                        continue
                                    if mname in _safe_json_loads(ur["mentions_json"], []):
                                        if pending_hit is None:
                                            pending_hit = ur
                                if pending_hit is not None:
                                    catchup_notify_node = str(mem_after["node_id"])
                                    catchup_to = await _resolve_member_timeout_params(tx_db, sid, mname)
                                    catchup_req_drv = await _resolve_member_requested_driver(
                                        tx_db,
                                        sid,
                                        mname,
                                        str(mem_after["driver"] or "paseo"),
                                    )
                                    await _enqueue_swarm_task(
                                        tx_db,
                                        bus,
                                        swarm_id=sid,
                                        target_node=catchup_notify_node,
                                        member_name=mname,
                                        action="wake_worker",
                                        params=_build_wake_task_params(
                                            mem_after,
                                            srow_after,
                                            since_seq=cur_cursor,
                                            trigger_seq=int(pending_hit["seq"]),
                                            channel=str(pending_hit["channel"] or "main"),
                                            author=str(pending_hit["author"] or "coordinator"),
                                            timeout_overrides=catchup_to,
                                            requested_driver=catchup_req_drv,
                                        ),
                                        now=now,
                                        notify_immediately=False,
                                    )
                                elif unread_rows and all(str(ur["author"] or "") == mname for ur in unread_rows):
                                    max_self_seq = max(int(ur["seq"]) for ur in unread_rows)
                                    await tx_db.execute(
                                        "UPDATE swarm_members SET last_seen_seq = MAX(last_seen_seq, ?) WHERE swarm_id = ? AND name = ?",
                                        (max_self_seq, sid, mname),
                                    )

    if idempotent_replay_status is not None:
        return {
            "ok": True,
            "idempotent_replay": True,
            "task_id": task_id,
            "status": idempotent_replay_status,
        }
    if expired_on_report:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "TASK_EXPIRED", "message": f"Swarm task {task_id} has expired"},
        )
    if catchup_notify_node:
        bus.notify_node(catchup_notify_node)
    if superseded_member_update:
        return {"ok": True, "superseded_member_state": True}

    if t_action == "merge_slice":
        if payload.status == "succeeded":
            sha_short = (payload.merged_commit or "")[:8]
            await append_board_message(
                db,
                bus,
                ws_manager,
                swarm_id=sid,
                channel="main",
                author="system",
                text=f"@coordinator [merged] 成员 @{mname} 的代码切片已成功合入主工作区{f' (commit {sha_short})' if sha_short else ''}。{payload.message}".strip(),
                kind="system",
                meta={"member": mname, "merged_commit": payload.merged_commit},
                now=now,
            )
            await release_leases_for_holder(
                db,
                get_lease_lock(request),
                holder_exact=f"swarm:{sid}:{mname}",
                actor=f"swarmd:{caller_node}",
                reason="slice_merged",
                now=now,
            )
        else:
            await append_board_message(
                db,
                bus,
                ws_manager,
                swarm_id=sid,
                channel="main",
                author="system",
                text=f"@coordinator [blocked] 成员 @{mname} 切片合入失败: {payload.message}",
                kind="alert",
                meta={"member": mname, "error": payload.message},
                now=now,
            )
    elif payload.block_reason == "quota":
        # 运行态捕获配额耗尽：严格按该任务自身绑定的模型 Provider 标记 quota_exhausted，且二次校验当前席位仍归属本任务
        marked_quota = False
        async with bus.write_lock:
            async with db.execute(
                "SELECT provider_model, agent_kind, active_task_id FROM swarm_members WHERE swarm_id = ? AND name = ?",
                (sid, mname),
            ) as cur:
                qm_row = await cur.fetchone()
            if qm_row is not None:
                cur_act_q = dict(qm_row).get("active_task_id")
                if cur_act_q is not None and str(cur_act_q) == task_id:
                    pm_val = str(
                        task_params_dict.get("_task_provider_model")
                        or task_params_dict.get("provider_model")
                        or qm_row["provider_model"]
                        or ""
                    )
                    ak_val = str(
                        task_params_dict.get("_task_agent_kind")
                        or task_params_dict.get("agent_kind")
                        or qm_row["agent_kind"]
                        or ""
                    )
                    prov_hit = canonicalize_provider(pm_val.split("/", 1)[0] if "/" in pm_val else ak_val)
                    await db.execute(
                        """
                        UPDATE swarm_node_models
                        SET status = CASE WHEN driver = 'attach' THEN status ELSE 'quota_exhausted' END,
                            quota_note = ?
                        WHERE node_id = ? AND provider = ?
                        """,
                        (f"运行态触发配额耗尽 (@{mname})"[:240], caller_node, prov_hit),
                    )
                    await db.commit()
                    marked_quota = True
        if marked_quota:
            bus.request_quota_refresh([caller_node])
            await append_board_message(
                db,
                bus,
                ws_manager,
                swarm_id=sid,
                channel="main",
                author="system",
                text=f"@coordinator [quota] 成员 @{mname} 触发模型配额耗尽: {payload.message}",
                kind="alert",
                meta={"member": mname},
                now=now,
            )

    async with db.execute(
        "SELECT * FROM swarm_members WHERE swarm_id = ? AND name = ?",
        (sid, mname),
    ) as cur:
        mem_updated = await cur.fetchone()
    if mem_updated is not None:
        await _broadcast_swarm_event(
            ws_manager,
            event="member_state",
            swarm_id=sid,
            data={"member": _serialize_member_row(mem_updated)},
            now=now,
        )
    async with db.execute("SELECT * FROM swarm_tasks WHERE task_id = ?", (task_id,)) as cur:
        t_updated = await cur.fetchone()
    if t_updated is not None:
        await _broadcast_swarm_event(
            ws_manager,
            event="task_update",
            swarm_id=sid,
            data={"task": _serialize_task_row(t_updated)},
            now=now,
        )

    return {"ok": True}


# ==================== /api/v1/swarm/* (Web 驾驶舱 oauth2-proxy 鉴权) ====================


@api_swarm_router.get("/models")
async def api_get_swarm_models(
    request: Request,
    node_id: str | None = Query(default=None),
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    items = await list_model_catalog_impl(request.app.state.db, node_id=node_id)
    return {"server_time": int(time.time()), "models": items}


@api_swarm_router.get("")
async def api_list_swarms(
    request: Request,
    status: str = Query(default="all"),
    project: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    return await list_swarms_impl(
        request.app.state.db,
        status_filter=status,
        project=project,
        limit=limit,
    )


@api_swarm_router.post("")
async def api_create_swarm(
    payload: SwarmCreateRequest,
    request: Request,
    user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    settings = getattr(request.app.state, "settings", None)
    fallback_home = (getattr(settings, "local_node_id", None) or "local").strip() or "local"
    return await create_swarm_impl(
        request,
        payload,
        created_by=user_email,
        default_home_node=payload.home_node or fallback_home,
    )


@api_swarm_router.get("/resolve")
async def api_resolve_workgroup(
    request: Request,
    swarm_id: str | None = Query(default=None),
    query: str = Query(default=""),
    project: str = Query(default=""),
    repo_root: str = Query(default=""),
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    return await resolve_workgroup_impl(
        request.app.state.db,
        swarm_id=swarm_id,
        query=query,
        project=project,
        repo_root=repo_root,
    )


@api_swarm_router.get("/{swarm_id}")
async def api_get_swarm_detail(
    swarm_id: str,
    request: Request,
    include_patches: bool = Query(default=True),
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    return await get_swarm_detail_impl(
        request.app.state.db,
        swarm_id,
        include_patches=include_patches,
        bus=get_swarm_bus(request),
    )


@api_swarm_router.post("/{swarm_id}/takeover")
async def api_takeover_swarm_coordinator(
    swarm_id: str,
    payload: SwarmCoordinatorTakeoverRequest,
    request: Request,
    user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    srow = await _require_swarm_row(request.app.state.db, swarm_id)
    eff_target_node = payload.node_id or ("" if payload.from_member else str(srow["home_node"]))
    return await takeover_coordinator_impl(
        request,
        swarm_id,
        target_node=eff_target_node,
        agent_kind=payload.agent_kind,
        provider_model=payload.provider_model,
        from_member=payload.from_member,
        force=payload.force,
        auto_triggered=False,
        reason=payload.reason,
        actor=user_email,
    )


@api_swarm_router.patch("/{swarm_id}")
async def api_update_swarm(
    swarm_id: str,
    payload: SwarmUpdateRequest,
    request: Request,
    user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    return await _update_swarm_common(request, swarm_id, payload, actor=user_email)


@api_swarm_router.post("/{swarm_id}/channels")
async def api_swarm_channel_op(
    swarm_id: str,
    payload: SwarmChannelOpRequest,
    request: Request,
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    return await channel_op_impl(request, swarm_id, payload)


@api_swarm_router.post("/{swarm_id}/compact")
async def api_compact_swarm_board(
    swarm_id: str,
    payload: SwarmCompactRequest,
    request: Request,
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    return await compact_swarm_board_impl(request, swarm_id, payload, default_author="coordinator")


@api_swarm_router.get("/{swarm_id}/messages")
async def api_read_swarm_messages(
    swarm_id: str,
    request: Request,
    since: int = Query(default=0, ge=0),
    seq: int | None = Query(default=None, ge=1),
    pin_seq: int | None = Query(default=None, ge=1),
    channel: str | None = Query(default="*"),
    limit: int = Query(default=300, ge=1, le=500),
    max_bytes: int = Query(default=262144, ge=1024, le=524288),
    full: bool = Query(default=True),
    mode: str = Query(default="auto"),
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    prot_seqs = {int(pin_seq)} if pin_seq is not None else None
    smart = await query_visible_messages_smart(
        request.app.state.db,
        swarm_id=swarm_id,
        since=since,
        seq=seq,
        channel=channel,
        member_name=None,
        mentions_only=False,
        limit=limit,
        max_bytes=None if full else max_bytes,
        full=full,
        protected_seqs=prot_seqs,
        mode=mode,
    )
    return {
        "swarm_id": swarm_id,
        "head": smart["head_seq"],
        "compact_seq": smart["compact_seq"],
        "omitted_count": smart["omitted_count"],
        "messages": smart["messages"],
    }


@api_swarm_router.post("/{swarm_id}/messages")
async def api_post_swarm_message(
    swarm_id: str,
    payload: SwarmPostRequest,
    request: Request,
    user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    author = payload.author.strip() or "human"
    msg = await append_board_message(
        request.app.state.db,
        get_swarm_bus(request),
        getattr(request.app.state, "ws_manager", None),
        swarm_id=swarm_id,
        channel=payload.channel,
        author=author,
        text=payload.text,
        kind=payload.kind,
        meta={**(payload.meta or {}), "actor_email": user_email},
        lease_lock=get_lease_lock(request),
        coordinator_epoch=payload.coordinator_epoch,
    )
    return {"ok": True, "message": msg}


@api_swarm_router.post("/{swarm_id}/members")
async def api_add_swarm_members(
    swarm_id: str,
    payload: SwarmMemberAddRequest,
    request: Request,
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    srow = await _require_swarm_row(request.app.state.db, swarm_id)
    return await add_swarm_members_impl(
        request,
        swarm_id,
        payload,
        caller_node=payload.node_id or str(srow["home_node"]),
    )


@api_swarm_router.post("/{swarm_id}/members/{member_name}/action")
async def api_trigger_member_action(
    swarm_id: str,
    member_name: str,
    payload: SwarmMemberActionRequest,
    request: Request,
    user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    return await trigger_member_control_action_impl(
        request,
        swarm_id,
        member_name,
        payload,
        actor="human" if payload.action == "wake" else user_email,
    )
