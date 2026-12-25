"""统一 AI 模型订阅额度汇聚、按账号去重、告警联动与 Swarm 四角色智能分配建议引擎。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from typing import Any

import aiosqlite
from fastapi import APIRouter, Depends, Query, Request

from .auth import require_agent_node, require_proxy_user
from .db import acquire_db_write_lock
from .ingest import _collect_cluster_snapshot
from .model_policy import (
    catalog_supports_model,
    check_keyword_model_guards,
    detect_llm_research_keyword,
    extract_reasoning_tier,
    filter_and_expand_catalog_models,
    get_blocked_models_for_text,
    get_opus56_warning,
    get_role_model_presets,
    identify_approved_base_model,
    use_models_config_for_db,
)
from .models import AiQuotaAlertLevel, AiQuotaState, AiQuotaSyncRequest, SwarmModelFamily
from .state import emit_alert_event
from .ws import ConnectionManager

WARN_REMAINING_PCT = 15.0
CRIT_REMAINING_PCT = 3.0
DAEMON_ONLINE_TTL_SEC = 120
CORE_SWARM_PROVIDERS = ("antigravity", "codex", "claude")

_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_SECRET_TOKEN_RE = re.compile(r"(?i)(sk-[a-z0-9_-]{12,}|mx_[a-f0-9]{16,}|ya29\.[a-z0-9._-]+|eyJ[a-zA-Z0-9_-]{15,})")

ingest_quotas_router = APIRouter(prefix="/ingest/v1/quotas", tags=["quotas-ingest"])
api_quotas_router = APIRouter(prefix="/api/v1/quotas", tags=["quotas-api"])


def canonicalize_provider(raw: str) -> str:
    s = (raw or "").strip().lower()
    if s in ("antigravity", "agy", "neon", "gemini", "google"):
        return "antigravity"
    if s in ("codex", "openai", "astra", "chatgpt"):
        return "codex"
    if s in ("claude", "anthropic", "claude-code"):
        return "claude"
    if s in ("copilot", "github-copilot"):
        return "copilot"
    return re.sub(r"[^a-z0-9_-]", "", s) or "other"


def provider_to_family(provider: str) -> SwarmModelFamily:
    p = canonicalize_provider(provider)
    if p == "antigravity":
        return "gemini"
    if p == "codex":
        return "codex"
    if p == "claude":
        return "claude"
    return "other"


def mask_account_label(raw: str, fallback: str = "") -> str:
    """防御性脱敏：确保存入 SQLite 与发往前端的任意文本绝不含内嵌明文邮箱或 Token。"""
    s = _SECRET_TOKEN_RE.sub("[REDACTED]", (raw or "").strip())
    if not s:
        return fallback

    def _mask_email_match(m: re.Match[str]) -> str:
        user, domain = m.group(1), m.group(2)
        if "•" in user or "*" in user:
            return m.group(0)
        prefix = user[:2] if len(user) > 2 else user[:1]
        return f"{prefix}•••@{domain}"

    s = _EMAIL_RE.sub(_mask_email_match, s)
    return s[:120]


def format_reset_countdown_zh(reset_at: int | None, now: int) -> str:
    if not reset_at or reset_at <= now:
        return "即将重置"
    rem = int(reset_at - now)
    days = rem // 86400
    hours = (rem % 86400) // 3600
    mins = (rem % 3600) // 60
    if days > 0:
        return f"{days}d {hours}h 后重置"
    if hours > 0:
        return f"{hours}h {mins}m 后重置"
    return f"{max(1, mins)}m 后重置"


def _is_generic_label(label: str, provider: str) -> bool:
    s = (label or "").strip().lower()
    return not s or s in (
        provider.lower(),
        "antigravity",
        "gemini",
        "claude",
        "claude pro",
        "codex",
        "github copilot",
        "copilot",
        "default",
    )


def _safe_json(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        val = json.loads(raw)
        return val if type(val) is type(default) else default
    except (ValueError, TypeError):
        return default


def compute_effective_window_metrics(
    windows: list[dict[str, Any]],
) -> tuple[float | None, int | None, float | None]:
    """计算主模型组最低有效剩余百分比、最近关联重置时间、以及 AGY 3P 附属组剩余百分比。"""
    primary_pcts: list[float] = []
    primary_resets: list[int] = []
    agy_3p_pcts: list[float] = []

    for w in windows:
        if w.get("disabled"):
            continue
        rem = w.get("remaining_pct")
        if rem is None:
            continue
        pct = max(0.0, min(100.0, float(rem)))
        grp = str(w.get("group_name") or "").lower()
        wid = str(w.get("id") or "").lower()
        if "3p" in wid or ("claude" in grp and "gpt" in grp):
            agy_3p_pcts.append(pct)
            continue
        primary_pcts.append(pct)
        rst = w.get("reset_at")
        if isinstance(rst, (int, float)) and int(rst) > 0:
            primary_resets.append(int(rst))

    eff_pct = round(min(primary_pcts), 2) if primary_pcts else None
    nearest_rst = min(primary_resets) if primary_resets else None
    eff_3p = round(min(agy_3p_pcts), 2) if agy_3p_pcts else None
    return eff_pct, nearest_rst, eff_3p


def classify_quota_state(
    raw_state: str,
    effective_pct: float | None,
) -> tuple[AiQuotaState, AiQuotaAlertLevel]:
    st = (raw_state or "ready").strip().lower()
    if st == "paused":
        return "paused", "warn"
    if effective_pct is None:
        if st in ("absent", "unavailable", "unknown", "not_fetched"):
            return "unknown", "nodata"
        return "unknown", "nodata"
    if effective_pct <= 0.05:
        return "exhausted", "crit"
    if effective_pct < CRIT_REMAINING_PCT:
        return "low_quota", "crit"
    if effective_pct < WARN_REMAINING_PCT:
        return "low_quota", "warn"
    return "ready", "ok"


def _merge_windows(
    existing_windows: list[dict[str, Any]],
    incoming_windows: list[dict[str, Any]],
    incoming_source: str,
) -> list[dict[str, Any]]:
    """融合本地详细窗口（含 AGY 3P 组）与 AI Hub 快照窗口，保留最新剩余比例并保留附属组。"""
    if not incoming_windows:
        return existing_windows
    if not existing_windows:
        return incoming_windows

    # 若 incoming 来自 ai_hub（不含 3p-weekly），保留 existing 中较新的 3p 附属桶
    has_incoming_3p = any(
        "3p" in str(w.get("id") or "").lower()
        or ("claude" in str(w.get("group_name") or "").lower() and "gpt" in str(w.get("group_name") or "").lower())
        for w in incoming_windows
    )
    out = list(incoming_windows)
    if not has_incoming_3p and incoming_source == "ai_hub":
        for ew in existing_windows:
            wid = str(ew.get("id") or "").lower()
            grp = str(ew.get("group_name") or "").lower()
            if "3p" in wid or ("claude" in grp and "gpt" in grp):
                out.append(ew)
    return out


async def _sync_catalog_quota_status(
    db: aiosqlite.Connection,
    *,
    node_id: str,
    provider: str,
    label: str,
    state: AiQuotaState,
    effective_pct: float | None,
    nearest_reset_at: int | None,
    now: int,
) -> None:
    """将实时额度状态自动反写至 swarm_node_models，防止 Swarm 向 <3% 或 paused 节点盲目派单。"""
    is_blocked = state in ("paused", "exhausted") or (
        effective_pct is not None and effective_pct < CRIT_REMAINING_PCT
    )
    cat_status = "quota_exhausted" if is_blocked else "available"

    parts: list[str] = []
    if label and not _is_generic_label(label, provider):
        parts.append(label)
    if state == "paused":
        parts.append("暂停(paused)")
    elif effective_pct is not None:
        parts.append(f"剩余 {effective_pct:.1f}%")
        if effective_pct < CRIT_REMAINING_PCT and nearest_reset_at:
            parts.append(format_reset_countdown_zh(nearest_reset_at, now))
    quota_note = " · ".join(parts)[:240] if parts else None

    # 仅更新非 attach 后台驱动的可用性（交互 attach 会话本身由用户直接控制，只更新 quota_note 供查看）
    await db.execute(
        """
        UPDATE swarm_node_models
        SET status = CASE WHEN driver = 'attach' THEN status ELSE ? END,
            quota_note = COALESCE(?, quota_note)
        WHERE node_id = ? AND provider = ?
        """,
        (cat_status, quota_note, node_id, provider),
    )


async def get_node_provider_quota_guard(
    db: aiosqlite.Connection,
    *,
    node_id: str,
    provider: str,
    model_id: str = "",
) -> dict[str, Any] | None:
    """查询指定 (node_id, provider) 当前绑定的额度快照，供 Swarm 选路与事前防踩空拦截使用。"""
    prov = canonicalize_provider(provider)
    async with db.execute(
        """
        SELECT b.node_id, b.provider, b.node_state, b.paseo_ready, b.cli_ready,
               a.account_id, a.label, a.plan, a.state AS account_state,
               a.effective_remaining_pct, a.nearest_reset_at, a.windows_json
        FROM ai_quota_node_bindings b
        JOIN ai_quota_accounts a ON a.account_id = b.account_id
        WHERE b.node_id = ? AND b.provider = ?
        """,
        (node_id, prov),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None

    windows = _safe_json(row["windows_json"], [])
    eff_pct, nearest_rst, eff_3p = compute_effective_window_metrics(windows)
    if eff_pct is None and row["effective_remaining_pct"] is not None:
        eff_pct = float(row["effective_remaining_pct"])
    if nearest_rst is None and row["nearest_reset_at"] is not None:
        nearest_rst = int(row["nearest_reset_at"])

    # 若显式请求 antigravity 内部的第三方模型（如 antigravity/claude-opus-5-5-high），同时检查 3p 桶
    m_low = (model_id or "").lower()
    if prov == "antigravity" and eff_3p is not None and any(k in m_low for k in ("claude", "gpt", "sonnet", "opus")):
        eff_pct = min(eff_pct, eff_3p) if eff_pct is not None else eff_3p

    paused = str(row["node_state"]) == "paused" or str(row["account_state"]) == "paused"
    exhausted = paused or (eff_pct is not None and eff_pct < CRIT_REMAINING_PCT)
    return {
        "node_id": str(row["node_id"]),
        "provider": prov,
        "account_id": str(row["account_id"]),
        "label": str(row["label"]),
        "plan": str(row["plan"]),
        "paused": paused,
        "exhausted": exhausted,
        "remaining_pct": eff_pct,
        "nearest_reset_at": nearest_rst,
    }


async def sync_ai_quotas_impl(
    request: Request,
    payload: AiQuotaSyncRequest,
    *,
    caller_node: str,
) -> dict[str, Any]:
    """幂等写入并按订阅账号自动去重融合多源（paseo / agy / matrix-ai-hub）额度快照。"""
    db: aiosqlite.Connection = request.app.state.db
    settings = request.app.state.settings
    ws_manager: ConnectionManager | None = getattr(request.app.state, "ws_manager", None)
    quota_lock: asyncio.Lock | None = getattr(request.app.state, "quota_lock", None)
    if quota_lock is None:
        quota_lock = asyncio.Lock()
        request.app.state.quota_lock = quota_lock
    async with quota_lock:
        async with acquire_db_write_lock(db):
            now = int(time.time())
            return await _sync_ai_quotas_locked(
                request,
                db,
                settings,
                ws_manager,
                payload,
                caller_node=caller_node,
                now=now,
            )


async def _sync_ai_quotas_locked(
    request: Request,
    db: aiosqlite.Connection,
    settings: Any,
    ws_manager: ConnectionManager | None,
    payload: AiQuotaSyncRequest,
    *,
    caller_node: str,
    now: int,
) -> dict[str, Any]:

    async with db.execute("SELECT id, display_name, slot_code FROM nodes") as cur:
        node_rows = {str(r["id"]): dict(r) for r in await cur.fetchall()}

    alert_events_to_broadcast = []
    touched_accounts: set[str] = set()

    for item in payload.items:
        prov = canonicalize_provider(item.provider)
        fam = provider_to_family(prov)
        target_node = (item.node_id or caller_node).strip()
        raw_state_in = (item.state or "ready").strip().lower()
        checked_ts = int(item.checked_at) if item.checked_at and item.checked_at > 0 else now

        fallback_label = f"{prov.capitalize()} ({item.plan})" if item.plan else prov.capitalize()
        masked_lbl = mask_account_label(item.label, fallback=fallback_label)

        # 1. 解析去重后的规范化 account_id：
        #    若同 (target_node, prov) 已存在绑定且标签一致（或新旧任一为通用标签），复用已有规范 account_id，
        #    确保 ai_hub 的 neon-xxx / codex-xxx 与本地 paseo / agy CLI 探测自动融合为同一张订阅卡片！
        incoming_acc_id = re.sub(r"[^a-zA-Z0-9:._-]", "", (item.account_id or "").strip())[:96]
        is_canonical_hub_id = bool(
            incoming_acc_id
            and incoming_acc_id.startswith(("codex-", "neon-", "antigravity-", "claude-"))
            and item.source == "ai_hub"
        )

        async with db.execute(
            """
            SELECT b.account_id, b.paseo_ready, a.label
            FROM ai_quota_node_bindings b
            JOIN ai_quota_accounts a ON a.account_id = b.account_id
            WHERE b.node_id = ? AND b.provider = ?
            """,
            (target_node, prov),
        ) as cur:
            existing_binding = await cur.fetchone()

        resolved_acc_id = incoming_acc_id
        if is_canonical_hub_id:
            resolved_acc_id = incoming_acc_id
            # 若此前本地 CLI 先创建了临时 ID，且旧临时账号仅绑定当前节点，迁移并清理孤儿临时卡
            if existing_binding and str(existing_binding["account_id"]) != resolved_acc_id:
                old_id = str(existing_binding["account_id"])
                async with db.execute(
                    "SELECT COUNT(*) AS cnt FROM ai_quota_node_bindings WHERE account_id = ? AND NOT (node_id = ? AND provider = ?)",
                    (old_id, target_node, prov),
                ) as cur2:
                    cnt_row = await cur2.fetchone()
                if cnt_row and int(cnt_row["cnt"]) == 0:
                    # 将旧卡中的 balances / 3p 窗口迁移合并后再删旧卡
                    async with db.execute("SELECT * FROM ai_quota_accounts WHERE account_id = ?", (old_id,)) as cur3:
                        orphan_acc = await cur3.fetchone()
                    if orphan_acc is not None and not item.balances:
                        old_bals = _safe_json(orphan_acc["balances_json"], [])
                        if old_bals:
                            item.balances = [
                                type(b)(**b) if not isinstance(b, dict) else b  # type: ignore[misc]
                                for b in []
                            ]
        elif existing_binding is not None:
            exist_lbl = str(existing_binding["label"] or "")
            if (
                exist_lbl == masked_lbl
                or _is_generic_label(masked_lbl, prov)
                or _is_generic_label(exist_lbl, prov)
            ):
                resolved_acc_id = str(existing_binding["account_id"])

        if not resolved_acc_id and not _is_generic_label(masked_lbl, prov):
            # 若另一台机器已用相同脱敏邮箱和档位注册过（且非空通用名），优先按 (provider, label, plan) 复用
            async with db.execute(
                "SELECT account_id FROM ai_quota_accounts WHERE provider = ? AND label = ? AND (plan = ? OR plan = '' OR ? = '') LIMIT 1",
                (prov, masked_lbl, item.plan.strip(), item.plan.strip()),
            ) as cur:
                by_lbl = await cur.fetchone()
            if by_lbl is not None:
                resolved_acc_id = str(by_lbl["account_id"])

        if not resolved_acc_id:
            seed = f"{prov}:{masked_lbl}:{target_node}"
            digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
            resolved_acc_id = f"{prov}-{digest}"

        async with db.execute(
            "SELECT * FROM ai_quota_accounts WHERE account_id = ?",
            (resolved_acc_id,),
        ) as cur:
            prev_acc = await cur.fetchone()

        in_windows = []
        for w in item.windows:
            wd = w.model_dump()
            wd["label"] = mask_account_label(str(wd.get("label") or ""))
            wd["group_name"] = mask_account_label(str(wd.get("group_name") or ""))
            in_windows.append(wd)
        in_balances = []
        for b in item.balances:
            bd = b.model_dump()
            bd["label"] = mask_account_label(str(bd.get("label") or ""))
            in_balances.append(bd)
        in_daily = [d.model_dump() for d in item.daily]

        prev_windows = _safe_json(prev_acc["windows_json"], []) if prev_acc else []
        prev_balances = _safe_json(prev_acc["balances_json"], []) if prev_acc else []
        prev_daily = _safe_json(prev_acc["daily_json"], []) if prev_acc else []
        prev_checked = int(prev_acc["checked_at"] or 0) if prev_acc else 0

        # 若旧缓存快照的时间戳早于库内已有的实时采样（防旧快照把刚跌破 <3% 的低额度覆盖回高值），保留更新的窗口数据
        if prev_acc is not None and prev_windows and checked_ts < prev_checked:
            merged_windows = _merge_windows(in_windows, prev_windows, str(prev_acc["source"]))
        else:
            merged_windows = _merge_windows(prev_windows, in_windows, item.source)
        merged_balances = in_balances if in_balances else prev_balances
        merged_daily = in_daily if in_daily else prev_daily
        merged_lifetime = (
            item.lifetime_tokens
            if item.lifetime_tokens is not None
            else (int(prev_acc["lifetime_tokens"]) if prev_acc and prev_acc["lifetime_tokens"] is not None else None)
        )
        merged_label = (
            masked_lbl
            if not _is_generic_label(masked_lbl, prov)
            else (str(prev_acc["label"]) if prev_acc and not _is_generic_label(str(prev_acc["label"]), prov) else masked_lbl)
        )
        merged_plan = mask_account_label(item.plan.strip()) or (str(prev_acc["plan"]) if prev_acc else "")
        eff_default_enabled = (
            bool(item.default_enabled)
            if prov != "copilot"
            else bool(item.default_enabled and item.plan.lower() not in ("", "free"))
        )
        if not item.default_enabled:
            eff_default_enabled = False

        eff_pct, nearest_rst, _ = compute_effective_window_metrics(merged_windows)
        q_state, _ = classify_quota_state(raw_state_in, eff_pct)
        merged_source = (
            "merged"
            if (prev_acc and str(prev_acc["source"]) not in ("", item.source))
            else item.source
        )

        await db.execute(
            """
            INSERT INTO ai_quota_accounts (
                account_id, provider, family, label, plan, state,
                effective_remaining_pct, nearest_reset_at,
                windows_json, balances_json, daily_json, lifetime_tokens,
                default_enabled, source, checked_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                provider = excluded.provider,
                family = excluded.family,
                label = excluded.label,
                plan = CASE WHEN excluded.plan != '' THEN excluded.plan ELSE ai_quota_accounts.plan END,
                state = excluded.state,
                effective_remaining_pct = excluded.effective_remaining_pct,
                nearest_reset_at = excluded.nearest_reset_at,
                windows_json = excluded.windows_json,
                balances_json = excluded.balances_json,
                daily_json = excluded.daily_json,
                lifetime_tokens = COALESCE(excluded.lifetime_tokens, ai_quota_accounts.lifetime_tokens),
                default_enabled = excluded.default_enabled,
                source = excluded.source,
                checked_at = MAX(ai_quota_accounts.checked_at, excluded.checked_at),
                updated_at = excluded.updated_at
            """,
            (
                resolved_acc_id,
                prov,
                fam,
                merged_label,
                merged_plan,
                q_state,
                eff_pct,
                nearest_rst,
                json.dumps(merged_windows, ensure_ascii=False),
                json.dumps(merged_balances, ensure_ascii=False),
                json.dumps(merged_daily, ensure_ascii=False),
                merged_lifetime,
                1 if eff_default_enabled else 0,
                merged_source,
                checked_ts,
                now,
            ),
        )

        eff_paseo = (
            int(bool(item.paseo_ready))
            if item.paseo_ready is not None
            else (int(existing_binding["paseo_ready"]) if existing_binding is not None else 0)
        )
        node_st = "paused" if raw_state_in == "paused" else (
            "absent" if raw_state_in == "absent" else q_state
        )

        await db.execute(
            """
            INSERT INTO ai_quota_node_bindings (
                node_id, provider, account_id, paseo_ready, cli_ready, node_state, note, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(node_id, provider) DO UPDATE SET
                account_id = excluded.account_id,
                paseo_ready = excluded.paseo_ready,
                cli_ready = excluded.cli_ready,
                node_state = excluded.node_state,
                note = COALESCE(excluded.note, ai_quota_node_bindings.note),
                updated_at = excluded.updated_at
            """,
            (
                target_node,
                prov,
                resolved_acc_id,
                eff_paseo,
                1 if item.cli_ready else 0,
                node_st,
                mask_account_label(item.note) if item.note else None,
                now,
            ),
        )

        await _sync_catalog_quota_status(
            db,
            node_id=target_node,
            provider=prov,
            label=merged_label,
            state=q_state,
            effective_pct=eff_pct,
            nearest_reset_at=nearest_rst,
            now=now,
        )
        touched_accounts.add(resolved_acc_id)

        # 核心 Swarm 三大提供商且已启用时，通过可选 alert_sink 回调通知下游告警系统
        if prov in CORE_SWARM_PROVIDERS and eff_default_enabled and target_node in node_rows:
            alert_sink = getattr(request.app.state, "alert_sink", None)
            changed = await emit_alert_event(
                alert_sink,
                "ai_quota",
                {
                    "db": db,
                    "settings": settings,
                    "node": node_rows[target_node],
                    "provider": prov,
                    "account_label": merged_label,
                    "remaining_pct": eff_pct,
                    "is_paused": (node_st == "paused"),
                    "warn_below_pct": WARN_REMAINING_PCT,
                    "crit_below_pct": CRIT_REMAINING_PCT,
                    "now": now,
                },
            )
            alert_events_to_broadcast.extend(changed)

    # 统一在全部绑定落库完成后执行一次无引用孤儿账号清理，避免循环中途误删其他节点绑定
    await db.execute(
        """
        DELETE FROM ai_quota_accounts
        WHERE account_id NOT IN (SELECT DISTINCT account_id FROM ai_quota_node_bindings)
        """
    )
    await db.commit()

    if alert_events_to_broadcast and ws_manager is not None and ws_manager.client_count > 0:
        cluster_dict, _ = await _collect_cluster_snapshot(request, target_node_id=caller_node)
        for ev in alert_events_to_broadcast:
            await ws_manager.broadcast(
                {
                    "type": "alert_event",
                    "event": ev,
                    "server_time": now,
                    "cluster": cluster_dict,
                }
            )

    overview = await build_ai_quota_overview(db, now=now)
    if ws_manager is not None:
        await ws_manager.broadcast(
            {
                "type": "swarm_event",
                "event": "quota_update",
                "swarm_id": "*",
                "server_time": now,
                "data": {"summary": overview["summary"]},
            }
        )
    return {
        "ok": True,
        "updated_accounts": len(touched_accounts),
        "overview": overview,
    }


async def build_subagent_recommendations(
    db: aiosqlite.Connection,
    *,
    home_node: str | None = None,
    repo_root: str = "",
    task_context: str = "",
    now: int | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """综合节点在线状态、swarmd 守护进程心跳、本地仓库可达性、大模型研究合规策略及实时订阅额度，生成四角色最优子代理分配建议。"""
    with use_models_config_for_db(db):
        return await _build_subagent_recommendations_scoped(
            db,
            home_node=home_node,
            repo_root=repo_root,
            task_context=task_context,
            now=now,
        )


async def _build_subagent_recommendations_scoped(
    db: aiosqlite.Connection,
    *,
    home_node: str | None = None,
    repo_root: str = "",
    task_context: str = "",
    now: int | None = None,
) -> tuple[list[dict[str, Any]], str]:
    current = int(time.time()) if now is None else now
    clean_repo = (repo_root or "").strip().rstrip("/")
    repo_basename = clean_repo.rsplit("/", 1)[-1] if clean_repo else ""
    ctx_str = f"{task_context} {repo_basename}"
    llm_research_kw = detect_llm_research_keyword(ctx_str)
    triggered_guards = get_blocked_models_for_text(ctx_str)
    blocked_model_tokens = {
        b.lower()
        for g in triggered_guards
        for b in (g.get("blocked_base_models") or [])
    }

    async with db.execute("SELECT id, role, status, last_seen_at FROM nodes") as cur:
        nodes_map = {str(r["id"]): dict(r) for r in await cur.fetchall()}

    async with db.execute("SELECT * FROM swarm_daemon_heartbeats") as cur:
        daemons_map: dict[str, dict[str, Any]] = {}
        for r in await cur.fetchall():
            age = current - int(r["last_poll_at"] or 0)
            daemons_map[str(r["node_id"])] = {
                "online": age <= DAEMON_ONLINE_TTL_SEC,
                "last_poll_at": int(r["last_poll_at"] or 0),
                "paseo_ready": bool(r["paseo_ready"]),
                "local_repos": _safe_json(r["local_repos_json"], []),
            }

    async with db.execute("SELECT * FROM swarm_node_models WHERE driver != 'attach'") as cur:
        catalog_rows = [dict(r) for r in await cur.fetchall()]

    async with db.execute(
        """
        SELECT b.node_id, b.provider, b.paseo_ready, b.cli_ready, b.node_state,
               a.account_id, a.label, a.plan, a.state AS account_state,
               a.effective_remaining_pct, a.nearest_reset_at
        FROM ai_quota_node_bindings b
        JOIN ai_quota_accounts a ON a.account_id = b.account_id
        """
    ) as cur:
        quota_by_node_prov: dict[tuple[str, str], dict[str, Any]] = {}
        for r in await cur.fetchall():
            quota_by_node_prov[(str(r["node_id"]), str(r["provider"]))] = dict(r)

    active_presets = get_role_model_presets()
    author_fallback = active_presets.get("author") or []
    role_specs: list[tuple[str, str, list[tuple[str, str]]]] = [
        (
            "author",
            "主执行 (Primary Executor)",
            [(p, m) for p, m, _ in (active_presets.get("author") or author_fallback)],
        ),
        (
            "sub-author",
            "副执行 / 调研 (Secondary / Researcher)",
            [(p, m) for p, m, _ in (active_presets.get("sub-author") or author_fallback)],
        ),
        (
            "verifier",
            "主代码审查 (Code Verifier)",
            [(p, m) for p, m, _ in (active_presets.get("verifier") or author_fallback)],
        ),
        (
            "visual-verifier",
            "主视觉审查 (Visual Verifier)",
            [(p, m) for p, m, _ in (active_presets.get("visual-verifier") or author_fallback)],
        ),
    ]

    # catalog 索引: (node_id, provider) -> 按驱动优先级排序的可用白名单条目列表 (paseo > cli)
    # 这样当 paseo 0.21.4 仅支持 opus-5-5 而同机 cli 支持 opus-5-6 时，opus-5-6 能自动精准命中 cli 驱动而不被 paseo 覆盖丢失！
    cats_by_np: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for cr in catalog_rows:
        prov_norm = canonicalize_provider(str(cr["provider"]))
        raw_cat_models = _safe_json(cr["models_json"], [])
        clean_default, clean_models = filter_and_expand_catalog_models(
            prov_norm,
            raw_cat_models,
            str(cr["default_model"] or ""),
        )
        if prov_norm in CORE_SWARM_PROVIDERS and not clean_models:
            continue
        cr_clean = dict(cr)
        cr_clean["default_model"] = clean_default
        cr_clean["clean_models"] = clean_models
        key = (str(cr["node_id"]), prov_norm)
        cats_by_np.setdefault(key, []).append(cr_clean)

    for (nid_k, _prov_k), np_list in cats_by_np.items():
        d_meta_k = daemons_map.get(nid_k)
        node_paseo_ok = bool(d_meta_k and d_meta_k.get("online") and d_meta_k.get("paseo_ready"))
        if node_paseo_ok:
            np_list.sort(key=lambda item: 0 if str(item["driver"]) == "paseo" else 1)
        else:
            np_list.sort(key=lambda item: 0 if str(item["driver"]) in ("cli", "agy_ls") else 1)

    all_known_nodes = sorted(
        set(nodes_map.keys())
        | {k[0] for k in cats_by_np.keys()}
        | {k[0] for k in quota_by_node_prov.keys()}
    )

    recommendations: list[dict[str, Any]] = []
    md_lines = [
        "#### 实时额度感知 · 子代理智能分配建议（models.yaml 策略 + 高强度推理挡位）",
        "",
        f"> {get_opus56_warning()}",
        "",
        "| 角色定位 | 推荐节点 / 驱动 | 推荐模型（含推理挡位） | 绑定订阅 / 剩余额度 | 分配依据与避坑提示 |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]

    for role_key, role_label, raw_preset_chain in role_specs:
        # 命中 models.yaml keyword_model_guards（含 opus56_llm_research_guard）时严格剔除受限模型，绝不回填被禁模型
        preset_chain = [
            (p, m)
            for (p, m) in raw_preset_chain
            if check_keyword_model_guards(ctx_str, f"{p}/{m}") is None
            and not any(bt in m.lower() or bt in f"{p}/{m}".lower() for bt in blocked_model_tokens)
        ]

        candidates: list[dict[str, Any]] = []
        avoided: list[dict[str, Any]] = []
        avoided_seen: set[str] = set()

        # 计算语义逻辑顺位 logical_rank（claude-opus-5-5 在非大模型研究下与 opus-5-6 同属 Opus 槽位的兼容降级备选）
        logical_ranks: list[int] = []
        cur_lrank = -1
        prev_was_opus56 = False
        for pref_prov, pref_model in preset_chain:
            if prev_was_opus56 and "opus-5-5" in pref_model:
                logical_ranks.append(cur_lrank)
            else:
                cur_lrank += 1
                logical_ranks.append(cur_lrank)
            prev_was_opus56 = "opus-5-6" in pref_model

        for idx_in_chain, (pref_prov, pref_model) in enumerate(preset_chain):
            rank_idx = logical_ranks[idx_in_chain]
            is_opus55_compat_fallback = (not llm_research_kw) and ("opus-5-5" in pref_model)
            pref_ident = identify_approved_base_model(f"{pref_prov}/{pref_model}", allow_shorthand=True)
            pref_base_key = pref_ident[0] if pref_ident else pref_model
            # 备选去重分组键：让 opus-5-6 与 opus-5-5 共享同一 Opus 家族槽位，确保 3 个备选位展示完整的跨模型梯队
            diversity_slot = "claude-opus" if pref_base_key in ("claude-opus-5-6", "claude-opus-5-5") else pref_base_key
            pref_tier = extract_reasoning_tier(f"{pref_prov}/{pref_model}")

            for nid in all_known_nodes:
                if str(nodes_map.get(nid, {}).get("role") or "") == "cloud":
                    continue
                np_cats = cats_by_np.get((nid, pref_prov), [])
                qinfo = quota_by_node_prov.get((nid, pref_prov))
                if not np_cats and qinfo is None:
                    continue

                cat = next(
                    (c for c in np_cats if catalog_supports_model(c.get("clean_models") or [], f"{pref_prov}/{pref_model}")),
                    np_cats[0] if np_cats else None,
                )

                n_info = nodes_map.get(nid, {})
                node_online = str(n_info.get("status") or "online") in ("online", "stale", "unknown")
                d_info = daemons_map.get(nid)
                # 若尚无任何节点上报 daemon 心跳（刚升级瞬间），只要存在后台 catalog 即视为可派发
                any_daemon_reported = bool(daemons_map)
                daemon_online = bool(d_info["online"]) if d_info else (not any_daemon_reported and cat is not None)

                rem_pct = (
                    float(qinfo["effective_remaining_pct"])
                    if qinfo and qinfo["effective_remaining_pct"] is not None
                    else None
                )
                rst_at = (
                    int(qinfo["nearest_reset_at"])
                    if qinfo and qinfo["nearest_reset_at"] is not None
                    else None
                )
                acc_lbl = str(qinfo["label"]) if qinfo else None
                absent = bool(
                    qinfo and (str(qinfo["node_state"]) == "absent" or str(qinfo["account_state"]) == "absent")
                )
                if absent:
                    continue
                paused = bool(
                    qinfo and (str(qinfo["node_state"]) == "paused" or str(qinfo["account_state"]) == "paused")
                )
                cat_exhausted = bool(cat and str(cat["status"]) == "quota_exhausted")

                if paused:
                    if rank_idx == 0 and nid not in avoided_seen:
                        avoided.append({"node_id": nid, "reason": f"{pref_prov} 已暂停 (paused)", "remaining_pct": rem_pct})
                        avoided_seen.add(nid)
                    continue
                if (rem_pct is not None and rem_pct < CRIT_REMAINING_PCT) or cat_exhausted:
                    if rank_idx == 0 and nid not in avoided_seen:
                        pct_txt = f"{rem_pct:.1f}%" if rem_pct is not None else "耗尽"
                        avoided.append(
                            {
                                "node_id": nid,
                                "reason": f"{pref_prov} 仅剩 {pct_txt} (<{CRIT_REMAINING_PCT:.0f}% 保护拦截)",
                                "remaining_pct": rem_pct,
                            }
                        )
                        avoided_seen.add(nid)
                    continue
                if not node_online:
                    if rank_idx == 0 and nid not in avoided_seen:
                        avoided.append({"node_id": nid, "reason": "节点当前离线", "remaining_pct": rem_pct})
                        avoided_seen.add(nid)
                    continue
                if cat is None or not daemon_online:
                    continue

                cat_models: list[str] = cat.get("clean_models") or []
                # 严格验证节点目录确实支持该白名单底座模型（严禁无此模型时静默偷换为旧版 Astra 6 / Sonnet！）
                if not catalog_supports_model(cat_models, f"{pref_prov}/{pref_model}"):
                    continue

                eff_model = pref_model
                drv = str(cat["driver"])

                # 检查目标节点是否拥有对应本地仓库（当 home_node 指定了本地仓库时）
                has_local_repo = True
                if clean_repo and d_info and d_info["local_repos"]:
                    known_repos: list[str] = d_info["local_repos"]
                    has_local_repo = (
                        clean_repo in known_repos
                        or (repo_basename != "" and any(r.endswith(f"/{repo_basename}") or r == repo_basename for r in known_repos))
                    )
                elif clean_repo and home_node and nid != home_node and not d_info:
                    has_local_repo = False

                # 评分：严格保证健康额度 (>=15%) 且仓库可达的首选白名单模型 (rank_idx=0) 优先于次选家族；同为 Opus 时 5.6 优先于 5.5 兼容兜底
                score = 200.0 - (rank_idx * 65.0) - (18.0 if is_opus55_compat_fallback else 0.0)
                if home_node and nid == home_node:
                    score += 24.0
                if clean_repo:
                    score += 32.0 if has_local_repo else (-180.0 if role_key in ("author", "sub-author") else -45.0)
                if drv == "paseo" and d_info and d_info.get("online") and d_info.get("paseo_ready"):
                    score += 12.0
                if rem_pct is not None:
                    score += min(rem_pct, 95.0) * 0.35
                    if rem_pct < WARN_REMAINING_PCT:
                        score -= 55.0
                    elif rst_at and rst_at > current:
                        hrs_left = (rst_at - current) / 3600.0
                        if hrs_left <= 48.0:
                            score += (48.0 - hrs_left) * 0.25
                else:
                    # 未绑定已验证额度账号的节点大幅降权，不抢占真实高额度订阅节点
                    score -= 60.0

                candidates.append(
                    {
                        "score": round(score, 2),
                        "rank_idx": rank_idx,
                        "base_key": diversity_slot,
                        "reasoning_effort": pref_tier,
                        "node_id": nid,
                        "provider": pref_prov,
                        "provider_model": f"{pref_prov}/{eff_model}",
                        "driver": drv,
                        "account_label": acc_lbl,
                        "remaining_pct": rem_pct,
                        "nearest_reset_at": rst_at,
                        "has_local_repo": has_local_repo,
                    }
                )

        # 最终复核过滤：确保任何命中 keyword_model_guards 的候选绝不进入推荐或备选
        candidates = [
            c for c in candidates if check_keyword_model_guards(ctx_str, str(c["provider_model"])) is None
        ]
        candidates.sort(key=lambda x: x["score"], reverse=True)
        best = candidates[0] if candidates else None

        # 备选优先展示不同白名单底座模型的梯队（如 Carbon / 6.3 Astra@max / Opus 5.5@max），若不足 3 项再补跨节点同模型备选
        picked_alts: list[dict[str, Any]] = []
        seen_np_model: set[tuple[str, str]] = set()
        seen_bases: set[str] = set()
        if best is not None:
            seen_np_model.add((best["node_id"], best["provider_model"]))
            seen_bases.add(str(best["base_key"]))

        for c in candidates[1:]:
            if len(picked_alts) >= 3:
                break
            np_key = (c["node_id"], c["provider_model"])
            if np_key in seen_np_model or str(c["base_key"]) in seen_bases:
                continue
            if c["remaining_pct"] is None and any(x["remaining_pct"] is not None for x in candidates[1:]):
                continue
            seen_np_model.add(np_key)
            seen_bases.add(str(c["base_key"]))
            picked_alts.append(c)

        for c in candidates[1:]:
            if len(picked_alts) >= 3:
                break
            np_key = (c["node_id"], c["provider_model"])
            if np_key in seen_np_model:
                continue
            if c["remaining_pct"] is None and picked_alts:
                continue
            seen_np_model.add(np_key)
            picked_alts.append(c)

        alts = [
            {
                "node_id": c["node_id"],
                "provider_model": c["provider_model"],
                "reasoning_effort": c["reasoning_effort"],
                "driver": c["driver"],
                "account_label": c["account_label"],
                "remaining_pct": c["remaining_pct"],
            }
            for c in picked_alts
        ]

        if best is not None:
            reason_parts: list[str] = []
            if llm_research_kw and "opus-5-5" in best["provider_model"]:
                reason_parts.append(f"命中大模型研究合规保护 ({llm_research_kw}) 自动由 Opus 5.6 切至 5.5")
            elif best["rank_idx"] == 0:
                reason_parts.append("命中黄金分工首选模型")
            else:
                reason_parts.append("首选家族本机配额受限，自动回退高额度白名单模型")
            if best["reasoning_effort"]:
                reason_parts.append(f"推理挡位 {best['reasoning_effort']}")
            if best["remaining_pct"] is not None:
                rst_note = (
                    f"（{format_reset_countdown_zh(best['nearest_reset_at'], current)}）"
                    if best["nearest_reset_at"]
                    else ""
                )
                reason_parts.append(f"剩余 {best['remaining_pct']:.1f}%{rst_note}")
            if "opus-5-6" in best["provider_model"]:
                reason_parts.append("⚠️ 大模型研究禁用 5.6（需改用 Opus 5.5 / 6.3 Astra / Neon）")
            if clean_repo and not best["has_local_repo"]:
                reason_parts.append("跨机执行（需远端分支或仅黑板研讨）")
            if avoided:
                av_txt = "；".join(f"{a['node_id']} {a['reason']}" for a in avoided[:2])
                reason_parts.append(f"已避开: {av_txt}")
            reason_str = " · ".join(reason_parts)

            q_badge = (
                f"{best['account_label'] or best['provider']} · **{best['remaining_pct']:.1f}%**"
                if best["remaining_pct"] is not None
                else (best["account_label"] or "未上报额度")
            )
            md_lines.append(
                f"| **{role_label}** | `{best['node_id']}` ({best['driver']}) | `{best['provider_model']}` | {q_badge} | {reason_str} |"
            )
            recommendations.append(
                {
                    "role": role_key,
                    "role_label": role_label,
                    "recommended_node": best["node_id"],
                    "recommended_model": best["provider_model"],
                    "reasoning_effort": best["reasoning_effort"],
                    "recommended_driver": best["driver"],
                    "account_label": best["account_label"],
                    "remaining_pct": best["remaining_pct"],
                    "nearest_reset_at": best["nearest_reset_at"],
                    "reason": reason_str,
                    "avoided_nodes": avoided,
                    "alternatives": alts,
                }
            )
        else:
            safe_fallback = next(
                ((p, m) for (p, m) in preset_chain if check_keyword_model_guards(ctx_str, f"{p}/{m}") is None),
                None,
            )
            if safe_fallback is not None:
                fallback_prov, fallback_m = safe_fallback
                fallback_pm: str | None = f"{fallback_prov}/{fallback_m}"
                fallback_tier = extract_reasoning_tier(fallback_pm)
                fallback_drv: str | None = "attach"
                reason_str = "暂无已验证后台守护进程节点，可退回当前会话 attach 模式"
                if avoided:
                    reason_str += "（避开: " + "；".join(f"{a['node_id']} {a['reason']}" for a in avoided[:2]) + "）"
                md_lines.append(
                    f"| **{role_label}** | `{home_node or 'auto'}` (attach) | `{fallback_pm}` | — | {reason_str} |"
                )
            else:
                fallback_pm = None
                fallback_tier = None
                fallback_drv = None
                guard_msg = (
                    triggered_guards[0]["warning"]
                    if triggered_guards and triggered_guards[0].get("warning")
                    else "所有候选模型均命中 keyword_model_guards 合规守卫而被拦截"
                )
                reason_str = f"无可用合规候选模型（{guard_msg}）"
                md_lines.append(
                    f"| **{role_label}** | `{home_node or 'auto'}` (blocked) | — | — | {reason_str} |"
                )
            recommendations.append(
                {
                    "role": role_key,
                    "role_label": role_label,
                    "recommended_node": home_node,
                    "recommended_model": fallback_pm,
                    "reasoning_effort": fallback_tier,
                    "recommended_driver": fallback_drv,
                    "account_label": None,
                    "remaining_pct": None,
                    "nearest_reset_at": None,
                    "reason": reason_str,
                    "avoided_nodes": avoided,
                    "alternatives": [],
                }
            )

    return recommendations, "\n".join(md_lines)


async def build_ai_quota_overview(
    db: aiosqlite.Connection,
    *,
    home_node: str | None = None,
    repo_root: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """构建统一 AI 额度查看台与 MCP `quotas` 查询使用的完整脱敏视图。"""
    current = int(time.time()) if now is None else now

    async with db.execute("SELECT id, status FROM nodes") as cur:
        node_status_map = {str(r["id"]): str(r["status"]) for r in await cur.fetchall()}

    async with db.execute("SELECT node_id, last_poll_at, paseo_ready FROM swarm_daemon_heartbeats") as cur:
        daemon_map = {
            str(r["node_id"]): {
                "daemon_online": (current - int(r["last_poll_at"] or 0)) <= DAEMON_ONLINE_TTL_SEC,
                "paseo_ready": bool(r["paseo_ready"]) and (current - int(r["last_poll_at"] or 0)) <= DAEMON_ONLINE_TTL_SEC,
            }
            for r in await cur.fetchall()
        }

    async with db.execute(
        "SELECT * FROM ai_quota_node_bindings ORDER BY node_id ASC, provider ASC"
    ) as cur:
        binding_rows = await cur.fetchall()

    bindings_by_account: dict[str, list[dict[str, Any]]] = {}
    all_bindings: list[dict[str, Any]] = []
    for br in binding_rows:
        nid = str(br["node_id"])
        acc_id = str(br["account_id"])
        d_meta = daemon_map.get(nid, {})
        b_item = {
            "node_id": nid,
            "provider": str(br["provider"]),
            "account_id": acc_id,
            "paseo_ready": bool(br["paseo_ready"]) or bool(d_meta.get("paseo_ready")),
            "cli_ready": bool(br["cli_ready"]),
            "daemon_online": bool(d_meta.get("daemon_online", False)),
            "node_online": node_status_map.get(nid, "unknown") == "online",
            "node_state": str(br["node_state"]),
            "note": br["note"],
            "updated_at": int(br["updated_at"]),
        }
        all_bindings.append(b_item)
        bindings_by_account.setdefault(acc_id, []).append(b_item)

    async with db.execute(
        """
        SELECT * FROM ai_quota_accounts
        ORDER BY default_enabled DESC,
                 CASE provider
                     WHEN 'antigravity' THEN 0
                     WHEN 'codex' THEN 1
                     WHEN 'claude' THEN 2
                     ELSE 3
                 END ASC,
                 COALESCE(effective_remaining_pct, 101.0) ASC,
                 account_id ASC
        """
    ) as cur:
        acc_rows = await cur.fetchall()

    accounts_out: list[dict[str, Any]] = []
    enabled_cnt = 0
    ready_cnt = 0
    low_cnt = 0
    exhausted_cnt = 0
    paused_cnt = 0
    core_pcts: list[float] = []
    last_synced_at: int | None = None
    worst_alert: AiQuotaAlertLevel = "nodata"
    alert_rank = {"nodata": 0, "ok": 1, "warn": 2, "crit": 3}

    for ar in acc_rows:
        acc_id = str(ar["account_id"])
        prov = str(ar["provider"])
        windows = _safe_json(ar["windows_json"], [])
        eff_pct, nearest_rst, _ = compute_effective_window_metrics(windows)
        if eff_pct is None and ar["effective_remaining_pct"] is not None:
            eff_pct = float(ar["effective_remaining_pct"])
        if nearest_rst is None and ar["nearest_reset_at"] is not None:
            nearest_rst = int(ar["nearest_reset_at"])

        q_state, a_level = classify_quota_state(str(ar["state"]), eff_pct)
        def_enabled = bool(ar["default_enabled"])
        upd = int(ar["updated_at"])
        if last_synced_at is None or upd > last_synced_at:
            last_synced_at = upd

        if def_enabled:
            enabled_cnt += 1
            if q_state == "ready":
                ready_cnt += 1
            elif q_state == "low_quota":
                low_cnt += 1
            elif q_state == "exhausted":
                exhausted_cnt += 1
            elif q_state == "paused":
                paused_cnt += 1

            if prov in CORE_SWARM_PROVIDERS:
                if eff_pct is not None:
                    core_pcts.append(eff_pct)
                if alert_rank[a_level] > alert_rank[worst_alert]:
                    worst_alert = a_level

        accounts_out.append(
            {
                "account_id": acc_id,
                "provider": prov,
                "family": str(ar["family"]),
                "label": mask_account_label(str(ar["label"]), fallback=prov),
                "plan": str(ar["plan"]),
                "state": q_state,
                "alert_level": a_level,
                "effective_remaining_pct": eff_pct,
                "nearest_reset_at": nearest_rst,
                "windows": windows,
                "balances": _safe_json(ar["balances_json"], []),
                "daily": _safe_json(ar["daily_json"], []),
                "lifetime_tokens": ar["lifetime_tokens"],
                "default_enabled": def_enabled,
                "bound_nodes": bindings_by_account.get(acc_id, []),
                "source": str(ar["source"]),
                "checked_at": int(ar["checked_at"]),
                "updated_at": upd,
            }
        )

    recommendations, rec_md = await build_subagent_recommendations(
        db,
        home_node=home_node,
        repo_root=repo_root,
        now=current,
    )

    summary = {
        "total_accounts": len(accounts_out),
        "enabled_accounts": enabled_cnt,
        "ready_accounts": ready_cnt,
        "low_quota_accounts": low_cnt,
        "exhausted_accounts": exhausted_cnt,
        "paused_accounts": paused_cnt,
        "min_core_remaining_pct": round(min(core_pcts), 1) if core_pcts else None,
        "alert_level": worst_alert,
        "last_synced_at": last_synced_at,
    }
    return {
        "server_time": current,
        "summary": summary,
        "accounts": accounts_out,
        "node_bindings": all_bindings,
        "recommendations": recommendations,
        "recommendations_markdown": rec_md,
    }


def _trigger_daemon_quota_refresh(request: Request, target_nodes: list[str]) -> list[str]:
    bus = getattr(request.app.state, "swarm_bus", None)
    if bus is None:
        return []
    bus.request_quota_refresh(target_nodes)
    return target_nodes


# ==================== HTTP 路由 (/ingest/v1/quotas/* & /api/v1/quotas/*) ====================


@ingest_quotas_router.post("/sync")
async def ingest_sync_ai_quotas(
    payload: AiQuotaSyncRequest,
    request: Request,
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    return await sync_ai_quotas_impl(
        request,
        payload,
        caller_node=str(node_row["id"]),
    )


@ingest_quotas_router.get("")
async def ingest_get_ai_quotas(
    request: Request,
    home_node: str | None = Query(default=None),
    repo_root: str = Query(default=""),
    node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    eff_home = (home_node or "").strip() or str(node_row["id"])
    return await build_ai_quota_overview(
        request.app.state.db,
        home_node=eff_home,
        repo_root=repo_root,
    )


async def _resolve_refresh_target_nodes(db: aiosqlite.Connection, now: int) -> list[str]:
    """Query active daemon nodes, falling back to online/registered non-cloud nodes, else ['local']."""
    async with db.execute(
        "SELECT node_id FROM swarm_daemon_heartbeats WHERE (? - last_poll_at) <= ? ORDER BY node_id ASC",
        (now, DAEMON_ONLINE_TTL_SEC * 3),
    ) as cur:
        active_nodes = [str(r["node_id"]) for r in await cur.fetchall()]
    if active_nodes:
        return active_nodes

    async with db.execute(
        "SELECT id FROM nodes WHERE role != 'cloud' AND status IN ('online', 'stale') ORDER BY sort_order, id"
    ) as cur:
        online_nodes = [str(r["id"]) for r in await cur.fetchall()]
    if online_nodes:
        return online_nodes

    async with db.execute(
        "SELECT id FROM nodes WHERE role != 'cloud' ORDER BY sort_order, id"
    ) as cur:
        any_nodes = [str(r["id"]) for r in await cur.fetchall()]
    return any_nodes if any_nodes else ["local"]


@ingest_quotas_router.post("/refresh")
async def ingest_refresh_ai_quotas(
    request: Request,
    _node_row: dict[str, Any] = Depends(require_agent_node),
) -> dict[str, Any]:
    db: aiosqlite.Connection = request.app.state.db
    now = int(time.time())
    active_nodes = await _resolve_refresh_target_nodes(db, now)
    dispatched = _trigger_daemon_quota_refresh(request, active_nodes)
    return {"ok": True, "dispatched_nodes": dispatched, "server_time": now}


@api_quotas_router.get("/overview")
async def api_get_ai_quota_overview(
    request: Request,
    home_node: str | None = Query(default=None),
    repo_root: str = Query(default=""),
    _user: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    return await build_ai_quota_overview(
        request.app.state.db,
        home_node=home_node,
        repo_root=repo_root,
    )


@api_quotas_router.post("/refresh")
async def api_refresh_ai_quotas(
    request: Request,
    _user: str = Depends(require_proxy_user),
) -> dict[str, Any]:
    db: aiosqlite.Connection = request.app.state.db
    now = int(time.time())
    active_nodes = await _resolve_refresh_target_nodes(db, now)
    dispatched = _trigger_daemon_quota_refresh(request, active_nodes)
    return {"ok": True, "dispatched_nodes": dispatched, "server_time": now}
