"""全矩阵跨主机/跨会话资源租约与互斥防撞服务模块。"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from typing import Any, Sequence
from uuid import uuid4

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from .auth import require_agent_node, require_proxy_user
from .db import acquire_db_write_lock, read_db_scope
from .models import (
    LeaseAcquireRequest,
    LeaseOverviewResponse,
    LeaseRecord,
    LeaseReleaseRequest,
    LeaseRenewRequest,
    infer_target_node_from_key,
)

logger = logging.getLogger("matrix.leases")

UNLEASED_GPU_BUSY_MEM_MB = 1500.0
TELEMETRY_FRESH_SEC = 120

_GPU_KEY_RE = re.compile(r"^gpu:([a-z0-9._-]+):(\d+)$")

ingest_leases_router = APIRouter(prefix="/ingest/v1/leases", tags=["leases-ingest"])
api_leases_router = APIRouter(prefix="/api/v1/leases", tags=["leases-api"])


def get_lease_lock(request: Request) -> asyncio.Lock:
    """获取绑定在应用实例上的全局租约互斥锁，防止并发抢锁或单连接事务冲突。"""
    lock = getattr(request.app.state, "lease_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        request.app.state.lease_lock = lock
    return lock


def _parse_gpu_key(resource_key: str) -> tuple[str, int] | None:
    m = _GPU_KEY_RE.fullmatch(resource_key)
    if not m:
        return None
    return m.group(1), int(m.group(2))


def _row_to_lease_record(row: aiosqlite.Row | dict[str, Any], now: int) -> LeaseRecord:
    raw_meta = row["meta_json"] if "meta_json" in row.keys() else "{}"
    try:
        meta = json.loads(raw_meta or "{}")
        if not isinstance(meta, dict):
            meta = {}
    except (ValueError, TypeError):
        meta = {}

    st = str(row["status"])
    exp = int(row["expires_at"])
    rem = max(0, exp - now) if st == "active" else 0

    return LeaseRecord(
        lease_id=str(row["lease_id"]),
        resource_key=str(row["resource_key"]),
        target_node=str(row["target_node"]),
        caller_node=str(row["caller_node"]),
        holder=str(row["holder"]),
        agent_kind=str(row["agent_kind"]),  # type: ignore[arg-type]
        project=str(row["project"]),
        task=str(row["task"]),
        pid=row["pid"],
        status=st,  # type: ignore[arg-type]
        ttl_sec=int(row["ttl_sec"]),
        acquired_at=int(row["acquired_at"]),
        heartbeat_at=int(row["heartbeat_at"]),
        expires_at=exp,
        released_at=row["released_at"],
        remaining_sec=rem,
        meta=meta,
    )


async def _insert_lease_event(
    db: aiosqlite.Connection,
    *,
    lease_id: str,
    resource_key: str,
    action: str,
    actor: str,
    detail: dict[str, Any],
    ts: int,
) -> None:
    await db.execute(
        """
        INSERT INTO lease_events (lease_id, resource_key, action, actor, detail_json, ts)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            lease_id,
            resource_key,
            action,
            actor,
            json.dumps(detail, ensure_ascii=False),
            ts,
        ),
    )


async def expire_stale_leases(db: aiosqlite.Connection, now: int) -> int:
    """扫描并回收所有已超时的活跃租约，同时写入过期审计事件。"""
    async with db.execute(
        """
        SELECT lease_id, resource_key, holder, expires_at
        FROM resource_leases
        WHERE status = 'active' AND expires_at <= ?
        """,
        (now,),
    ) as cur:
        stale_rows = await cur.fetchall()

    if not stale_rows:
        return 0

    await db.execute(
        """
        UPDATE resource_leases
        SET status = 'expired', released_at = COALESCE(released_at, ?)
        WHERE status = 'active' AND expires_at <= ?
        """,
        (now, now),
    )
    for r in stale_rows:
        await _insert_lease_event(
            db,
            lease_id=str(r["lease_id"]),
            resource_key=str(r["resource_key"]),
            action="expire",
            actor="system",
            detail={"holder": str(r["holder"]), "expires_at": int(r["expires_at"])},
            ts=now,
        )
    return len(stale_rows)


async def renew_leases_for_holder(
    db: aiosqlite.Connection,
    lock: asyncio.Lock,
    *,
    holder: str,
    ttl_sec: int | None = None,
    actor: str = "swarmd",
    now: int | None = None,
) -> int:
    """按持有人标识批量续期活跃租约（供 Swarm 守护心跳与等待轮询直接复用）。"""
    current = int(time.time()) if now is None else now
    async with lock:
        async with acquire_db_write_lock(db):
            await expire_stale_leases(db, now=current)
            async with db.execute(
                """
                SELECT lease_id, resource_key, ttl_sec
                FROM resource_leases
                WHERE holder = ? AND status = 'active' AND expires_at > ?
                """,
                (holder, current),
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                return 0
            for r in rows:
                eff_ttl = int(ttl_sec) if ttl_sec is not None else int(r["ttl_sec"])
                new_exp = current + eff_ttl
                await db.execute(
                    """
                    UPDATE resource_leases
                    SET heartbeat_at = ?, expires_at = ?, ttl_sec = ?
                    WHERE lease_id = ?
                    """,
                    (current, new_exp, eff_ttl, str(r["lease_id"])),
                )
            await db.commit()
            return len(rows)


async def release_leases_on_conn(
    db: aiosqlite.Connection,
    *,
    holder_exact: str | None = None,
    holder_prefix: str | None = None,
    actor: str = "swarm",
    reason: str = "swarm_member_closed",
    now: int | None = None,
    commit: bool = True,
) -> list[str]:
    """在调用方已持有 lease_lock 的连接/事务上按持有人精确名或前缀释放活跃租约。"""
    if not holder_exact and not holder_prefix:
        return []
    current = int(time.time()) if now is None else now
    await expire_stale_leases(db, now=current)
    if holder_exact:
        async with db.execute(
            """
            SELECT lease_id, resource_key, holder
            FROM resource_leases
            WHERE holder = ? AND status = 'active'
            """,
            (holder_exact,),
        ) as cur:
            rows = await cur.fetchall()
    else:
        assert holder_prefix is not None
        async with db.execute(
            """
            SELECT lease_id, resource_key, holder
            FROM resource_leases
            WHERE holder LIKE ? AND status = 'active'
            """,
            (f"{holder_prefix}%",),
        ) as cur:
            rows = await cur.fetchall()

    if not rows:
        if commit:
            await db.commit()
        return []

    released_ids: list[str] = []
    for r in rows:
        lid = str(r["lease_id"])
        released_ids.append(lid)
        await db.execute(
            """
            UPDATE resource_leases
            SET status = 'released', released_at = ?
            WHERE lease_id = ?
            """,
            (current, lid),
        )
        await _insert_lease_event(
            db,
            lease_id=lid,
            resource_key=str(r["resource_key"]),
            action="release",
            actor=actor,
            detail={"holder": str(r["holder"]), "reason": reason},
            ts=current,
        )
    if commit:
        await db.commit()
    return released_ids


async def release_leases_for_holder(
    db: aiosqlite.Connection,
    lock: asyncio.Lock,
    *,
    holder_exact: str | None = None,
    holder_prefix: str | None = None,
    actor: str = "swarm",
    reason: str = "swarm_member_closed",
    now: int | None = None,
) -> list[str]:
    """按持有人精确名或前缀批量释放活跃租约（供 Swarm 成员销毁、结项或失联回收使用）。"""
    if not holder_exact and not holder_prefix:
        return []
    async with lock:
        async with acquire_db_write_lock(db):
            return await release_leases_on_conn(
                db,
                holder_exact=holder_exact,
                holder_prefix=holder_prefix,
                actor=actor,
                reason=reason,
                now=now,
                commit=True,
            )


async def _invoke_single_lease_guard(
    guard: Any,
    *,
    resource_key: str,
    target_node: str,
    holder: str,
    caller_node: str,
    allow_shared_gpu: bool,
    request: Request,
    now: int,
) -> dict[str, Any] | None:
    """Invoke a pluggable lease guard callback (sync or async) and normalize any rejection into a detail dict."""
    fn = getattr(guard, "check_acquire", None) if not callable(guard) else guard
    if fn is None or not callable(fn):
        return None

    ctx: dict[str, Any] = {
        "resource_key": resource_key,
        "target_node": target_node,
        "holder": holder,
        "caller_node": caller_node,
        "allow_shared_gpu": allow_shared_gpu,
        "request": request,
        "now": now,
    }
    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        if has_var_kw:
            res = fn(**ctx)
        elif len(params) == 1 and params[0].name not in ctx:
            res = fn(ctx)
        else:
            accepted = {k: v for k, v in ctx.items() if k in sig.parameters}
            res = fn(**accepted)
        if inspect.isawaitable(res):
            res = await res
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"code": "LEASE_GUARD_REJECTED", "message": str(exc.detail)}
        return {"status_code": exc.status_code, "detail": detail}
    except Exception:
        logger.exception("Lease guard %r failed for resource_key=%s", guard, resource_key)
        return None

    if res is None or res is False:
        return None
    if isinstance(res, dict):
        if res.get("allowed") is True or res.get("blocked") is False:
            return None
        detail = dict(res)
        detail.pop("blocked", None)
        detail.pop("allowed", None)
        detail.setdefault("code", "LEASE_GUARD_REJECTED")
        detail.setdefault("message", f"资源 {resource_key} 被外部守卫拦截")
        return {"status_code": status.HTTP_409_CONFLICT, "detail": detail}
    if isinstance(res, str) and res.strip():
        return {
            "status_code": status.HTTP_409_CONFLICT,
            "detail": {"code": "LEASE_GUARD_REJECTED", "message": res.strip()},
        }
    return None


async def evaluate_lease_guards(
    request: Request,
    items: Sequence[dict[str, Any]],
    *,
    now: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Run app.state.lease_guards asynchronously BEFORE entering SQLite write locks.

    Returns a map of `resource_key -> {"status_code": int, "detail": dict}` for any blocked resource.
    """
    guards = getattr(request.app.state, "lease_guards", None) or ()
    if not guards or not items:
        return {}
    current = int(time.time()) if now is None else now
    denials: dict[str, dict[str, Any]] = {}
    for item in items:
        rkey = str(item.get("resource_key") or "").strip()
        if not rkey or rkey in denials:
            continue
        target_node = str(item.get("target_node") or "").strip() or infer_target_node_from_key(rkey)
        holder = str(item.get("holder") or "")
        caller_node = str(item.get("caller_node") or "")
        allow_shared_gpu = bool(item.get("allow_shared_gpu", False))
        for guard in guards:
            verdict = await _invoke_single_lease_guard(
                guard,
                resource_key=rkey,
                target_node=target_node,
                holder=holder,
                caller_node=caller_node,
                allow_shared_gpu=allow_shared_gpu,
                request=request,
                now=current,
            )
            if verdict is not None:
                denials[rkey] = verdict
                break
    return denials


async def _collect_guard_overview_annotations(
    request: Request,
    *,
    now: int,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Collect optional overview annotations (e.g. external GPU reservations) from pluggable lease guards."""
    guards = getattr(request.app.state, "lease_guards", None) or ()
    gpu_overrides: dict[str, dict[str, Any]] = {}
    colab_summary: dict[str, Any] = {"available": False}
    external_reservations: dict[str, Any] = {"available": False, "items": []}

    for guard in guards:
        hook = getattr(guard, "check_overview", None)
        if hook is None or not callable(hook):
            continue
        try:
            res = hook(request=request, now=now)
            if inspect.isawaitable(res):
                res = await res
            if not isinstance(res, dict):
                continue
            if isinstance(res.get("gpu_overrides"), dict):
                for rkey, meta in res["gpu_overrides"].items():
                    if isinstance(meta, dict):
                        gpu_overrides[str(rkey)] = meta
            if isinstance(res.get("colab_summary"), dict):
                colab_summary = res["colab_summary"]
            if isinstance(res.get("external_reservations"), dict):
                external_reservations = res["external_reservations"]
        except Exception:
            logger.exception("Lease guard overview hook failed for %r", guard)
    return gpu_overrides, colab_summary, external_reservations


async def _check_unleased_gpu_busy(
    db: aiosqlite.Connection,
    *,
    target_node: str,
    gpu_idx: int,
    now: int,
) -> dict[str, Any] | None:
    """检查目标节点最近遥测是否存在未走租约的高显存 GPU 占用。"""
    async with db.execute(
        "SELECT status, last_seen_at, latest_payload_json FROM nodes WHERE id = ?",
        (target_node,),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    last_seen = int(row["last_seen_at"] or 0)
    if str(row["status"]) not in ("online", "stale") or (now - last_seen) > TELEMETRY_FRESH_SEC:
        return None
    raw_payload = row["latest_payload_json"]
    if not raw_payload:
        return None
    try:
        payload = json.loads(raw_payload)
    except (ValueError, TypeError):
        return None
    gpus = payload.get("gpus") if isinstance(payload, dict) else None
    if not isinstance(gpus, list):
        return None
    for gpu in gpus:
        if not isinstance(gpu, dict):
            continue
        try:
            idx = int(gpu.get("index", -1))
        except (TypeError, ValueError):
            continue
        if idx != gpu_idx:
            continue
        mem_used = float(gpu.get("mem_used_mb") or 0.0)
        if mem_used >= UNLEASED_GPU_BUSY_MEM_MB:
            return {
                "index": idx,
                "name": gpu.get("name"),
                "mem_used_mb": mem_used,
                "mem_total_mb": gpu.get("mem_total_mb"),
                "util_pct": gpu.get("util_pct"),
                "processes": gpu.get("processes") or [],
            }
    return None


async def acquire_lease_on_conn(
    db: aiosqlite.Connection,
    request: Request,
    payload: LeaseAcquireRequest,
    *,
    caller_node: str,
    now: int | None = None,
    guard_denials: dict[str, dict[str, Any]] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """在调用方已持有 lease_lock 的连接/事务上原子申请（或同持有人幂等续期）指定资源的互斥租约。"""
    current = int(time.time()) if now is None else now
    target_node = (payload.target_node or "").strip() or infer_target_node_from_key(payload.resource_key)
    gpu_parsed = _parse_gpu_key(payload.resource_key)
    denials_map = guard_denials or {}

    await expire_stale_leases(db, now=current)

    # 1. 查找同 resource_key 的当前活跃租约
    async with db.execute(
        """
        SELECT * FROM resource_leases
        WHERE resource_key = ? AND status = 'active' AND expires_at > ?
        ORDER BY acquired_at DESC
        LIMIT 1
        """,
        (payload.resource_key, current),
    ) as cur:
        existing = await cur.fetchone()

    if existing is not None:
        if str(existing["holder"]) != payload.holder:
            cur_rec = _row_to_lease_record(existing, current)
            if commit:
                await _insert_lease_event(
                    db,
                    lease_id=cur_rec.lease_id,
                    resource_key=payload.resource_key,
                    action="conflict",
                    actor=payload.holder,
                    detail={
                        "caller_node": caller_node,
                        "requested_task": payload.task,
                        "current_holder": cur_rec.holder,
                    },
                    ts=current,
                )
                await db.commit()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "LEASE_CONFLICT",
                    "message": (
                        f"资源 {payload.resource_key} 已被 {cur_rec.holder} 占用"
                        f"（任务: {cur_rec.task or '未标注'}，剩余 {cur_rec.remaining_sec}s）"
                    ),
                    "current_lease": cur_rec.model_dump(),
                },
            )

        # 同 holder 重复申请：幂等续期并返回
        new_exp = current + int(payload.ttl_sec)
        merged_meta = {}
        try:
            old_meta = json.loads(existing["meta_json"] or "{}")
            if isinstance(old_meta, dict):
                merged_meta.update(old_meta)
        except (ValueError, TypeError):
            pass
        merged_meta.update(payload.meta or {})
        new_task = payload.task or str(existing["task"])
        new_proj = payload.project or str(existing["project"])
        new_pid = payload.pid if payload.pid is not None else existing["pid"]

        await db.execute(
            """
            UPDATE resource_leases
            SET heartbeat_at = ?, expires_at = ?, ttl_sec = ?,
                task = ?, project = ?, pid = ?, meta_json = ?
            WHERE lease_id = ?
            """,
            (
                current,
                new_exp,
                int(payload.ttl_sec),
                new_task,
                new_proj,
                new_pid,
                json.dumps(merged_meta, ensure_ascii=False),
                str(existing["lease_id"]),
            ),
        )
        await _insert_lease_event(
            db,
            lease_id=str(existing["lease_id"]),
            resource_key=payload.resource_key,
            action="renew",
            actor=payload.holder,
            detail={"reused": True, "ttl_sec": int(payload.ttl_sec), "caller_node": caller_node},
            ts=current,
        )
        if commit:
            await db.commit()

        async with db.execute(
            "SELECT * FROM resource_leases WHERE lease_id = ?",
            (str(existing["lease_id"]),),
        ) as cur:
            updated_row = await cur.fetchone()
        assert updated_row is not None
        return {
            "ok": True,
            "reused": True,
            "lease": _row_to_lease_record(updated_row, current).model_dump(),
        }

    # 2. 前置插件守卫与未租约高显存占卡防撞检查
    guard_denial = denials_map.get(payload.resource_key)
    if guard_denial is not None:
        denial_detail = guard_denial.get("detail") or {"code": "LEASE_GUARD_REJECTED", "message": "Blocked by lease guard"}
        denial_status = int(guard_denial.get("status_code") or status.HTTP_409_CONFLICT)
        if commit:
            await _insert_lease_event(
                db,
                lease_id="none",
                resource_key=payload.resource_key,
                action="conflict",
                actor=payload.holder,
                detail={"reason": denial_detail.get("code", "LEASE_GUARD_REJECTED"), "guard": denial_detail},
                ts=current,
            )
            await db.commit()
        raise HTTPException(status_code=denial_status, detail=denial_detail)

    if gpu_parsed is not None and not payload.allow_shared_gpu:
        gpu_node, gpu_idx = gpu_parsed
        busy_gpu = await _check_unleased_gpu_busy(
            db,
            target_node=gpu_node,
            gpu_idx=gpu_idx,
            now=current,
        )
        if busy_gpu is not None:
            if commit:
                await _insert_lease_event(
                    db,
                    lease_id="none",
                    resource_key=payload.resource_key,
                    action="conflict",
                    actor=payload.holder,
                    detail={"reason": "UNLEASED_GPU_BUSY", "gpu": busy_gpu},
                    ts=current,
                )
                await db.commit()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "UNLEASED_GPU_BUSY",
                    "message": (
                        f"{gpu_node} GPU {gpu_idx} 当前已用显存 {busy_gpu['mem_used_mb']:.0f} MiB "
                        f"（超过未租约拦截阈值 {UNLEASED_GPU_BUSY_MEM_MB:.0f} MiB），请避让或明确使用 --allow-shared"
                    ),
                    "gpu": busy_gpu,
                },
            )

    # 3. 签发新租约并写审计日志
    lease_id = f"lse_{uuid4().hex[:16]}"
    expires_at = current + int(payload.ttl_sec)
    await db.execute(
        """
        INSERT INTO resource_leases (
            lease_id, resource_key, target_node, caller_node, holder,
            agent_kind, project, task, pid, status, ttl_sec,
            acquired_at, heartbeat_at, expires_at, released_at, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, NULL, ?)
        """,
        (
            lease_id,
            payload.resource_key,
            target_node,
            caller_node,
            payload.holder,
            payload.agent_kind,
            payload.project,
            payload.task,
            payload.pid,
            int(payload.ttl_sec),
            current,
            current,
            expires_at,
            json.dumps(payload.meta or {}, ensure_ascii=False),
        ),
    )
    await _insert_lease_event(
        db,
        lease_id=lease_id,
        resource_key=payload.resource_key,
        action="acquire",
        actor=payload.holder,
        detail={
            "caller_node": caller_node,
            "target_node": target_node,
            "agent_kind": payload.agent_kind,
            "project": payload.project,
            "task": payload.task,
            "pid": payload.pid,
            "ttl_sec": int(payload.ttl_sec),
        },
        ts=current,
    )
    if commit:
        await db.commit()

    async with db.execute(
        "SELECT * FROM resource_leases WHERE lease_id = ?",
        (lease_id,),
    ) as cur:
        created_row = await cur.fetchone()
    assert created_row is not None
    return {
        "ok": True,
        "reused": False,
        "lease": _row_to_lease_record(created_row, current).model_dump(),
    }


async def acquire_lease_impl(
    request: Request,
    payload: LeaseAcquireRequest,
    *,
    caller_node: str,
) -> dict[str, Any]:
    """原子申请（或同持有人幂等续期）指定资源的互斥租约。"""
    db: aiosqlite.Connection = request.app.state.db
    lock = get_lease_lock(request)

    now_pre = int(time.time())
    guard_denials = await evaluate_lease_guards(
        request,
        [
            {
                "resource_key": payload.resource_key,
                "target_node": (payload.target_node or "").strip() or infer_target_node_from_key(payload.resource_key),
                "holder": payload.holder,
                "caller_node": caller_node,
                "allow_shared_gpu": payload.allow_shared_gpu,
            }
        ],
        now=now_pre,
    )
    async with lock:
        async with acquire_db_write_lock(db):
            now = int(time.time())
            return await acquire_lease_on_conn(
                db,
                request,
                payload,
                caller_node=caller_node,
                now=now,
                guard_denials=guard_denials,
                commit=True,
            )


async def renew_lease_impl(
    request: Request,
    lease_id: str,
    payload: LeaseRenewRequest,
    *,
    caller_node: str,
) -> dict[str, Any]:
    """续期活跃租约（校验持有人或发起节点身份一致）。"""
    db: aiosqlite.Connection = request.app.state.db
    lock = get_lease_lock(request)
    async with lock:
        async with acquire_db_write_lock(db):
            now = int(time.time())
            expired_cnt = await expire_stale_leases(db, now=now)
            async with db.execute(
                "SELECT * FROM resource_leases WHERE lease_id = ?",
                (lease_id,),
            ) as cur:
                row = await cur.fetchone()

            if row is None:
                if expired_cnt:
                    await db.commit()
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lease not found")

            if str(row["status"]) != "active" or int(row["expires_at"]) <= now:
                if expired_cnt:
                    await db.commit()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "LEASE_NOT_ACTIVE",
                        "message": f"租约 {lease_id} 状态为 {row['status']}，不可续期",
                        "lease": _row_to_lease_record(row, now).model_dump(),
                    },
                )

            if payload.holder is not None:
                if payload.holder != str(row["holder"]):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={"code": "HOLDER_MISMATCH", "message": "Holder does not match active lease"},
                    )
            elif caller_node != str(row["caller_node"]):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "NODE_MISMATCH", "message": "Caller node does not own lease"},
                )

            ttl = int(payload.ttl_sec) if payload.ttl_sec is not None else int(row["ttl_sec"])
            new_exp = now + ttl
            await db.execute(
                """
                UPDATE resource_leases
                SET heartbeat_at = ?, expires_at = ?, ttl_sec = ?
                WHERE lease_id = ?
                """,
                (now, new_exp, ttl, lease_id),
            )
            await _insert_lease_event(
                db,
                lease_id=lease_id,
                resource_key=str(row["resource_key"]),
                action="renew",
                actor=payload.holder or caller_node,
                detail={"ttl_sec": ttl, "caller_node": caller_node},
                ts=now,
            )
            await db.commit()

            async with db.execute(
                "SELECT * FROM resource_leases WHERE lease_id = ?",
                (lease_id,),
            ) as cur:
                updated = await cur.fetchone()
            assert updated is not None
            return {"ok": True, "lease": _row_to_lease_record(updated, now).model_dump()}


async def release_lease_impl(
    request: Request,
    lease_id: str,
    payload: LeaseReleaseRequest,
    *,
    actor: str,
    caller_node: str,
    is_admin: bool = False,
) -> dict[str, Any]:
    """释放（或管理员强制收回）指定租约。"""
    db: aiosqlite.Connection = request.app.state.db
    lock = get_lease_lock(request)
    async with lock:
        async with acquire_db_write_lock(db):
            now = int(time.time())
            expired_cnt = await expire_stale_leases(db, now=now)
            async with db.execute(
                "SELECT * FROM resource_leases WHERE lease_id = ?",
                (lease_id,),
            ) as cur:
                row = await cur.fetchone()

            if row is None:
                if expired_cnt:
                    await db.commit()
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lease not found")

            cur_status = str(row["status"])
            if cur_status != "active":
                if expired_cnt:
                    await db.commit()
                return {
                    "ok": True,
                    "already_closed": True,
                    "lease": _row_to_lease_record(row, now).model_dump(),
                }

            holder_matches = payload.holder is not None and payload.holder == str(row["holder"])
            node_matches = caller_node == str(row["caller_node"]) and payload.holder is None
            if not (is_admin or payload.force or holder_matches or node_matches):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "HOLDER_MISMATCH",
                        "message": "只能由原持有人释放租约，或由管理员/强制模式收回",
                    },
                )

            new_status = "force_released" if (payload.force or (is_admin and not holder_matches)) else "released"
            action = "force_release" if new_status == "force_released" else "release"
            await db.execute(
                """
                UPDATE resource_leases
                SET status = ?, released_at = ?
                WHERE lease_id = ?
                """,
                (new_status, now, lease_id),
            )
            await _insert_lease_event(
                db,
                lease_id=lease_id,
                resource_key=str(row["resource_key"]),
                action=action,
                actor=payload.holder or actor,
                detail={
                    "caller_node": caller_node,
                    "is_admin": is_admin,
                    "force": payload.force,
                    "reason": payload.reason,
                },
                ts=now,
            )
            await db.commit()

            async with db.execute(
                "SELECT * FROM resource_leases WHERE lease_id = ?",
                (lease_id,),
            ) as cur:
                updated = await cur.fetchone()
            assert updated is not None
            return {
                "ok": True,
                "already_closed": False,
                "lease": _row_to_lease_record(updated, now).model_dump(),
            }


async def list_leases_impl(
    request: Request,
    *,
    node_id: str | None = None,
    resource_key: str | None = None,
    include_inactive: bool = False,
    limit: int = 100,
) -> dict[str, Any]:
    """查询当前（或包含历史）资源租约列表。"""
    db: aiosqlite.Connection = request.app.state.db
    lock = get_lease_lock(request)
    now = int(time.time())

    async with lock:
        async with acquire_db_write_lock(db):
            now = int(time.time())
            if await expire_stale_leases(db, now=now) > 0:
                await db.commit()

    clauses: list[str] = []
    params: list[Any] = []
    if not include_inactive:
        clauses.append("status = 'active' AND expires_at > ?")
        params.append(now)
    if node_id:
        clauses.append("target_node = ?")
        params.append(node_id.strip())
    if resource_key:
        clauses.append("resource_key = ?")
        params.append(resource_key.strip())

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(max(1, min(int(limit), 500)))

    async with read_db_scope(db) as rdb:
        async with rdb.execute(
            f"""
            SELECT * FROM resource_leases
            {where_sql}
            ORDER BY acquired_at DESC
            LIMIT ?
            """,
            tuple(params),
        ) as cur:
            rows = await cur.fetchall()

    return {
        "server_time": now,
        "leases": [_row_to_lease_record(r, now).model_dump() for r in rows],
    }


async def build_lease_overview(request: Request) -> dict[str, Any]:
    """聚合全矩阵节点状态、实时 GPU 可用性、活跃租约及可选外部守卫态势。"""
    db: aiosqlite.Connection = request.app.state.db
    lock = get_lease_lock(request)
    now = int(time.time())

    async with lock:
        async with acquire_db_write_lock(db):
            now = int(time.time())
            if await expire_stale_leases(db, now=now) > 0:
                await db.commit()

    async with read_db_scope(db) as rdb:
        async with rdb.execute(
            "SELECT * FROM resource_leases WHERE status = 'active' AND expires_at > ? ORDER BY acquired_at DESC",
            (now,),
        ) as cur:
            lease_rows = await cur.fetchall()
        active_leases = [_row_to_lease_record(r, now) for r in lease_rows]
        lease_by_key = {l.resource_key: l.model_dump() for l in active_leases}

        async with rdb.execute("SELECT * FROM nodes ORDER BY sort_order, id") as cur:
            node_rows = await cur.fetchall()

    gpu_overrides, colab_summary, external_reservations = await _collect_guard_overview_annotations(
        request,
        now=now,
    )

    async with db.execute(
        """
        SELECT run_key, node_id, project, series, run_id, title, pid, step, total_steps, updated_at
        FROM runs
        WHERE status = 'running'
        ORDER BY updated_at DESC
        """
    ) as cur:
        run_rows = await cur.fetchall()
    runs_by_node: dict[str, list[dict[str, Any]]] = {}
    for rr in run_rows:
        runs_by_node.setdefault(str(rr["node_id"]), []).append(
            {
                "run_key": str(rr["run_key"]),
                "project": str(rr["project"]),
                "series": str(rr["series"]),
                "run_id": str(rr["run_id"]),
                "title": str(rr["title"]),
                "pid": rr["pid"],
                "step": int(rr["step"]),
                "total_steps": rr["total_steps"],
                "updated_at": int(rr["updated_at"]),
            }
        )

    nodes_out: list[dict[str, Any]] = []
    for row in node_rows:
        nid = str(row["id"])
        nstatus = str(row["status"])
        last_seen = row["last_seen_at"]
        is_online = nstatus in ("online", "stale")

        payload: dict[str, Any] = {}
        if row["latest_payload_json"]:
            try:
                parsed = json.loads(row["latest_payload_json"])
                if isinstance(parsed, dict):
                    payload = parsed
            except (ValueError, TypeError):
                payload = {}

        cpu_pct = payload.get("cpu", {}).get("usage_pct") if isinstance(payload.get("cpu"), dict) else None
        mem_d = payload.get("memory") if isinstance(payload.get("memory"), dict) else {}
        mem_used_gb = (
            round(float(mem_d["used_bytes"]) / float(1024 ** 3), 2)
            if isinstance(mem_d.get("used_bytes"), (int, float))
            else None
        )
        mem_total_gb = (
            round(float(mem_d["total_bytes"]) / float(1024 ** 3), 2)
            if isinstance(mem_d.get("total_bytes"), (int, float))
            else None
        )

        gpus_raw = payload.get("gpus") if isinstance(payload.get("gpus"), list) else []
        gpus_out: list[dict[str, Any]] = []
        for gpu in gpus_raw:
            if not isinstance(gpu, dict):
                continue
            g_idx = int(gpu.get("index", 0))
            mem_used_mb = float(gpu.get("mem_used_mb") or 0.0)
            mem_total_mb = float(gpu.get("mem_total_mb") or 0.0)
            rkey = f"gpu:{nid}:{g_idx}"
            matched_lease = lease_by_key.get(rkey)
            override = gpu_overrides.get(rkey) or {}
            ext_resv = override.get("reservation")
            ext_is_self = bool(override.get("is_self", False))
            ext_avail = override.get("availability")

            if not is_online:
                avail = "OFFLINE"
            elif matched_lease is not None:
                avail = "LEASED"
            elif ext_avail == "BOOKED_EXTERNAL" and not ext_is_self:
                avail = "BOOKED_EXTERNAL"
            elif mem_used_mb >= UNLEASED_GPU_BUSY_MEM_MB:
                avail = "UNLEASED_BUSY"
            else:
                avail = "FREE"

            gpus_out.append(
                {
                    "index": g_idx,
                    "resource_key": rkey,
                    "name": gpu.get("name"),
                    "util_pct": gpu.get("util_pct"),
                    "mem_used_mb": round(mem_used_mb, 1),
                    "mem_total_mb": round(mem_total_mb, 1),
                    "processes": gpu.get("processes") or [],
                    "lease": matched_lease,
                    "gpubook_reservation": ext_resv,
                    "gpubook_is_self": ext_is_self,
                    "availability": avail,
                }
            )

        node_leases = [l.model_dump() for l in active_leases if l.target_node == nid]
        nodes_out.append(
            {
                "id": nid,
                "slot_code": str(row["slot_code"]),
                "display_name": str(row["display_name"]),
                "role": str(row["role"]),
                "status": nstatus,
                "last_seen_at": last_seen,
                "cpu_pct": cpu_pct,
                "mem_used_gb": mem_used_gb,
                "mem_total_gb": mem_total_gb,
                "gpus": gpus_out,
                "node_leases": node_leases,
                "active_runs": runs_by_node.get(nid, []),
            }
        )

    return LeaseOverviewResponse(
        server_time=now,
        active_leases=active_leases,
        nodes=nodes_out,
        colab_summary=colab_summary,
        external_reservations=external_reservations,
    ).model_dump()


# ==================== /ingest/v1/leases/* (节点 Token 鉴权) ====================


@ingest_leases_router.get("")
async def ingest_list_leases(
    request: Request,
    node_id: str | None = Query(default=None),
    resource_key: str | None = Query(default=None),
    include_inactive: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
    _node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await list_leases_impl(
        request,
        node_id=node_id,
        resource_key=resource_key,
        include_inactive=include_inactive,
        limit=limit,
    )


@ingest_leases_router.get("/overview")
async def ingest_lease_overview(
    request: Request,
    _node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await build_lease_overview(request)


@ingest_leases_router.post("/acquire")
async def ingest_acquire_lease(
    payload: LeaseAcquireRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await acquire_lease_impl(
        request,
        payload,
        caller_node=str(node_row["id"]),
    )


@ingest_leases_router.post("/{lease_id}/renew")
async def ingest_renew_lease(
    lease_id: str,
    payload: LeaseRenewRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await renew_lease_impl(
        request,
        lease_id,
        payload,
        caller_node=str(node_row["id"]),
    )


@ingest_leases_router.post("/{lease_id}/release")
async def ingest_release_lease(
    lease_id: str,
    payload: LeaseReleaseRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    caller_node = str(node_row["id"])
    return await release_lease_impl(
        request,
        lease_id,
        payload,
        actor=caller_node,
        caller_node=caller_node,
        is_admin=False,
    )


# ==================== /api/v1/leases/* (管理员代理鉴权) ====================


@api_leases_router.get("")
async def api_list_leases(
    request: Request,
    node_id: str | None = Query(default=None),
    resource_key: str | None = Query(default=None),
    include_inactive: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    return await list_leases_impl(
        request,
        node_id=node_id,
        resource_key=resource_key,
        include_inactive=include_inactive,
        limit=limit,
    )


@api_leases_router.get("/overview")
async def api_lease_overview(
    request: Request,
    _user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    return await build_lease_overview(request)


@api_leases_router.post("/{lease_id}/release")
async def api_release_lease(
    lease_id: str,
    payload: LeaseReleaseRequest,
    request: Request,
    user_email: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    return await release_lease_impl(
        request,
        lease_id,
        payload,
        actor=user_email,
        caller_node="web",
        is_admin=True,
    )
