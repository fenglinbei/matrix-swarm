#!/usr/bin/env python3
"""Matrix Swarm 节点侧用户态执行守护进程（Paseo + 原生 CLI 双驱动、Git Worktree 生命周期与 <=64KB Diff 采集）。"""

from __future__ import annotations

import argparse
import hashlib
import inspect as py_inspect
import json
import logging
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

# Ensure `import matrix_swarmd` and `from matrix_swarm.sdk import matrix_swarmd` share one singleton module.
sys.modules.setdefault("matrix_swarmd", sys.modules[__name__])
sys.modules.setdefault("matrix_swarm.sdk.matrix_swarmd", sys.modules[__name__])

if __package__:
    from .matrix_swarm import (  # noqa: E402
        MatrixSwarmClient,
        SwarmApiError,
        cleanup_swarm_codex_session,
        discover_agy_cli_env,
        discover_local_proxy_env,
        discover_local_repos,
        discover_paseo_env,
        ensure_swarm_codex_home,
        extract_path_basename,
        find_cli_binary,
        get_swarm_codex_home,
        is_foreign_os_path,
        is_safe_loopback_proxy_url,
        is_swarm_codex_home_isolation_enabled,
        probe_local_models,
        probe_local_quotas,
        resolve_live_proxy_env,
        resolve_safe_loopback_proxy_controls,
        split_provider_model_and_effort,
        strip_internal_matrix_env,
    )
else:
    try:
        from matrix_swarm.sdk.matrix_swarm import (  # noqa: E402
            MatrixSwarmClient,
            SwarmApiError,
            cleanup_swarm_codex_session,
            discover_agy_cli_env,
            discover_local_proxy_env,
            discover_local_repos,
            discover_paseo_env,
            ensure_swarm_codex_home,
            extract_path_basename,
            find_cli_binary,
            get_swarm_codex_home,
            is_foreign_os_path,
            is_safe_loopback_proxy_url,
            is_swarm_codex_home_isolation_enabled,
            probe_local_models,
            probe_local_quotas,
            resolve_live_proxy_env,
            resolve_safe_loopback_proxy_controls,
            split_provider_model_and_effort,
            strip_internal_matrix_env,
        )
    except ImportError:
        _HERE = str(Path(__file__).resolve().parent)
        if _HERE not in sys.path:
            sys.path.insert(0, _HERE)
        from matrix_swarm import (  # noqa: E402
            MatrixSwarmClient,
            SwarmApiError,
            cleanup_swarm_codex_session,
            discover_agy_cli_env,
            discover_local_proxy_env,
            discover_local_repos,
            discover_paseo_env,
            ensure_swarm_codex_home,
            extract_path_basename,
            find_cli_binary,
            get_swarm_codex_home,
            is_foreign_os_path,
            is_safe_loopback_proxy_url,
            is_swarm_codex_home_isolation_enabled,
            probe_local_models,
            probe_local_quotas,
            resolve_live_proxy_env,
            resolve_safe_loopback_proxy_controls,
            split_provider_model_and_effort,
            strip_internal_matrix_env,
        )

logger = logging.getLogger("matrix.swarmd")

MAX_DIFF_BYTES = 65536
MAX_SINGLE_FILE_BYTES = 50 * 1024 * 1024  # 50 MB 红线（遵循 matrix-git-sync 规则）
MAX_LOG_LINES = 60

_SENSITIVE_FILE_RE = re.compile(
    r"(?i)(^|/)(\.env(\..+)?|auth\.json|.*credentials.*|.*secret.*|id_rsa|id_ed25519)$|\.(key|pem|pfx)$"
)
_QUOTA_ERROR_RE = re.compile(
    r"(?i)(rate[_ -]?limit|insufficient_quota|quota[_ -]?exceeded|usage[_ -]?limit|"
    r"resource_exhausted|429\s+too\s+many\s+requests|hit\s+your\s+limit|out\s+of\s+credits|"
    r"credit\s+balance\s+is\s+too\s+low)"
)


def is_sensitive_rel_path(rel_path: str) -> bool:
    norm = rel_path.strip().replace("\\", "/")
    return bool(_SENSITIVE_FILE_RE.search(norm))


_AUTH_ERROR_RE = re.compile(
    r"(?i)(authentication\s+failed|authentication\s+required|not\s+authenticated|"
    r"please\s+sign\s+in|visit\s+the\s+url\s+to\s+log\s+in|silent\s+auth\s+failed|"
    r"failed\s+to\s+unlock\s+correct\s+collection|code=-32000|auth_required)"
)
_OAUTH_URL_RE = re.compile(r'https?://accounts\.google\.com/[^\s"\'<>]+', re.IGNORECASE)
_BEARER_RE = re.compile(r'(?i)(authorization\s*[:=]\s*bearer\s+|bearer\s+)[^\s"\',;}]+')
_KV_SECRET_RE = re.compile(
    r'(?i)\b(access_token|refresh_token|id_token|client_secret|code_challenge|state|token|secret|password|api_key)\s*([=:])\s*[^\s"\'&,;}]+'
)


def detect_quota_exhaustion(text: str) -> bool:
    """识别 Claude / Codex / Gemini CLI 或 Paseo 返回的配额耗尽 / 429 限流错误特征。"""
    if not text:
        return False
    return bool(_QUOTA_ERROR_RE.search(text))


def detect_auth_error(text: str) -> bool:
    """识别无头 CLI / Paseo 返回的认证失效或未登录错误特征。"""
    if not text:
        return False
    return bool(_AUTH_ERROR_RE.search(text))


class _PaseoOutcomeUnconfirmedError(RuntimeError):
    """表示 Paseo `run` 超时或返回 REQUEST_OUTCOME_UNKNOWN 且经 `paseo ls` 对账后仍无法确认创建结果（必须拒绝盲目重跑与 CLI 降级）。"""


def _filter_supported_kwargs(fn: Any, kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """根据目标可调用对象签名静态裁剪关键字参数，避免用 `except TypeError:` 宽泛捕获导致已执行调用被重放。"""
    try:
        sig = py_inspect.signature(fn)
    except (TypeError, ValueError):
        return dict(kwargs)
    params_map = sig.parameters
    if any(p.kind == py_inspect.Parameter.VAR_KEYWORD for p in params_map.values()):
        return dict(kwargs)
    return {k: v for k, v in kwargs.items() if k in params_map}


_PERMANENT_PASEO_CREATE_ERROR_RE = re.compile(
    r"(?i)("
    r"\b(?:400|401|403|404|405|409|410|422)\b|"
    r"unauthorized|unauthenticated|forbidden|"
    r"invalid[ _-]?api[ _-]?key|invalid[ _-]?token|invalid[ _-]?credentials|expired[ _-]?token|"
    r"permission[ _-]?denied|access[ _-]?denied|\beacces\b|\beperm\b|"
    r"policy[ _-]?violation|safety[ _-]?policy|content[ _-]?policy|compliance|opus56|"
    r"directory[ _-]?not[ _-]?found|no\s+such\s+file|\benoent\b|not\s+a\s+directory|\benotdir\b|"
    r"not\s+a\s+git\s+repository|cross_node_repo_not_found|source_required|invalid[ _-]?cwd|workspace_create_failed|"
    r"branch\s+already\s+exists|already\s+exists|already\s+checked\s+out|already\s+used\s+by\s+worktree|"
    r"unknown\s+model|invalid\s+model|model\s+not\s+found|unsupported\s+model|"
    r"unknown\s+provider|invalid\s+provider|unknown\s+flag|invalid\s+argument|"
    r"outcome_unknown|request_outcome_unknown|superseded"
    r")"
)
_TRANSIENT_PASEO_CREATE_ERROR_RE = re.compile(
    r"(?i)("
    r"acp\s+session\s+does\s+not\s+expose\s+model\s+configuration|"
    r"fetchavailablemodels|failed\s+to\s+get\s+model\s+config|loadcodeassist|"
    r"i/o\s+timeout|\betimedout\b|\beconnreset\b|\beconnrefused\b|\behostunreach\b|\benetunreach\b|\beai_again\b|"
    r"connection\s+reset\s+by\s+peer|connection\s+refused|socket\s+hang\s+up|tls\s+handshake\s+timeout|"
    r"unexpected\s+eof|broken\s+pipe|"
    r"\b(?:502|503|504)\b\s*(?:bad\s+gateway|service\s+unavailable|gateway\s+timeout)?|"
    r"\b(?:bad\s+gateway|service\s+unavailable|gateway\s+timeout)\b|"
    r"(?:paseo\s+)?daemon\s+unavailable|failed\s+to\s+connect\s+to\s+daemon|temporary\s+failure"
    r")"
)


def is_retryable_paseo_create_error(text: Any) -> bool:
    """严格判定 Paseo `run` 首启错误是否为明确瞬态故障（优先排除永久错误、Hub 验代 API 异常、权限/策略/鉴权/目录冲突与结果未知错误）。"""
    if isinstance(text, (_PaseoOutcomeUnconfirmedError, SafeWorkerError, SwarmApiError, subprocess.TimeoutExpired)):
        return False
    raw = str(text or "").strip()
    if not raw:
        return False
    if detect_quota_exhaustion(raw) or detect_auth_error(raw):
        return False
    if _PERMANENT_PASEO_CREATE_ERROR_RE.search(raw):
        return False
    return bool(_TRANSIENT_PASEO_CREATE_ERROR_RE.search(raw))


def _paths_refer_to_same_location(p1: Any, p2: Any) -> bool:
    """判定两个本地路径是否指向同一目录/文件（覆盖符号链接、`realpath` 与系统 `samefile` 别名）。"""
    s1 = str(p1 or "").strip()
    s2 = str(p2 or "").strip()
    if not s1 or not s2 or is_foreign_os_path(s1) or is_foreign_os_path(s2):
        return False
    if os.path.normpath(s1) == os.path.normpath(s2):
        return True
    try:
        if os.path.exists(s1) and os.path.exists(s2) and os.path.samefile(s1, s2):
            return True
    except OSError:
        pass
    try:
        r1 = os.path.realpath(s1)
        r2 = os.path.realpath(s2)
        if r1 and r2 and os.path.normpath(r1) == os.path.normpath(r2):
            return True
    except OSError:
        pass
    return False


def compute_paseo_worktree_slug(swarm_id: str, member_name: str) -> str:
    """为 `(swarm_id, member_name)` 生成满足 Paseo Server `normalizeWorktreeSlug(slugify(x)) == x` 不动点不变量的抗碰撞 `--worktree-slug`。

    - 前缀全部转小写并将连续非 `[a-z0-9]` 字符折叠为单个 `-`（总长上限 38，去首尾 `-`）；
    - 后缀固定为 `-h<10hex>`（对原始未折叠二元组计算长度域分隔 SHA-256 摘要，总长 `<= 50`，不含 `_` 或 `--`）；
    - 实际工作树认领仍结合精确目录、完整席位分支（`expected_branch`）、目标仓库登记关系与基线 SHA 联合复核。
    """
    s_id = str(swarm_id or "")
    m_nm = str(member_name or "")
    raw_pair = f"{s_id}-{m_nm}".lower()
    prefix = re.sub(r"[^a-z0-9]+", "-", raw_pair).strip("-")[:38].rstrip("-")
    digest10 = hashlib.sha256(f"{len(s_id)}:{s_id}\0{len(m_nm)}:{m_nm}".encode("utf-8")).hexdigest()[:10]
    return f"{prefix}-h{digest10}" if prefix else f"swm-h{digest10}"


_PASEO_NEG_EXACT_TAGS: Set[str] = {
    "error",
    "err",
    "failed",
    "fail",
    "failure",
    "fatal",
    "exception",
    "panic",
    "cancelled",
    "canceled",
    "rejected",
    "aborted",
    "conflict",
    "timeout",
    "timed_out",
    "rollback",
    "invalid",
    "denied",
}

_PASEO_NEG_TAG_SUFFIXES: Tuple[str, ...] = (
    "_error",
    "_err",
    "_failed",
    "_fail",
    "_failure",
    "_conflict",
    "_rejected",
    "_aborted",
    "_timeout",
    "_cancelled",
    "_canceled",
    "_denied",
    "_invalid",
)

_PASEO_NON_AGENT_RECORD_ID_KEYS: Tuple[str, ...] = (
    "workspaceId",
    "workspace_id",
    "WorkspaceId",
    "worktreeId",
    "worktree_id",
    "WorktreeId",
    "eventId",
    "event_id",
    "EventId",
    "requestId",
    "request_id",
    "RequestId",
    "messageId",
    "message_id",
    "MessageId",
    "taskId",
    "task_id",
    "TaskId",
    "runId",
    "run_id",
    "RunId",
)


_PASEO_POSITIVE_WS_STATUSES: Set[str] = {
    "ok",
    "ready",
    "success",
    "succeeded",
    "created",
    "completed",
    "done",
    "active",
}

_PASEO_EXPLICIT_AGENT_TAGS: Set[str] = {
    "agent",
    "agent_created",
    "agent_ready",
    "session",
    "session_created",
    "run_result",
}

_PASEO_NEG_TEXT_SUBSTRINGS: Tuple[str, ...] = (
    "fail",
    "error",
    "err_",
    "_err",
    "timeout",
    "timed_out",
    "timed out",
    "cancel",
    "abort",
    "reject",
    "conflict",
    "denied",
    "invalid",
    "rollback",
    "rolled_back",
    "panic",
    "fatal",
    "exception",
    "unavail",
    "refused",
    "unreachable",
    "cannot",
    "unable",
    "not_ready",
    "not ready",
    "unconfirmed",
    "unknown",
    "blocked",
)


def _has_paseo_negative_indicator(val: Any) -> bool:
    """统一校验标签、状态码、错误码与说明文本是否含有任何失败/超时/取消/拒绝/未知状态信号。"""
    s = str(val or "").strip().lower()
    if not s:
        return False
    norm = s.replace("-", "_")
    if (norm in _PASEO_NEG_EXACT_TAGS) or norm.endswith(_PASEO_NEG_TAG_SUFFIXES):
        return True
    return any(tok in s or tok in norm for tok in _PASEO_NEG_TEXT_SUBSTRINGS)


def _is_paseo_error_or_non_success_container(c_d: Dict[str, Any], *, require_positive_if_status_present: bool = False) -> bool:
    """统一判定容器是否带显式失败布尔位、错误对象、非成功状态或失败/超时错误码。"""
    if (
        c_d.get("ok") is False
        or c_d.get("success") is False
        or c_d.get("failed") is True
        or c_d.get("isError") is True
        or c_d.get("is_error") is True
        or c_d.get("timedOut") is True
        or c_d.get("timed_out") is True
        or bool(c_d.get("error") or c_d.get("err") or c_d.get("Error"))
    ):
        return True
    for st_k in ("status", "Status", "state", "State", "result", "Result", "outcome", "Outcome"):
        st_raw = c_d.get(st_k)
        if st_raw is None:
            continue
        st_s = str(st_raw).strip().lower()
        if not st_s:
            continue
        st_norm = st_s.replace("-", "_")
        if _has_paseo_negative_indicator(st_s):
            return True
        if require_positive_if_status_present and st_norm not in _PASEO_POSITIVE_WS_STATUSES:
            return True
    for cd_k in ("code", "Code", "errorCode", "error_code", "setupStatus", "setup_status"):
        cd_s = str(c_d.get(cd_k) or "").strip()
        if cd_s and _has_paseo_negative_indicator(cd_s):
            return True
    return False


def _match_complete_plain_log_tag_end(txt: str, open_idx: int) -> int:
    """识别普通日志中的单行完整闭合方括号标记（如 `[1234] output delayed`、`2026-12-24 [warn]`、`HTTP [503]`）。

    只要 `[...]` 在同一行 64 字符内完整闭合且内部不含任何 JSON 对象/嵌套数组/多元素逗号/字符串引号（`{`, `}`, `[`, `]`, `"`, `,`），
    该片段绝不可能包含事件对象字典；跳过此类普通日志标签可同时防止 `[1234]` / `[503]` / `[warn]` 被误判为残缺会话，
    并完整保留对真正截断对象、`[{...` 及 `[null,{...` / `[123,{...` 等混合数组的对账保护！
    """
    t_len = len(txt)
    if open_idx < 0 or open_idx >= t_len or txt[open_idx] != "[":
        return -1
    end_idx = txt.find("]", open_idx + 1, min(t_len, open_idx + 65))
    if end_idx < 0:
        return -1
    span = txt[open_idx + 1 : end_idx]
    if "\n" in span or "\r" in span:
        return -1
    inner = span.strip()
    if not inner:
        return -1
    if any(ch in inner for ch in ('"', "{", "}", "[", "]", ",")):
        return -1
    return end_idx


def _parse_top_level_json_dicts(raw_text: str) -> Tuple[List[Dict[str, Any]], bool]:
    """仅提取平衡完整的顶层（stack 深度 0）JSON 对象或对象数组，并报告是否存在截断或损坏 JSON。

    - 仅跳过可完整识别的行首普通日志标签（如 `[warn] `），其余所有 `[...]`（含 `[null,{...}`、`[123,{...}`、`[true,{...}` 等混合数组）
      均严格按完整 JSON 数组边界解析；缺闭合 `]` 或含非对象元素时一律置 `had_corrupt=True`，绝不提取残片内层对象 ID！
    """
    txt = str(raw_text or "")
    if not txt:
        return ([], False)
    objs: List[Dict[str, Any]] = []
    had_corrupt = False
    stack: List[str] = []
    top_start = -1
    in_str = False
    esc = False
    t_len = len(txt)
    idx = 0

    while idx < t_len:
        ch = txt[idx]
        if not stack:
            if ch == "{":
                stack.append("}")
                top_start = idx
                in_str = False
                esc = False
            elif ch == "[":
                log_tag_end = _match_complete_plain_log_tag_end(txt, idx)
                if log_tag_end >= 0:
                    idx = log_tag_end + 1
                    continue
                stack.append("]")
                top_start = idx
                in_str = False
                esc = False
            elif ch in ("}", "]"):
                had_corrupt = True
            idx += 1
            continue

        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            elif ch in ("\n", "\r"):
                # RFC 8259 禁止字符串字面量内出现未转义换行：当前顶层 JSON 已截断/损坏，丢弃残片并置 had_corrupt
                had_corrupt = True
                stack.clear()
                top_start = -1
                in_str = False
                esc = False
            idx += 1
            continue

        if ch == '"':
            in_str = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in ("}", "]"):
            if ch != stack[-1]:
                had_corrupt = True
                stack.clear()
                top_start = -1
            else:
                stack.pop()
                if not stack:
                    frag = txt[top_start : idx + 1]
                    top_start = -1
                    try:
                        parsed = json.loads(frag)
                        if isinstance(parsed, dict):
                            objs.append(parsed)
                        elif isinstance(parsed, list):
                            for elem in parsed:
                                if isinstance(elem, dict):
                                    objs.append(elem)
                                else:
                                    had_corrupt = True
                        else:
                            had_corrupt = True
                    except ValueError:
                        had_corrupt = True
        idx += 1

    if stack:
        had_corrupt = True
    return (objs, had_corrupt)


def _collect_paseo_event_containers_and_tags(obj: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """解包 Paseo `{"type":"single","data":{...}}` 等任意外壳并收集外层与内层全部事件/阶段/级别标签。"""
    containers: List[Dict[str, Any]] = []
    cur: Any = obj
    seen_ids: Set[int] = set()
    while isinstance(cur, dict) and id(cur) not in seen_ids:
        seen_ids.add(id(cur))
        containers.append(cur)
        nxt = cur.get("data")
        if isinstance(nxt, dict):
            cur = nxt
            continue
        ag = cur.get("agent") if isinstance(cur.get("agent"), dict) else cur.get("Agent")
        if isinstance(ag, dict):
            cur = ag
            continue
        break
    for base_c in list(containers):
        for ag_k in ("agent", "Agent"):
            sub_ag = base_c.get(ag_k)
            if isinstance(sub_ag, dict) and id(sub_ag) not in seen_ids:
                seen_ids.add(id(sub_ag))
                containers.append(sub_ag)
    tags: List[str] = []
    for c_d in containers:
        for tk in ("type", "event", "stage", "kind", "phase", "step", "level", "severity"):
            tv = str(c_d.get(tk) or "").strip().lower()
            if tv and tv not in tags:
                tags.append(tv)
    return (containers, tags)


_PASEO_AGENT_CREATED_SIGNAL_TAGS: Set[str] = {
    "agent_created",
    "agent_ready",
    "prompt_started",
    "session_created",
    "run_result",
}

_PASEO_EXPLICIT_WS_PATH_KEYS: Tuple[str, ...] = (
    "workspaceDirectory",
    "WorkspaceDirectory",
    "workspace_directory",
    "workspacePath",
    "workspace_path",
    "WorkspacePath",
    "worktreePath",
    "worktree_path",
    "WorktreePath",
)

_PASEO_ALL_WS_EVENT_PATH_KEYS: Tuple[str, ...] = (
    *_PASEO_EXPLICIT_WS_PATH_KEYS,
    "cwd",
    "Cwd",
    "path",
    "Path",
    "dir",
    "Dir",
    "directory",
    "Directory",
)


def _has_explicit_paseo_agent_creation_signal(containers: Sequence[Dict[str, Any]], tags: Sequence[str]) -> bool:
    """检测整条记录（含外层 `event`/`progress` 包裹内层 `data`）是否携带明确的 agent 创建信号（显式创建标签或显式 `agentId`/`agent.{id,Id}`）。"""
    if any(tg in _PASEO_AGENT_CREATED_SIGNAL_TAGS for tg in tags):
        return True
    for c_d in containers:
        if bool(str(c_d.get("AgentId") or c_d.get("agentId") or c_d.get("agent_id") or "").strip()):
            return True
        for ag_k in ("agent", "Agent"):
            sub_ag = c_d.get(ag_k)
            if isinstance(sub_ag, dict) and bool(
                str(
                    sub_ag.get("AgentId")
                    or sub_ag.get("agentId")
                    or sub_ag.get("agent_id")
                    or sub_ag.get("Id")
                    or sub_ag.get("id")
                    or ""
                ).strip()
            ):
                return True
    return False


def _is_paseo_failed_agent_creation_payload(obj: Dict[str, Any]) -> bool:
    """识别明确的 agent 创建信号伴随失败/错误状态（例如 `type=agent_created, agentId=..., Status=failed`，含 `event.data` 包裹）。

    此类记录不同于仅带通用 `id` 的纯错误记录（如 `single.data: {failed:true, code:AGENT_CREATE_FAILED, id:err-record-1}`）：
    一旦伴随明确 agent 创建信号，绝不能静默过滤后重跑 `paseo run` 或降级 CLI，必须走 `spawn_nonce` 对账并锁定失败终态！
    """
    containers, tags = _collect_paseo_event_containers_and_tags(obj)
    has_fail = any(_has_paseo_negative_indicator(tg) for tg in tags) or any(
        _is_paseo_error_or_non_success_container(c_d) for c_d in containers
    )
    if not has_fail:
        return False
    return _has_explicit_paseo_agent_creation_signal(containers, tags)


def _is_paseo_non_agent_event_payload(obj: Dict[str, Any]) -> bool:
    """识别纯错误/失败记录、纯 `workspace_ready` 或无任何 agent 创建信号的普通进度/日志事件。"""
    if _is_paseo_failed_agent_creation_payload(obj):
        return False
    containers, tags = _collect_paseo_event_containers_and_tags(obj)
    for tg in tags:
        if _has_paseo_negative_indicator(tg):
            return True
    for c_d in containers:
        if _is_paseo_error_or_non_success_container(c_d):
            return True

    has_explicit_agent_tag = any(tg in _PASEO_EXPLICIT_AGENT_TAGS for tg in tags)
    if has_explicit_agent_tag or _has_explicit_paseo_agent_creation_signal(containers, tags):
        return False

    for tg in tags:
        if tg == "single":
            continue
        if tg.startswith(("workspace", "worktree")) or tg in (
            "progress",
            "event",
            "log",
            "warning",
            "status",
            "heartbeat",
        ):
            return True

    all_c_non_ag: List[Dict[str, Any]] = list(containers)
    ws_sub_non_ag: List[Dict[str, Any]] = []
    for base_c in list(containers):
        for sub_k in ("workspace", "Workspace", "worktree", "Worktree"):
            sub_v = base_c.get(sub_k)
            if isinstance(sub_v, dict) and sub_v not in all_c_non_ag:
                all_c_non_ag.append(sub_v)
                ws_sub_non_ag.append(sub_v)

    non_agent_ids: Set[str] = set()
    for c_d in all_c_non_ag:
        for nk in _PASEO_NON_AGENT_RECORD_ID_KEYS:
            nv = str(c_d.get(nk) or "").strip()
            if nv:
                non_agent_ids.add(nv)
    for ws_c in ws_sub_non_ag:
        for wk in ("id", "Id"):
            wv = str(ws_c.get(wk) or "").strip()
            if wv:
                non_agent_ids.add(wv)

    # 无显式 workspace*/worktree*/progress 事件标签时，若携带无法归入 workspaceId/eventId 的通用 Id/id，绝不能当作纯工作区事件静默丢弃！
    for c_d in containers:
        for gk in ("Id", "id"):
            gv = str(c_d.get(gk) or "").strip()
            if gv and gv not in non_agent_ids:
                return False

    if ws_sub_non_ag:
        return True
    for c_d in containers:
        has_ws_only_fields = any(
            k in c_d
            for k in (
                *_PASEO_EXPLICIT_WS_PATH_KEYS,
                "workspaceId",
                "workspace_id",
                "WorkspaceId",
                "worktreeId",
                "worktree_id",
                "WorktreeId",
            )
        )
        if has_ws_only_fields:
            return True
    return False


def _resolve_paseo_cli_home(paseo_env: Optional[Mapping[str, Any]] = None) -> str:
    if isinstance(paseo_env, Mapping):
        env_h = str(paseo_env.get("HOME") or "").strip()
        if env_h:
            return env_h
    os_h = str(os.environ.get("HOME") or "").strip()
    if os_h:
        return os_h
    try:
        return str(Path.home())
    except Exception:
        return ""


def _expand_paseo_tilde_path(raw_p: str, home_dir: str = "") -> str:
    s = str(raw_p or "").strip()
    if not s:
        return ""
    if s == "~" or s.startswith("~/") or (os.name == "nt" and s.startswith("~\\")):
        eff_home = str(home_dir or "").strip() or _resolve_paseo_cli_home(None)
        if not eff_home or is_foreign_os_path(eff_home):
            return s
        if s == "~":
            return os.path.normpath(eff_home)
        tail = s[2:].lstrip("/\\" if os.name == "nt" else "/")
        return os.path.normpath(os.path.join(eff_home, tail)) if tail else os.path.normpath(eff_home)
    return s


def _norm_local_ws_hint_path(raw_p: str) -> str:
    s = str(raw_p or "").strip()
    if not s or is_foreign_os_path(s):
        return s
    try:
        return os.path.realpath(s) if Path(s).exists() else os.path.normpath(os.path.abspath(s))
    except OSError:
        return os.path.normpath(s)


def _collect_paseo_all_path_containers(obj: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Set[int], List[str]]:
    """统一递归收集单条 Paseo 记录（含 `_paseo_raw_envelope`、`data`/`result`/`payload`/`agent` 及多层 `workspace`/`worktree`）中的全部容器、工作区子容器 ID 集与标签。"""
    roots: List[Dict[str, Any]] = [obj]
    raw_env = obj.get("_paseo_raw_envelope")
    if isinstance(raw_env, dict) and raw_env is not obj:
        roots.append(raw_env)

    all_c: List[Dict[str, Any]] = []
    ws_sub_ids: Set[int] = set()
    seen_c_ids: Set[int] = set()
    tags: List[str] = []

    def _add_c(c_obj: Any, *, is_ws_sub: bool = False) -> None:
        if not isinstance(c_obj, dict):
            return
        cid = id(c_obj)
        if is_ws_sub:
            ws_sub_ids.add(cid)
        if cid in seen_c_ids:
            return
        seen_c_ids.add(cid)
        all_c.append(c_obj)
        for tk in ("type", "event", "stage", "kind", "phase", "step", "level", "severity"):
            tv = str(c_obj.get(tk) or "").strip().lower()
            if tv and tv not in tags:
                tags.append(tv)
        for sub_k in (
            "data",
            "Data",
            "result",
            "Result",
            "payload",
            "Payload",
            "agent",
            "Agent",
            "item",
            "Item",
            "record",
            "Record",
            "detail",
            "details",
            "error",
            "Error",
        ):
            sub_v = c_obj.get(sub_k)
            if isinstance(sub_v, dict):
                _add_c(sub_v, is_ws_sub=is_ws_sub)
        for ws_k in ("workspace", "Workspace", "worktree", "Worktree"):
            ws_v = c_obj.get(ws_k)
            if isinstance(ws_v, dict):
                _add_c(ws_v, is_ws_sub=True)

    for r_d in roots:
        base_cs, base_tgs = _collect_paseo_event_containers_and_tags(r_d)
        for b_tg in base_tgs:
            if b_tg not in tags:
                tags.append(b_tg)
        for bc in base_cs:
            _add_c(bc, is_ws_sub=False)

    return (all_c, ws_sub_ids, tags)


def _extract_paseo_workspace_path_hint_and_conflict(
    raw_output: Any,
    *,
    include_generic_agent_cwd: bool = False,
    home_dir: str = "",
) -> Tuple[str, bool]:
    """从 `paseo run` 输出通道中统一递归收集工作区路径证据（含 `payload.workspace` / `result.workspace` / `workspace.worktree` 与所有具身份创建事件的 `Cwd`/`cwd`）及多路径矛盾标记。"""
    if raw_output is None:
        return ("", False)
    txt = (
        raw_output.decode("utf-8", errors="replace").strip()
        if isinstance(raw_output, bytes)
        else str(raw_output).strip()
    )
    if not txt:
        return ("", False)
    parsed_dicts, _had_corrupt = _parse_top_level_json_dicts(txt)
    ws_sub_extra_keys = ("path", "Path", "dir", "Dir", "directory", "Directory")
    raw_paths: List[str] = []
    norm_paths: Set[str] = set()
    has_conflict = False
    for obj in parsed_dicts:
        base_containers, base_tags = _collect_paseo_event_containers_and_tags(obj)
        all_containers, ws_sub_ids, tags = _collect_paseo_all_path_containers(obj)
        is_ws_ready_ev = any(tg in ("workspace_ready", "worktree_ready") for tg in tags)
        is_ws_event = is_ws_ready_ev or any(tg.startswith(("workspace", "worktree")) for tg in tags)
        has_agent_signal = _has_explicit_paseo_agent_creation_signal(base_containers, base_tags)
        if is_ws_event:
            if any(_has_paseo_negative_indicator(tg) for tg in tags) or any(
                _is_paseo_error_or_non_success_container(c_d, require_positive_if_status_present=is_ws_ready_ev)
                for c_d in all_containers
            ):
                has_conflict = True
            for c_d in all_containers:
                for pk in _PASEO_ALL_WS_EVENT_PATH_KEYS:
                    pv = c_d.get(pk)
                    if isinstance(pv, str) and pv.strip():
                        p_clean = _expand_paseo_tilde_path(pv.strip(), home_dir=home_dir)
                        raw_paths.append(p_clean)
                        norm_paths.add(_norm_local_ws_hint_path(p_clean))
        elif has_agent_signal:
            # 具明确身份/创建信号的记录（即便伴随 Status=failed）统一走与 inspect/ls 相同的递归路径冲突收集器！
            c_cwd, c_conf = _extract_paseo_cwd_and_conflict(obj, home_dir=home_dir)
            if c_conf:
                has_conflict = True
            elif c_cwd:
                raw_paths.append(c_cwd)
                norm_paths.add(_norm_local_ws_hint_path(c_cwd))
        else:
            is_err_rec = any(_has_paseo_negative_indicator(tg) for tg in tags) or any(
                _is_paseo_error_or_non_success_container(c_d) for c_d in all_containers
            )
            if is_err_rec:
                continue
            if include_generic_agent_cwd and not _is_paseo_non_agent_event_payload(obj):
                c_cwd2, c_conf2 = _extract_paseo_cwd_and_conflict(obj, home_dir=home_dir)
                if c_conf2:
                    has_conflict = True
                elif c_cwd2:
                    raw_paths.append(c_cwd2)
                    norm_paths.add(_norm_local_ws_hint_path(c_cwd2))
            else:
                for c_d in all_containers:
                    keys_c2 = (
                        (*_PASEO_EXPLICIT_WS_PATH_KEYS, *ws_sub_extra_keys)
                        if id(c_d) in ws_sub_ids
                        else _PASEO_EXPLICIT_WS_PATH_KEYS
                    )
                    for pk in keys_c2:
                        pv = c_d.get(pk)
                        if isinstance(pv, str) and pv.strip():
                            p_clean = _expand_paseo_tilde_path(pv.strip(), home_dir=home_dir)
                            raw_paths.append(p_clean)
                            norm_paths.add(_norm_local_ws_hint_path(p_clean))
    if len(norm_paths) > 1:
        return ("", True)
    if len(norm_paths) == 1 and raw_paths:
        return (raw_paths[0], has_conflict)
    return ("", has_conflict)


def _extract_paseo_workspace_creation_evidence(exc_or_text: Any, *, home_dir: str = "") -> Tuple[bool, str]:
    """核验 Paseo 首启失败输出中是否包含已越过 `workspace_ready` 创建阶段的明确肯定证据，并绑定所有可能路径字段。

    - 仅接受完整顶层 JSON 记录，递归解包 `{"type":"single","data":{...}}` 及多标签结构；
    - 统一标签、状态与错误码判定：错误/超时标签、显式非成功 `status`（如 `timed_out`）与失败/超时 `code`（如 `WORKSPACE_CREATE_TIMEOUT`）
      均严格优先于 `workspace_ready` 阶段标签，立即阻断返回 `(False, "")`！
    """
    if isinstance(exc_or_text, (_PaseoOutcomeUnconfirmedError, SafeWorkerError, SwarmApiError, subprocess.TimeoutExpired)):
        return (False, "")
    raw = str(exc_or_text or "").strip()
    if not raw:
        return (False, "")
    low = raw.lower()
    ws_stage_fail_or_negation_tokens = (
        "workspace_create_failed",
        "workspace_create_timeout",
        "worktree_create_failed",
        "worktree_create_timeout",
        "branch already exists",
        "already exists",
        "already checked out",
        "already used by worktree",
        "failed to create worktree",
        "failed to create workspace",
        "directory not found",
        "not a git repository",
        "before workspace_ready",
        "without workspace_ready",
        "no workspace_ready",
        "workspace_ready failed",
        "waiting for workspace_ready",
    )
    if any(tok in low for tok in ws_stage_fail_or_negation_tokens):
        return (False, "")

    parsed_objs, had_corrupt_json = _parse_top_level_json_dicts(raw)
    if had_corrupt_json and any(tok in low for tok in ("workspace_ready", "worktree_ready", "workspace", "worktree")):
        return (False, "")

    path_keys = _PASEO_ALL_WS_EVENT_PATH_KEYS
    saw_ws_ready_event = False
    receipt_paths: List[str] = []
    for obj in parsed_objs:
        base_containers, _base_tgs = _collect_paseo_event_containers_and_tags(obj)
        all_containers, ws_sub_ids_ev, tags = _collect_paseo_all_path_containers(obj)

        has_neg_tag = any(_has_paseo_negative_indicator(tg) for tg in tags)
        is_ws_ready_tag = any(tg in ("workspace_ready", "worktree_ready") for tg in tags)
        has_ws_tag = is_ws_ready_tag or any(tg.startswith(("workspace", "worktree")) for tg in tags)
        has_ws_sub = bool(ws_sub_ids_ev) or any(
            any(
                k in c_d
                for k in (
                    *_PASEO_EXPLICIT_WS_PATH_KEYS,
                    "workspaceId",
                    "workspace_id",
                    "WorkspaceId",
                    "worktreeId",
                    "worktree_id",
                    "WorktreeId",
                    "workspace",
                    "worktree",
                )
            )
            for c_d in all_containers
        )
        mentions_ws_in_err = any(
            any(
                w_tok in str(c_d.get(ek) or "").lower()
                for ek in ("code", "Code", "errorCode", "error_code", "message", "Message", "error", "err", "reason", "Reason")
                for w_tok in ("workspace", "worktree", "branch")
            )
            for c_d in all_containers
        )
        if has_neg_tag and (is_ws_ready_tag or has_ws_tag or has_ws_sub or mentions_ws_in_err):
            return (False, "")
        if not is_ws_ready_tag and not (has_ws_sub and has_ws_tag):
            continue
        if has_neg_tag:
            return (False, "")
        for c_chk in all_containers:
            if _is_paseo_error_or_non_success_container(c_chk, require_positive_if_status_present=is_ws_ready_tag):
                return (False, "")
            for msg_k in ("message", "Message", "reason", "Reason"):
                msg_low = str(c_chk.get(msg_k) or "").strip()
                if msg_low and _has_paseo_negative_indicator(msg_low):
                    return (False, "")
        if not is_ws_ready_tag:
            for c_dict_prep in all_containers:
                for k_wt_prep in path_keys:
                    raw_vp = c_dict_prep.get(k_wt_prep)
                    if isinstance(raw_vp, str) and raw_vp.strip():
                        receipt_paths.append(raw_vp.strip())
            continue
        saw_ws_ready_event = True
        found_in_obj = False
        for c_dict in all_containers:
            for k_wt in path_keys:
                raw_v = c_dict.get(k_wt)
                if isinstance(raw_v, str) and raw_v.strip():
                    receipt_paths.append(raw_v.strip())
                    found_in_obj = True
        if not found_in_obj:
            return (False, "")

    # 若文本中出现过 workspace_ready / worktree_ready 字样但未能解析出合法肯定回执（如损坏 JSON、未知包装或否定状态），严禁回退到 AGENT_CREATE_FAILED 猜测！
    if ("workspace_ready" in low or "worktree_ready" in low) and not saw_ws_ready_event:
        return (False, "")

    canonical_receipt = ""
    if receipt_paths:
        exp_receipts: List[str] = []
        norm_set: Set[str] = set()
        for rp_cand in receipt_paths:
            rp_exp = _expand_paseo_tilde_path(rp_cand, home_dir=home_dir)
            if is_foreign_os_path(rp_exp):
                return (False, "")
            try:
                norm_p = os.path.realpath(rp_exp) if Path(rp_exp).exists() else os.path.normpath(os.path.abspath(rp_exp))
            except OSError:
                return (False, "")
            exp_receipts.append(rp_exp)
            norm_set.add(norm_p)
        if len(norm_set) > 1:
            return (False, "")
        canonical_receipt = exp_receipts[0]

    if saw_ws_ready_event and not canonical_receipt:
        return (False, "")

    has_agent_stage_err = bool(re.search(r"(?im)(?:^|[\s:\[{(\"'])agent_create_failed\b", raw))
    has_evidence = bool(saw_ws_ready_event or has_agent_stage_err)
    return (has_evidence, canonical_receipt)


def resolve_worker_turn_timeouts(
    provider_model: str,
    *,
    reasoning_effort: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
    base_env: Optional[Dict[str, str]] = None,
) -> Tuple[float, float]:
    """按模型推理挡位、环境变量与任务参数解析 (max_wall_timeout_sec, idle_timeout_sec)。

    - 高强度深度推理/多模态挡位 (`xhigh` / `max` / `ultra` / `persistent`)：墙钟上限 2700s (45m)，无进展空闲超时 900s (15m)；
    - `high` 挡位：墙钟上限 1800s (30m)，无进展空闲超时 900s (15m)；
    - `medium` / `low` 及其他默认挡位：墙钟上限 1200s (20m)，无进展空闲超时 600s (10m)；
    - 支持环境变量 `MATRIX_SWARM_TURN_TIMEOUT_SEC` / `MATRIX_SWARM_TURN_IDLE_TIMEOUT_SEC`（兼容 `MATRIX_SWARM_CLI_*`）
      及任务参数 `timeout_sec` / `max_timeout_sec` / `idle_timeout_sec` 显式覆盖。
    """
    _clean_pm, model_slug, _fam, eff_tier = split_provider_model_and_effort(
        provider_model or "codex/gpt-6.3-astra@max",
        explicit_effort=reasoning_effort,
    )
    tier_low = str(eff_tier or "").strip().lower()
    slug_low = str(model_slug or "").strip().lower()
    if tier_low in ("xhigh", "max", "ultra", "persistent") or slug_low.endswith(("-xhigh", "-max", "-ultra")):
        wall_sec = 2700.0
        idle_sec = 900.0
    elif tier_low == "high" or slug_low.endswith("-high"):
        wall_sec = 1800.0
        idle_sec = 900.0
    else:
        wall_sec = 1200.0
        idle_sec = 600.0

    def _parse_pos_float(val: Any) -> Optional[float]:
        if val is None or isinstance(val, bool):
            return None
        s = str(val).strip()
        if not s:
            return None
        try:
            f = float(s)
            if f > 0.0 and f == f and f != float("inf"):
                return f
        except ValueError:
            pass
        return None

    env_d = base_env if base_env is not None else os.environ
    p_d = params if isinstance(params, dict) else {}

    explicit_wall = (
        _parse_pos_float(p_d.get("max_timeout_sec"))
        or _parse_pos_float(p_d.get("timeout_sec"))
        or _parse_pos_float(env_d.get("MATRIX_SWARM_TURN_TIMEOUT_SEC"))
        or _parse_pos_float(env_d.get("MATRIX_SWARM_CLI_TIMEOUT_SEC"))
    )
    explicit_idle = (
        _parse_pos_float(p_d.get("idle_timeout_sec"))
        or _parse_pos_float(env_d.get("MATRIX_SWARM_TURN_IDLE_TIMEOUT_SEC"))
        or _parse_pos_float(env_d.get("MATRIX_SWARM_CLI_IDLE_TIMEOUT_SEC"))
    )
    if explicit_wall is not None:
        wall_sec = explicit_wall
    if explicit_idle is not None:
        idle_sec = explicit_idle
        if explicit_wall is None and idle_sec > wall_sec:
            wall_sec = idle_sec
    idle_sec = min(idle_sec, wall_sec)
    return (wall_sec, idle_sec)


def redact_sensitive_text(text: str) -> str:
    """脱敏异常日志中的 OAuth URL、凭证字段及 Bearer 令牌，禁止敏感信息外泄。"""
    if not text:
        return ""
    out = _OAUTH_URL_RE.sub("https://accounts.google.com/<REDACTED>", text)
    out = _BEARER_RE.sub(r"\1<REDACTED>", out)
    out = _KV_SECRET_RE.sub(r"\1\2<REDACTED>", out)
    return out


def classify_safe_worker_error(
    *,
    driver: str,
    family: str,
    returncode: Optional[int] = None,
    raw_text: str = "",
    timed_out: bool = False,
) -> Tuple[str, str]:
    """先分类再生成白名单安全错误摘要（禁回传原 argv、prompt、OAuth URL 或未知原文）。

    返回 (block_kind, safe_message)，block_kind 为 "quota" 或 "error"。
    """
    if detect_quota_exhaustion(raw_text):
        return "quota", f"{driver} quota exhausted (family={family})"
    if detect_auth_error(raw_text):
        return "error", f"{driver} authentication required (family={family}); check AGY_CLI_FORCE_FILE_TOKEN_STORAGE/token"
    if timed_out:
        return "error", f"{driver} turn timed out (family={family})"
    if returncode is not None and returncode != 0:
        return "error", f"{driver} exited with code {returncode} (family={family})"
    return "error", f"{driver} worker failed (family={family})"


SCRATCH_ROOT_NAME = "matrix-swarm-scratch"
SCRATCH_TTL_SEC = 24 * 3600
SCRATCH_HEARTBEAT_FILE = ".matrix-heartbeat"
SCRATCH_OWNER_FILE = ".matrix-owner.json"
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_SCRATCH_LEAF_NAME_RE = re.compile(r"^([a-zA-Z0-9_-]+)-([0-9a-f]{12})$")
_BOARD_READ_POST_TOOLS = (
    "read_board",
    "post_message",
    "swarm_wait",
)
_BOARD_EXACT_ALLOW_NAMES = frozenset(
    list(_BOARD_READ_POST_TOOLS) + [f"mcp__matrix-swarm__{t}" for t in _BOARD_READ_POST_TOOLS]
)


def _sanitize_slug(raw: str, fallback: str = "x") -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", (raw or "").strip()).strip("-")[:48]
    return cleaned or fallback


def _member_scratch_tag(raw: str, fallback: str = "member") -> str:
    """为成员生成带原始名称短哈希的目录标签，避免 r 与 r- 清洗后同名碰撞。"""
    digest = hashlib.sha256((raw or "").encode("utf-8")).hexdigest()[:8]
    return f"{_sanitize_slug(raw, fallback)}-{digest}"


def get_scratch_root() -> Path:
    return Path(tempfile.gettempdir()) / SCRATCH_ROOT_NAME


def _scratch_leaf_parts(raw_path: str) -> Optional[Tuple[str, str]]:
    """验证路径严格为 <scratch_root>/<swarm>/<member-rand> 两层叶目录且逐级无符号链接。"""
    s = (raw_path or "").strip()
    if not s or is_foreign_os_path(s):
        return None
    root_abs = Path(os.path.abspath(str(get_scratch_root())))
    cand_abs = Path(os.path.abspath(s))
    try:
        rel_parts = cand_abs.relative_to(root_abs).parts
    except ValueError:
        return None
    if len(rel_parts) != 2:
        return None
    if root_abs.is_symlink():
        return None
    swarm_dir = root_abs / rel_parts[0]
    leaf_dir = swarm_dir / rel_parts[1]
    if swarm_dir.is_symlink() or leaf_dir.is_symlink():
        return None
    try:
        root_real = Path(os.path.realpath(str(root_abs)))
        leaf_real = Path(os.path.realpath(str(leaf_dir)))
        real_parts = leaf_real.relative_to(root_real).parts
    except (OSError, ValueError):
        return None
    if len(real_parts) != 2:
        return None
    return rel_parts[0], rel_parts[1]


def is_scratch_path(raw_path: str) -> bool:
    """判断路径是否位于受管 scratch 根目录之下（防止前缀字符串伪造与群目录误认）。"""
    s = (raw_path or "").strip()
    if not s or is_foreign_os_path(s):
        return False
    root_abs = Path(os.path.abspath(str(get_scratch_root())))
    cand_abs = Path(os.path.abspath(s))
    try:
        cand_abs.relative_to(root_abs)
        if cand_abs != root_abs:
            return True
    except ValueError:
        pass
    try:
        root_real = Path(os.path.realpath(str(root_abs)))
        cand_real = Path(os.path.realpath(str(cand_abs)))
        cand_real.relative_to(root_real)
        return cand_real != root_real
    except (OSError, ValueError):
        return False


def is_scratch_path_or_root(raw_path: str) -> bool:
    """判断路径是否为受管 scratch 根目录本身或其下任意子路径。"""
    s = (raw_path or "").strip()
    if not s or is_foreign_os_path(s):
        return False
    root_abs = Path(os.path.abspath(str(get_scratch_root())))
    cand_abs = Path(os.path.abspath(s))
    if cand_abs == root_abs:
        return True
    try:
        root_real = Path(os.path.realpath(str(root_abs)))
        cand_real = Path(os.path.realpath(str(cand_abs)))
        if cand_real == root_real:
            return True
    except OSError:
        pass
    return is_scratch_path(s)


def _write_scratch_owner(scratch_dir: Path, swarm_id: str, member_name: str) -> None:
    """写入 0o600 属主元数据文件，防止 slug 碰撞或目录伪造导致跨群/跨成员复用与误删。"""
    owner_path = scratch_dir / SCRATCH_OWNER_FILE
    payload = json.dumps(
        {"swarm_id": swarm_id, "member_name": member_name},
        ensure_ascii=False,
    ).encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(owner_path), flags, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    try:
        os.chmod(str(owner_path), 0o600)
    except OSError:
        pass


def _scratch_owner_matches(leaf_dir: Path, expected_swarm_id: str, expected_member: str) -> bool:
    """校验叶目录属主元数据非符号链接、可解析且精确匹配原始 swarm_id 与 member_name。"""
    owner_path = leaf_dir / SCRATCH_OWNER_FILE
    if owner_path.is_symlink() or not owner_path.is_file():
        return False
    try:
        data = json.loads(owner_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(data, dict):
        return False
    if expected_swarm_id and data.get("swarm_id") != expected_swarm_id:
        return False
    if expected_member and data.get("member_name") != expected_member:
        return False
    return True


def _touch_scratch_heartbeat(scratch_dir: Path) -> None:
    try:
        hb = scratch_dir / SCRATCH_HEARTBEAT_FILE
        if hb.is_symlink():
            return
        hb.touch(exist_ok=True)
        now = time.time()
        os.utime(str(hb), (now, now))
        os.utime(str(scratch_dir), (now, now))
    except OSError:
        pass


def cleanup_expired_scratch(
    max_age_sec: int = SCRATCH_TTL_SEC,
    active_paths: Sequence[str] = (),
) -> int:
    """清理超过 TTL 且非活跃的受管 scratch 叶目录（逐级跳过符号链接）。"""
    root = get_scratch_root()
    if root.is_symlink() or not root.is_dir():
        return 0
    active_real = {os.path.realpath(p) for p in active_paths if p and not is_foreign_os_path(p)}
    now = time.time()
    removed = 0
    try:
        for swarm_dir in list(root.iterdir()):
            if swarm_dir.is_symlink() or not swarm_dir.is_dir():
                continue
            for entry in list(swarm_dir.iterdir()):
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if _scratch_leaf_parts(str(entry)) is None:
                    continue
                if os.path.realpath(str(entry)) in active_real:
                    continue
                try:
                    mtime = entry.stat().st_mtime
                    hb = entry / SCRATCH_HEARTBEAT_FILE
                    if hb.is_file() and not hb.is_symlink():
                        mtime = max(mtime, hb.stat().st_mtime)
                    age = now - mtime
                except OSError:
                    continue
                if age >= max_age_sec:
                    shutil.rmtree(str(entry), ignore_errors=True)
                    removed += 1
            try:
                if not any(swarm_dir.iterdir()):
                    swarm_dir.rmdir()
            except OSError:
                pass
    except OSError:
        return removed
    return removed


def ensure_scratch_dir(
    swarm_id: str,
    member_name: str,
    *,
    active_paths: Sequence[str] = (),
) -> Path:
    """按群/成员/随机后缀创建 0o700 私有隔离只读 scratch 目录，拒绝符号链接。"""
    cleanup_expired_scratch(active_paths=active_paths)
    root = get_scratch_root()
    if root.is_symlink():
        raise SafeWorkerError("CROSS_NODE_REPO_NOT_FOUND: invalid scratch root", is_quota=False)
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(str(root), 0o700)
    except OSError:
        raise SafeWorkerError("CROSS_NODE_REPO_NOT_FOUND: scratch root unavailable", is_quota=False)

    swarm_dir = root / _sanitize_slug(swarm_id, "swarm")
    if swarm_dir.is_symlink():
        raise SafeWorkerError("CROSS_NODE_REPO_NOT_FOUND: invalid scratch directory", is_quota=False)
    try:
        swarm_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(str(swarm_dir), 0o700)
    except OSError:
        raise SafeWorkerError("CROSS_NODE_REPO_NOT_FOUND: scratch directory unavailable", is_quota=False)

    mem_tag = _member_scratch_tag(member_name, "member")
    for _ in range(5):
        cand = swarm_dir / f"{mem_tag}-{secrets.token_hex(6)}"
        if cand.exists() or cand.is_symlink():
            continue
        try:
            cand.mkdir(mode=0o700, exist_ok=False)
            os.chmod(str(cand), 0o700)
            try:
                _write_scratch_owner(cand, swarm_id, member_name)
            except OSError:
                shutil.rmtree(str(cand), ignore_errors=True)
                raise
            _touch_scratch_heartbeat(cand)
            return cand
        except FileExistsError:
            continue
        except OSError:
            break
    raise SafeWorkerError("CROSS_NODE_REPO_NOT_FOUND: scratch allocation failed", is_quota=False)


def cleanup_scratch_dir(
    raw_path: str,
    *,
    expected_swarm_id: str = "",
    expected_member: str = "",
) -> None:
    """安全回收受管 scratch 叶目录（绝不删除群目录本身、绝不跨群/跨成员误删、绝不跟随链接）。"""
    parts = _scratch_leaf_parts(raw_path)
    if parts is None:
        return
    if expected_swarm_id and parts[0] != _sanitize_slug(expected_swarm_id, "swarm"):
        return
    if expected_member:
        m = _SCRATCH_LEAF_NAME_RE.match(parts[1])
        if m is None or m.group(1) != _member_scratch_tag(expected_member, "member"):
            return
    root_abs = Path(os.path.abspath(str(get_scratch_root())))
    parent = root_abs / parts[0]
    leaf = parent / parts[1]
    if (expected_swarm_id or expected_member) and not _scratch_owner_matches(leaf, expected_swarm_id, expected_member):
        return
    if leaf.is_dir():
        shutil.rmtree(str(leaf), ignore_errors=True)
    try:
        if parent.is_dir() and not parent.is_symlink() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass


def _is_valid_git_repo_dir(raw_dir: str) -> bool:
    if not raw_dir or is_foreign_os_path(raw_dir) or not os.path.isdir(raw_dir):
        return False
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=raw_dir,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5.0,
        )
        return proc.returncode == 0 and bool(proc.stdout.strip())
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return False


def _is_worktree_registered(repo_root: str, wt_path: str, expected_branch: str = "") -> bool:
    """校验 worktree_path 确实登记在 repo_root 名下，且（若指定分支）当前分支一致。"""
    if not _is_valid_git_repo_dir(wt_path):
        return False
    target_real = os.path.realpath(wt_path)
    repo_real = os.path.realpath(repo_root)
    registered = target_real == repo_real
    if not registered:
        try:
            proc = subprocess.run(
                ["git", "worktree", "list", "--porcelain"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=5.0,
            )
            if proc.returncode != 0:
                return False
            for line in proc.stdout.splitlines():
                if line.startswith("worktree "):
                    wt_entry = line[len("worktree "):].strip()
                    if wt_entry and os.path.realpath(wt_entry) == target_real:
                        registered = True
                        break
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            return False
    if not registered:
        return False
    if expected_branch:
        try:
            bproc = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=wt_path,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=5.0,
            )
            if bproc.returncode != 0 or bproc.stdout.strip() != expected_branch:
                return False
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            return False
    return True


def _is_readonly_scratch_driver_safe(driver: str, provider_model: str) -> bool:
    """仅允许具备 CLI 级强隔离工具/只读参数的驱动（cli + claude/codex）进入 scratch；paseo 与 agy 禁降级。"""
    if driver != "cli":
        return False
    _clean_pm, _model, fam, _effort = split_provider_model_and_effort(provider_model or "codex/gpt-6.3-astra@max")
    return fam in ("claude", "codex")


def resolve_worker_cwd(
    repo_root: str,
    *,
    worktree_path: str = "",
    workspace_mode: str = "inherit",
    role: str = "",
    owned_paths: Sequence[str] = (),
    branch_name: str = "",
    swarm_id: str = "",
    member_name: str = "",
    driver: str = "paseo",
    provider_model: str = "",
    active_paths: Sequence[str] = (),
) -> Tuple[str, bool, str]:
    """统一校验并解析 Worker 工作目录，返回 (eff_cwd, is_scratch, cwd_note)。

    严格红线：
    - 缺失 role 元数据时阻断，禁默认 author；
    - 先校验 repo_root：显式非空 repo_root 若为异机路径或本机不存在，禁借他人 worktree 绕过、禁降级；
    - 两类 verifier 指向非空 repo_root 时亦须为有效 Git 仓；无仓空根下两类 verifier 一律阻断；
    - 仅空根 + inherit + 无 owned/branch + researcher + 可强制隔离驱动（claude/codex）允许进私有 scratch。
    """
    role_val = (role or "").strip()
    if not role_val:
        raise SafeWorkerError("CROSS_NODE_REPO_NOT_FOUND: missing member role metadata", is_quota=False)

    ws_mode = (workspace_mode or "inherit").strip()
    has_owned = bool(owned_paths)
    exp_branch = (branch_name or "").strip()
    has_branch = bool(exp_branch)
    is_verifier = role_val in ("verifier", "visual-verifier")
    is_write_task = (
        ws_mode in ("worktree", "branch")
        or has_owned
        or has_branch
        or (role_val not in ("researcher", "verifier", "visual-verifier"))
    )
    wt_val = (worktree_path or "").strip()
    raw_repo = (repo_root or "").strip()

    # 1. 先校验目标 repo_root 本身（绝不允许用受管 scratch 冒充普通目录或用他人 worktree 绕过缺失/异机目标仓）
    if raw_repo:
        if is_scratch_path_or_root(raw_repo):
            raise SafeWorkerError(
                "CROSS_NODE_REPO_NOT_FOUND: managed scratch directory cannot be used as repo_root",
                is_quota=False,
            )
        if is_foreign_os_path(raw_repo) or not os.path.isdir(raw_repo):
            raise SafeWorkerError(
                "CROSS_NODE_REPO_NOT_FOUND: target repository unavailable on this node",
                is_quota=False,
            )
        if (is_write_task or is_verifier) and not _is_valid_git_repo_dir(raw_repo):
            raise SafeWorkerError(
                "CROSS_NODE_REPO_NOT_FOUND: target path is not a git repository",
                is_quota=False,
            )
        if wt_val:
            if is_scratch_path_or_root(wt_val) or is_foreign_os_path(wt_val) or not os.path.isdir(wt_val):
                raise SafeWorkerError("CROSS_NODE_REPO_NOT_FOUND: existing worktree unavailable", is_quota=False)
            if is_write_task or is_verifier:
                if ws_mode in ("worktree", "branch") and os.path.realpath(wt_val) == os.path.realpath(raw_repo):
                    raise SafeWorkerError(
                        "CROSS_NODE_REPO_NOT_FOUND: worktree_path cannot point to main repository",
                        is_quota=False,
                    )
                if not _is_worktree_registered(raw_repo, wt_val, expected_branch=exp_branch if ws_mode in ("worktree", "branch") else ""):
                    raise SafeWorkerError("CROSS_NODE_REPO_NOT_FOUND: worktree does not belong to target repo", is_quota=False)
            elif os.path.realpath(wt_val) != os.path.realpath(raw_repo):
                raise SafeWorkerError("CROSS_NODE_REPO_NOT_FOUND: worktree does not match target directory", is_quota=False)
            return wt_val, False, "worktree"
        return raw_repo, False, "local_repo"

    # 2. 空根场景：严禁写任务、两类 verifier 或无强制隔离驱动进入 scratch
    if is_write_task:
        raise SafeWorkerError(
            "CROSS_NODE_REPO_NOT_FOUND: repository root required for write task",
            is_quota=False,
        )
    if is_verifier:
        raise SafeWorkerError(
            "CROSS_NODE_REPO_NOT_FOUND: verifier requires repository root",
            is_quota=False,
        )
    if not _is_readonly_scratch_driver_safe(driver, provider_model):
        raise SafeWorkerError(
            "CROSS_NODE_REPO_NOT_FOUND: readonly scratch unsupported for unrestricted driver",
            is_quota=False,
        )
    if wt_val:
        parts = _scratch_leaf_parts(wt_val)
        safe_swarm = _sanitize_slug(swarm_id, "swarm")
        mem_tag = _member_scratch_tag(member_name, "member")
        leaf_match = _SCRATCH_LEAF_NAME_RE.match(parts[1]) if parts is not None else None
        leaf_path = Path(wt_val)
        if (
            parts is not None
            and parts[0] == safe_swarm
            and leaf_match is not None
            and leaf_match.group(1) == mem_tag
            and leaf_path.is_dir()
            and _scratch_owner_matches(leaf_path, swarm_id, member_name)
        ):
            _touch_scratch_heartbeat(leaf_path)
            return wt_val, True, "scratch_readonly"
        raise SafeWorkerError("CROSS_NODE_REPO_NOT_FOUND: existing scratch directory invalid", is_quota=False)

    sdir = ensure_scratch_dir(swarm_id, member_name, active_paths=active_paths)
    return str(sdir), True, "scratch_readonly"


def _is_board_mcp_tool_name(tool_name: str) -> bool:
    """精确匹配只读黑板收发工具，严禁放行管理工具 swarm 或通配前缀。"""
    low = (tool_name or "").strip().lower()
    return low in _BOARD_EXACT_ALLOW_NAMES


def _scratch_sandbox_notice() -> str:
    return (
        "Workspace notice: Running in an isolated cross-node board-only scratch sandbox "
        "(NO repository mounted, NOT code-verified). Rely strictly on board #seq context; "
        "do not inspect or modify host filesystem paths."
    )


class SafeWorkerError(RuntimeError):
    """携带分类结果与白名单脱敏摘要的 Worker 执行异常。"""

    def __init__(self, safe_message: str, *, is_quota: bool = False) -> None:
        super().__init__(safe_message)
        self.is_quota = bool(is_quota)
        self.safe_message = safe_message


class _HubOwnershipVerificationError(SafeWorkerError):
    """表示启动前或降级前向 Hub 核验任务/席位代际归属失败（严禁误当作 Paseo 创建错误重试或降级 CLI）。"""


def _unwrap_paseo_payload(obj: Any) -> Dict[str, Any]:
    """解包 Paseo CLI 0.22+ 可能包裹的 `{"type":"single","data":{...}}` 或 `{"agent":{...}}` 外壳。"""
    if not isinstance(obj, dict):
        return {}
    if obj.get("type") == "single" and isinstance(obj.get("data"), dict):
        inner_d = obj["data"]
        if (
            not any(k in inner_d for k in ("AgentId", "agentId", "agent_id"))
            and isinstance(inner_d.get("agent"), dict)
        ):
            return inner_d["agent"]
        return inner_d
    if (
        not any(k in obj for k in ("AgentId", "agentId", "agent_id"))
        and isinstance(obj.get("agent"), dict)
    ):
        return obj["agent"]
    return obj


def _extract_paseo_agent_id_and_conflict(
    obj: Any,
    *,
    is_spawn_event_stream: bool = False,
    allow_failed_session_state: bool = False,
) -> Tuple[str, bool]:
    """严格区分 `agentId` 与工作区/事件/错误记录 `id`。

    - `allow_failed_session_state=False`（用于 `paseo run` 输出与 `paseo send` 回执）：拒绝任何失败/错误记录的通用 ID；
    - `allow_failed_session_state=True`（用于 `paseo ls --json` 已建会话清单对账）：即便已建会话当前 `Status=failed/error` 也必须提取会话 ID 计入对账命中并纳入待清账本！
    """
    if not isinstance(obj, dict):
        return ("", False)
    containers, tags = _collect_paseo_event_containers_and_tags(obj)
    if not allow_failed_session_state:
        if any(_has_paseo_negative_indicator(tg) for tg in tags):
            return ("", False)
        if any(_is_paseo_error_or_non_success_container(c_d) for c_d in containers):
            return ("", False)

    agent_sub_ids: Set[int] = set()
    ws_sub_containers: List[Dict[str, Any]] = []
    for c_d in containers:
        for ag_k in ("agent", "Agent"):
            sub_ag = c_d.get(ag_k)
            if isinstance(sub_ag, dict):
                agent_sub_ids.add(id(sub_ag))
        for ws_k in ("workspace", "Workspace", "worktree", "Worktree"):
            sub_ws = c_d.get(ws_k)
            if isinstance(sub_ws, dict) and sub_ws not in ws_sub_containers:
                ws_sub_containers.append(sub_ws)

    non_agent_ids: Set[str] = set()
    for c_d in [*containers, *ws_sub_containers]:
        for nk in _PASEO_NON_AGENT_RECORD_ID_KEYS:
            nv = str(c_d.get(nk) or "").strip()
            if nv:
                non_agent_ids.add(nv)
    for ws_c in ws_sub_containers:
        for wk in ("id", "Id"):
            wv = str(ws_c.get(wk) or "").strip()
            if wv:
                non_agent_ids.add(wv)

    explicit_agent_ids: List[str] = []
    for c_d in containers:
        for ak in ("AgentId", "agentId", "agent_id"):
            av = str(c_d.get(ak) or "").strip()
            if av and av not in explicit_agent_ids:
                explicit_agent_ids.append(av)
        if id(c_d) in agent_sub_ids:
            for ak2 in ("Id", "id"):
                av2 = str(c_d.get(ak2) or "").strip()
                if av2 and av2 not in explicit_agent_ids:
                    explicit_agent_ids.append(av2)

    if len(explicit_agent_ids) > 1:
        return ("", True)
    if len(explicit_agent_ids) == 1:
        exp_aid = explicit_agent_ids[0]
        if exp_aid in non_agent_ids:
            return ("", True)
        for c_d in containers:
            if id(c_d) in agent_sub_ids:
                continue
            for gk in ("Id", "id"):
                gen_v = str(c_d.get(gk) or "").strip()
                if gen_v and gen_v != exp_aid and gen_v not in non_agent_ids:
                    return ("", True)
        return (exp_aid, False)

    has_explicit_agent_tag = any(tg in _PASEO_EXPLICIT_AGENT_TAGS for tg in tags)
    has_ws_only_fields = bool(ws_sub_containers) or any(
        k in c_d
        for c_d in containers
        for k in (
            *_PASEO_EXPLICIT_WS_PATH_KEYS,
            "workspaceId",
            "workspace_id",
            "WorkspaceId",
            "worktreeId",
            "worktree_id",
            "WorktreeId",
        )
    )
    # 在 paseo run 事件流中，若无显式 agentId 却同时出现 workspaceId/eventId/worktreePath/WorkspacePath（例如带通用 Id + WorkspacePath），身份归属不明，必须走 spawn_nonce 对账！
    if is_spawn_event_stream and (bool(non_agent_ids) or has_ws_only_fields):
        return ("", True)

    generic_ids: List[str] = []
    saw_non_agent_generic_collision = False
    for c_d in containers:
        for gk in ("Id", "id"):
            g_v = str(c_d.get(gk) or "").strip()
            if not g_v:
                continue
            if g_v in non_agent_ids:
                saw_non_agent_generic_collision = True
                continue
            if g_v not in generic_ids:
                generic_ids.append(g_v)

    if len(generic_ids) > 1:
        return ("", True)
    if len(generic_ids) == 1:
        return (generic_ids[0], False)
    if (saw_non_agent_generic_collision or is_spawn_event_stream) and has_explicit_agent_tag:
        return ("", True)
    return ("", False)


def _extract_paseo_id(obj: Any) -> str:
    aid, has_conflict = _extract_paseo_agent_id_and_conflict(obj)
    if has_conflict:
        return ""
    return aid


def _extract_paseo_cwd_and_conflict(obj: Any, *, home_dir: str = "") -> Tuple[str, bool]:
    """从单条 Paseo `ls` / `inspect` / `run` 记录（含 `_paseo_raw_envelope`、`payload`/`result` 及多层 `workspace`/`worktree`）统一递归收集全部工作目录路径并检测记录内多路径冲突。"""
    if not isinstance(obj, dict):
        return ("", False)
    all_c, ws_sub_ids, _tags = _collect_paseo_all_path_containers(obj)

    base_cwd_keys = ("Cwd", "cwd", *_PASEO_EXPLICIT_WS_PATH_KEYS)
    ws_extra_keys = ("path", "Path", "dir", "Dir", "directory", "Directory")

    expanded_paths: List[str] = []
    norm_paths: Set[str] = set()
    for c_d in all_c:
        keys_for_c = (*base_cwd_keys, *ws_extra_keys) if id(c_d) in ws_sub_ids else base_cwd_keys
        for pk in keys_for_c:
            raw_v = c_d.get(pk)
            if not isinstance(raw_v, str) or not raw_v.strip():
                continue
            exp_p = _expand_paseo_tilde_path(raw_v.strip(), home_dir=home_dir)
            if not exp_p:
                continue
            expanded_paths.append(exp_p)
            norm_paths.add(_norm_local_ws_hint_path(exp_p))

    if len(norm_paths) > 1:
        return ("", True)
    if len(norm_paths) == 1 and expanded_paths:
        return (expanded_paths[0], False)
    return ("", False)


def _extract_paseo_cwd(obj: Any, *, home_dir: str = "") -> str:
    cwd_val, has_conf = _extract_paseo_cwd_and_conflict(obj, home_dir=home_dir)
    if has_conf:
        return ""
    return cwd_val


def build_worker_bootstrap_prompt(
    params: Dict[str, Any],
    swarm_id: str,
    *,
    is_scratch: bool = False,
    board_messages: Optional[Sequence[Dict[str, Any]]] = None,
    head_seq: int = 0,
    compact_seq: int = 0,
    omitted_count: int = 0,
    truncated_count: int = 0,
) -> str:
    """生成下发给 Paseo / CLI Worker 的自包含启动 Brief（保住 #1 与 [epoch] 基线，诚实标注截断并免除首轮空转）。"""
    member = str(params.get("member_name") or "worker")
    role = str(params.get("role") or "author")
    owned = params.get("owned_paths") or []
    brief = str(params.get("brief") or "").strip()
    fork_ctx = str(params.get("fork_context") or "").strip()

    parts = [
        f"[Matrix Swarm {swarm_id}] You are @{member} (role: {role}).",
    ]
    if is_scratch:
        parts.append(_scratch_sandbox_notice())
    if owned:
        parts.append(f"Owned paths (ONLY edit files inside these paths): {', '.join(owned)}")
    elif role == "visual-verifier":
        parts.append(
            "Read-only visual/UI verifier: DO NOT modify product source files; audit UI layout, theme tokens, "
            "screenshots/DOM rendering, and UX consistency, then report defects by @author."
        )
    elif role == "verifier":
        parts.append("Read-only code verifier: DO NOT modify product source files; run tests/checks and report defects by @author.")

    partial_baseline = bool(omitted_count > 0 or truncated_count > 0)
    brief_post_seq = int(params.get("brief_seq") or 0)
    if board_messages:
        valid_bms: List[Dict[str, Any]] = []
        for bm in list(board_messages):
            if not isinstance(bm, dict):
                continue
            bm_seq = int(bm.get("seq") or 0)
            b_body = str(bm.get("body") or "").strip()
            is_self_brief = bool(
                (brief_post_seq > 0 and bm_seq == brief_post_seq)
                or (brief and b_body == f"@{member} {brief}")
                or (
                    brief
                    and bm.get("kind") == "brief"
                    and (
                        b_body.startswith(f"@{member} ")
                        or (isinstance(bm.get("meta"), dict) and bm["meta"].get("target_member") == member)
                    )
                )
            )
            if is_self_brief:
                if brief_post_seq <= 0 and bm_seq > 0:
                    brief_post_seq = bm_seq
                continue
            valid_bms.append(bm)
        # 始终优先钉住 #1 目标帖、compact_seq 阶段 [epoch] 基线帖以及直接 @ 本成员的帖，剩余配额取最新尾窗
        pinned_seqs = {
            int(m.get("seq") or 0)
            for m in valid_bms
            if int(m.get("seq") or 0) in (1, int(compact_seq or 0))
            or m.get("kind") == "epoch"
            or m.get("tag") == "[epoch]"
            or member in (m.get("mentions") or [])
            or bool(m.get("targeted_viewer"))
        }
        chosen_map: Dict[int, Dict[str, Any]] = {
            int(m.get("seq") or 0): m for m in valid_bms if int(m.get("seq") or 0) in pinned_seqs
        }
        for m in reversed(valid_bms):
            if len(chosen_map) >= 10:
                break
            s_no = int(m.get("seq") or 0)
            if s_no not in chosen_map:
                chosen_map[s_no] = m
        if len(chosen_map) < len(valid_bms):
            partial_baseline = True
        ctx_lines: List[str] = []
        for s_no in sorted(chosen_map.keys()):
            bm = chosen_map[s_no]
            b_body = str(bm.get("body") or "").strip()
            if bm.get("truncated"):
                partial_baseline = True
            is_pinned_base = (
                s_no in (1, int(compact_seq or 0))
                or bm.get("kind") in ("epoch", "digest")
                or bm.get("tag") == "[epoch]"
                or bool(bm.get("coalesced_seqs"))
            )
            cap_chars = 2400 if is_pinned_base else 520
            if len(b_body) > cap_chars:
                partial_baseline = True
                shown_body = f"{b_body[:cap_chars].rstrip()} ... [clipped; call read_board(seq={s_no}, full=true) for full text]"
            else:
                shown_body = b_body
            ctx_lines.append(
                f"  #{s_no} [{bm.get('channel', 'main')}] {bm.get('author')}: {shown_body}"
            )
        if ctx_lines:
            status_lbl = (
                f"partial/summarized up to #{head_seq}; call read_board(since=0) or read_board(seq=<N>, full=true) if earlier/folded details are needed"
                if partial_baseline
                else f"complete up to #{head_seq}"
            )
            parts.append(f"Board baseline ({status_lbl}):\n" + "\n".join(ctx_lines))

    if fork_ctx:
        parts.append(f"Prior fork context:\n{fork_ctx}")

    def _make_rules_block(is_part: bool) -> str:
        head_note_l = f" up to #{head_seq}" if head_seq > 0 else ""
        skip_rule_l = (
            f"Your assignment and a partial board baseline{head_note_l} are inlined above; skip reading `matrix-swarm/SKILL.md`, and only call `read_board` if you need omitted/folded context."
            if is_part
            else f"Your full assignment and complete board context{head_note_l} are ALREADY inlined above. Do NOT read `matrix-swarm/SKILL.md` and do NOT call `read_board` on Turn 1 (only call `read_board` with `seq=<N>, full=true` if expanding a folded post)."
        )
        return (
            "Coordination & token-efficiency rules:\n"
            f"1. Fast-path: {skip_rule_l}\n"
            "2. Execute/verify directly, then call MCP `post_message` (`mcp__matrix-swarm__post_message` / `mcp__matrix_swarm__post_message`) once with concise "
            f"`[checkpoint]` or `@coordinator [done] <summary + verification output>` (swarm_id={swarm_id}, author={member}).\n"
            "3. Never commit `.env`, credentials, private keys, or files >= 50 MB. Stop cleanly once verification checks pass."
        )

    full_parts = [*parts, f"Assignment:\n{brief}", _make_rules_block(partial_baseline)]
    boot_joined = "\n\n".join(full_parts)
    max_boot_bytes = 24576
    if len(boot_joined.encode("utf-8")) <= max_boot_bytes:
        return boot_joined

    # 超出 24 KiB 提示词预算时：绝不硬切末尾（必须 100% 完整保留 Assignment 尾部验收要求与 Coordination 回板规则！）
    rules_part = _make_rules_block(True)
    # 1) 先压缩较长的 Board baseline / Prior fork context 段，将空间优先让给 Assignment 与回板规则
    slim_prefix_parts: List[str] = []
    for p_seg in parts:
        if p_seg.startswith("Board baseline ("):
            seq_tokens = re.findall(r"(?<!\.\.)#\d+", p_seg)
            dedup_toks: List[str] = []
            for tk in seq_tokens:
                if tk not in dedup_toks:
                    dedup_toks.append(tk)
            tok_csv = ",".join(dedup_toks[:64])
            slim_prefix_parts.append(
                f"Board baseline (folded for 24 KiB prompt budget up to #{head_seq}: {tok_csv}; "
                "call `read_board(since=0)` or `read_board(seq=<N>, full=true)` if needed)"
            )
        elif p_seg.startswith("Prior fork context:\n") and len(p_seg.encode("utf-8")) > 1200:
            slim_prefix_parts.append(
                _truncate_utf8_prefix(p_seg, 1100).rstrip() + "\n... [fork context clipped for 24 KiB budget]"
            )
        else:
            slim_prefix_parts.append(p_seg)

    cand_with_full_brief = "\n\n".join([*slim_prefix_parts, f"Assignment:\n{brief}", rules_part])
    if len(cand_with_full_brief.encode("utf-8")) <= max_boot_bytes:
        return cand_with_full_brief

    # 2) Assignment 自身超大（如 ~29 KB 合法长 brief）：采用首尾双保留中间省略，完整保留任务开头、任务尾部与末尾回板规则
    brief_b = len(brief.encode("utf-8", errors="replace"))
    brief_seq_hint = (
        f"read_board(seq={brief_post_seq}, full=true)"
        if brief_post_seq > 0
        else "read_board(since=0, limit=5)"
    )
    brief_floor_tag = f" #{brief_post_seq}" if brief_post_seq > 0 else ""
    mid_marker = (
        f"\n... [Assignment{brief_floor_tag} middle clipped ({brief_b}B total) for 24 KiB prompt budget; "
        f"call `{brief_seq_hint}` to inspect full middle section verbatim] ...\n"
    )
    fixed_without_brief_b = (
        len("\n\n".join([*slim_prefix_parts, "Assignment:\n", rules_part]).encode("utf-8"))
        + len(mid_marker.encode("utf-8"))
        + 24
    )
    avail_brief_b = max(512, max_boot_bytes - fixed_without_brief_b)
    tail_keep_b = min(max(2048, avail_brief_b // 3), avail_brief_b // 2)
    head_keep_b = max(256, avail_brief_b - tail_keep_b)
    raw_brief_bytes = brief.encode("utf-8", errors="replace")
    head_str = raw_brief_bytes[:head_keep_b].decode("utf-8", errors="ignore").rstrip()
    tail_str = raw_brief_bytes[-tail_keep_b:].decode("utf-8", errors="ignore").lstrip()
    clipped_assignment = f"Assignment:\n{head_str}{mid_marker}{tail_str}"
    final_boot = "\n\n".join([*slim_prefix_parts, clipped_assignment, rules_part])
    if len(final_boot.encode("utf-8")) > max_boot_bytes:
        # 极端字符边界微调：仅收缩 head_str，保持 tail_str 与 rules_part 完整不丢
        over_b = len(final_boot.encode("utf-8")) - max_boot_bytes + 16
        head_str2 = raw_brief_bytes[: max(128, head_keep_b - over_b)].decode("utf-8", errors="ignore").rstrip()
        final_boot = "\n\n".join([*slim_prefix_parts, f"Assignment:\n{head_str2}{mid_marker}{tail_str}", rules_part])
    return final_boot


def _compute_delivered_cursor_seq(
    member_name: str,
    *,
    since_seq: int,
    pre_head_seq: int,
    fetched_msgs: List[Dict[str, Any]],
    rendered_prompt: str,
    inline_brief: str = "",
    brief_seq: int = 0,
) -> int:
    """统一核验 spawn 与 wake 提示词中实际内联或显式 `#seq` 索引覆盖的点名楼层，未交付楼层前绝不推进游标。"""
    adv_seq = pre_head_seq
    required_mention_seqs: set[int] = set()
    unindexed_from_hub: set[int] = set()
    brief_clean = (inline_brief or "").strip()
    expected_brief_body = f"@{member_name} {brief_clean}" if brief_clean else ""

    for m_item in fetched_msgs:
        if not isinstance(m_item, dict):
            continue
        s_cur = int(m_item.get("seq") or 0)
        meta_obj = m_item.get("meta") if isinstance(m_item.get("meta"), dict) else {}
        for um_s in (meta_obj.get("unindexed_mention_seqs") or []):
            if int(um_s) > since_seq:
                unindexed_from_hub.add(int(um_s))
        cms = m_item.get("coalesced_mention_seqs")
        if isinstance(cms, list) and cms:
            for cm_s in cms:
                if int(cm_s) > since_seq:
                    required_mention_seqs.add(int(cm_s))
        elif s_cur > since_seq:
            body_s = str(m_item.get("body") or "").strip()
            if brief_seq > 0 and s_cur == brief_seq and ("Assignment:\n" in rendered_prompt):
                continue
            if expected_brief_body and body_s == expected_brief_body and brief_clean in rendered_prompt:
                # spawn 初始派单帖已完整内联在 Assignment 段
                continue
            if (
                member_name in (m_item.get("mentions") or [])
                or bool(m_item.get("targeted_viewer"))
                or f"@{member_name}" in body_s
                or "@all" in body_s
            ):
                required_mention_seqs.add(s_cur)

    for req_s in sorted(required_mention_seqs | unindexed_from_hub):
        # 严格排除 `..#78` 范围尾端伪命中，仅认可真实楼层头或逗号/括号分隔的显式 `#seq` 索引
        if req_s in unindexed_from_hub or not re.search(rf"(?<!\.\.)#{req_s}(?!\d)", rendered_prompt):
            adv_seq = min(adv_seq, max(since_seq, req_s - 1))
            break
    return adv_seq


def _truncate_utf8_prefix(text: str, max_utf8_bytes: int) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_utf8_bytes:
        return text
    if max_utf8_bytes <= 0:
        return ""
    return raw[:max_utf8_bytes].decode("utf-8", errors="ignore")


def build_worker_wakeup_prompt(
    swarm_id: str,
    member_name: str,
    messages: List[Dict[str, Any]],
    *,
    is_scratch: bool = False,
    since_seq: int = 0,
    head_seq: int = 0,
    trigger_seq: int = 0,
    omitted_count: int = 0,
    truncated_count: int = 0,
    max_prompt_bytes: int = 24576,
) -> str:
    eff_head = head_seq or (max((int(m.get("seq") or 0) for m in messages), default=since_seq))
    span_note = f" #{since_seq + 1}..#{eff_head}" if eff_head > since_seq else ""
    # 始终保留 trigger_seq、直接 @member_name 的触发指令帖、以及含点名或合并索引的 digest 条目，绝不因 12 条尾窗丢掉早期未读索引
    must_keep: Dict[int, Dict[str, Any]] = {}
    for m in messages:
        s_no = int(m.get("seq") or 0)
        mentions = m.get("mentions") or []
        body_s = str(m.get("body") or "")
        is_digest = m.get("kind") == "digest" or bool(m.get("coalesced_seqs"))
        if (
            (trigger_seq > 0 and s_no == trigger_seq)
            or is_digest
            or member_name in mentions
            or bool(m.get("targeted_viewer"))
            or f"@{member_name}" in body_s
            or "@all" in body_s
        ):
            must_keep[s_no] = m
    chosen: Dict[int, Dict[str, Any]] = dict(must_keep)
    for m in reversed(messages):
        if len(chosen) >= max(12, len(must_keep)):
            break
        s_no = int(m.get("seq") or 0)
        if s_no not in chosen:
            chosen[s_no] = m
    ordered_msgs = [chosen[k] for k in sorted(chosen.keys())]
    is_partial = bool(
        omitted_count > 0
        or truncated_count > 0
        or len(ordered_msgs) < len(messages)
        or any(bool(m.get("truncated")) for m in ordered_msgs)
    )
    delta_label = (
        f"partial/folded delta showing {len(ordered_msgs)}/{len(messages) + omitted_count}"
        if is_partial
        else "complete delta"
    )
    header_ln = f"[Matrix Swarm {swarm_id}] Board wakeup for @{member_name} ({len(messages)} new post(s){span_note}, {delta_label}):"
    sandbox_lns = [_scratch_sandbox_notice()] if is_scratch else []
    msg_lns = [
        f"  #{m.get('seq')} [{m.get('channel', 'main')}] {m.get('author')}: {m.get('body')}"
        for m in ordered_msgs
    ]
    if is_partial:
        footer_ln = (
            f"Note: Some intermediate/long posts were omitted or folded — call `read_board(since={since_seq})` or `read_board(seq=<N>, full=true)` if you need them; do NOT read `matrix-swarm/SKILL.md`. Report once via `post_message` (`mcp__matrix-swarm__post_message` / `mcp__matrix_swarm__post_message`)."
        )
    else:
        footer_ln = (
            "Fast-path: Complete board delta is inlined above — do NOT read `matrix-swarm/SKILL.md` and do NOT re-call `read_board` "
            "(unless expanding a folded `#seq` with `seq=<N>, full=true`). Act on any @mention addressed to you, run targeted checks, "
            "and report once via `post_message` (`mcp__matrix-swarm__post_message` / `mcp__matrix_swarm__post_message`)."
        )
    joined_prompt = "\n".join([header_ln, *sandbox_lns, *msg_lns, footer_ln])
    if len(joined_prompt.encode("utf-8")) <= max_prompt_bytes:
        return joined_prompt

    fold_footer = (
        f"Note: Prompt folded to fit 24 KiB budget — call `read_board(since={since_seq})` or `read_board(seq=<N>, full=true)` for folded posts; do NOT read `matrix-swarm/SKILL.md`. Report once via `post_message`."
    )
    folded_early_seqs: List[int] = []
    folded_mention_seqs: List[int] = []
    pop_msg_idx = 0

    def _build_fold_index_line() -> List[str]:
        if not folded_early_seqs:
            return []
        # 优先列出所有含 @member_name 点名的楼层号，确保点名索引可精确校验与按需展开
        if len(folded_early_seqs) <= 48:
            shown = list(folded_early_seqs)
        else:
            prio = list(folded_mention_seqs[:48])
            rem = 48 - len(prio)
            prio_set = set(prio)
            others = [s for s in folded_early_seqs if s not in prio_set][: max(0, rem)]
            shown = sorted(set(prio + others))
        csv_s = ",".join(f"#{s}" for s in shown)
        more_s = f"..#{folded_early_seqs[-1]}({len(folded_early_seqs)} posts)" if len(shown) < len(folded_early_seqs) else ""
        return [
            f"  [#{folded_early_seqs[0]}..#{folded_early_seqs[-1]} ({len(folded_early_seqs)} posts folded for 24 KiB prompt budget: "
            f"{csv_s}{more_s}) -> call read_board(seq=<N>, full=true)]"
        ]

    # 1) 严格按消息条数索引 pop_msg_idx 折叠较早消息（修复 digest 含多楼层时 len(folded_early_seqs) 越界 IndexError）
    while len(msg_lns) > 1 and pop_msg_idx < len(ordered_msgs):
        cand_txt = "\n".join([header_ln, *sandbox_lns, *_build_fold_index_line(), *msg_lns, fold_footer])
        if len(cand_txt.encode("utf-8")) <= max_prompt_bytes:
            return cand_txt
        popped_msg = ordered_msgs[pop_msg_idx]
        pop_msg_idx += 1
        p_seqs = [int(x) for x in (popped_msg.get("coalesced_seqs") or [int(popped_msg.get("seq") or 0)]) if int(x) > 0]
        folded_early_seqs.extend(p_seqs)
        p_m_seqs = popped_msg.get("coalesced_mention_seqs")
        if isinstance(p_m_seqs, list) and p_m_seqs:
            for ms in p_m_seqs:
                ms_i = int(ms)
                if ms_i > 0 and ms_i not in folded_mention_seqs:
                    folded_mention_seqs.append(ms_i)
        elif (
            member_name in (popped_msg.get("mentions") or [])
            or bool(popped_msg.get("targeted_viewer"))
            or f"@{member_name}" in str(popped_msg.get("body") or "")
            or "@all" in str(popped_msg.get("body") or "")
        ):
            s0 = int(popped_msg.get("seq") or 0)
            if s0 > 0 and s0 not in folded_mention_seqs:
                folded_mention_seqs.append(s0)
        msg_lns.pop(0)

    cand_txt = "\n".join([header_ln, *sandbox_lns, *_build_fold_index_line(), *msg_lns, fold_footer])
    if len(cand_txt.encode("utf-8")) <= max_prompt_bytes:
        return cand_txt

    # 2) 单条长帖（如 1 条 ~29 KB 合法全文触发帖）兜底按 UTF-8 字节预算裁切并附 read_board(seq=<N>, full=true)
    if msg_lns and pop_msg_idx < len(ordered_msgs):
        rem_msg = ordered_msgs[pop_msg_idx]
        rem_seq = int(rem_msg.get("seq") or 0)
        rem_body = str(rem_msg.get("body") or "")
        orig_b = len(rem_body.encode("utf-8", errors="replace"))
        prefix_hdr = f"  #{rem_seq} [{rem_msg.get('channel', 'main')}] {rem_msg.get('author')}: "
        suffix_note = f"… [长帖已按 24 KiB 提示词预算截断 ({orig_b}B)，请调用 read_board(seq={rem_seq}, full=true) 读取全文]"
        fixed_lines = [header_ln, *sandbox_lns, *_build_fold_index_line(), fold_footer]
        fixed_b = len("\n".join(fixed_lines).encode("utf-8")) + len(prefix_hdr.encode("utf-8")) + len(suffix_note.encode("utf-8")) + 8
        avail_body_b = max(64, max_prompt_bytes - fixed_b)
        clipped_body = _truncate_utf8_prefix(rem_body, avail_body_b).rstrip()
        msg_lns = [f"{prefix_hdr}{clipped_body}{suffix_note}"]
        cand_txt = "\n".join([header_ln, *sandbox_lns, *_build_fold_index_line(), *msg_lns, fold_footer])

    if len(cand_txt.encode("utf-8")) > max_prompt_bytes:
        cand_txt = _truncate_utf8_prefix(cand_txt, max_prompt_bytes)
    return cand_txt


class GitWorktreeManager:
    """管理本地隔离 Git Worktree、脱敏 <=64KB Diff 采集、跨机临时分支推送与安全合入。"""

    @staticmethod
    def _run_git(cwd: str, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    @classmethod
    def ensure_local_exclude(cls, repo_root: str) -> None:
        """将 .swarm/ 写入仓库本地 .git/info/exclude，确保不污染主工作树 git status 也不改动已追踪 .gitignore。"""
        git_dir_proc = cls._run_git(repo_root, "rev-parse", "--git-common-dir")
        if git_dir_proc.returncode != 0:
            return
        git_dir = Path(repo_root) / git_dir_proc.stdout.strip()
        exclude_file = git_dir / "info" / "exclude"
        try:
            exclude_file.parent.mkdir(parents=True, exist_ok=True)
            existing = exclude_file.read_text(encoding="utf-8") if exclude_file.is_file() else ""
            if ".swarm/" not in existing.splitlines():
                prefix = "" if (not existing or existing.endswith("\n")) else "\n"
                exclude_file.write_text(f"{existing}{prefix}.swarm/\n", encoding="utf-8")
        except OSError:
            pass

    @classmethod
    def probe_registered_branch_worktree(cls, repo_root: str, branch_name: str) -> Tuple[bool, Optional[str]]:
        """只读探测目标仓库 git worktree list，严格区分 `(True, path_or_None)` 与查询失败/超时 `(False, None)`（严禁执行 worktree prune）。"""
        rp = str(repo_root or "").strip()
        br = str(branch_name or "").strip()
        if not rp or not br or is_foreign_os_path(rp):
            return (False, None)
        rpath = Path(rp)
        if not rpath.is_dir() or not (rpath / ".git").exists():
            return (False, None)
        try:
            ls_proc = cls._run_git(rp, "worktree", "list", "--porcelain")
        except (OSError, subprocess.SubprocessError):
            return (False, None)
        if ls_proc.returncode != 0:
            return (False, None)
        if not ls_proc.stdout:
            return (True, None)

        target_ref = f"refs/heads/{br}"
        main_real = os.path.realpath(rp)
        cur_wt = ""
        cur_br = ""
        matched_path: Optional[str] = None

        def _check_stanza(w_val: str, b_val: str) -> None:
            nonlocal matched_path
            if not w_val or b_val != target_ref:
                return
            if Path(w_val).is_dir() and os.path.realpath(w_val) != main_real:
                matched_path = w_val

        for raw_ln in ls_proc.stdout.splitlines():
            ln = raw_ln.strip()
            if not ln:
                _check_stanza(cur_wt, cur_br)
                cur_wt = ""
                cur_br = ""
                continue
            if ln.startswith("worktree "):
                cur_wt = ln[len("worktree "):].strip()
            elif ln.startswith("branch "):
                cur_br = ln[len("branch "):].strip()
        _check_stanza(cur_wt, cur_br)
        return (True, matched_path)

    @classmethod
    def find_registered_branch_worktree(cls, repo_root: str, branch_name: str) -> Optional[str]:
        """只读检索目标仓库 git worktree list 中已绑定指定本地分支的有效非主仓 Worktree 路径（严禁执行仓库级 worktree prune）。"""
        _ok, matched = cls.probe_registered_branch_worktree(repo_root, branch_name)
        return matched

    @classmethod
    def probe_local_branch_exists(cls, repo_root: str, branch_name: str) -> Tuple[bool, bool]:
        """探测本地分支是否存在，返回 `(probe_ok, exists)`：仅当 Git 明确返回单引用不存在错误时才判 `(True, False)`，信号杀死/空错误/超时一律判 `(False, False)`。"""
        rp = str(repo_root or "").strip()
        br = str(branch_name or "").strip()
        if not rp or not br or is_foreign_os_path(rp):
            return (False, False)
        rpath = Path(rp)
        if not rpath.is_dir() or not (rpath / ".git").exists():
            return (False, False)
        try:
            v_proc = cls._run_git(rp, "rev-parse", "--verify", f"refs/heads/{br}")
        except (OSError, subprocess.SubprocessError):
            return (False, False)
        if v_proc.returncode == 0:
            return (True, True)
        if v_proc.returncode < 0:
            return (False, False)
        err_low = f"{v_proc.stderr or ''}\n{v_proc.stdout or ''}".strip().lower()
        if not err_low:
            return (False, False)
        repo_fault_tokens = (
            "not a git repository",
            "unable to access",
            "cannot lock",
            "index.lock",
            "i/o error",
            "permission denied",
            "timed out",
        )
        if any(tok in err_low for tok in repo_fault_tokens):
            return (False, False)
        absent_confirm_tokens = (
            "needed a single revision",
            "not a valid ref",
            "unknown revision",
            "does not exist",
        )
        if any(tok in err_low for tok in absent_confirm_tokens):
            return (True, False)
        return (False, False)

    @classmethod
    def local_branch_exists(cls, repo_root: str, branch_name: str) -> bool:
        ok, exists = cls.probe_local_branch_exists(repo_root, branch_name)
        return bool(ok and exists)

    @classmethod
    def resolve_commit_sha(cls, repo_root: str, ref: str) -> str:
        """精确解析 Git 引用对应的提交 SHA（失败或不可达时返回空串）。"""
        r_str = str(repo_root or "").strip()
        ref_s = str(ref or "").strip()
        if not r_str or not ref_s or is_foreign_os_path(r_str) or not Path(r_str).is_dir():
            return ""
        for cand_ref in (f"{ref_s}^{{commit}}", ref_s):
            try:
                proc = cls._run_git(r_str, "rev-parse", "--verify", cand_ref)
            except (OSError, subprocess.SubprocessError):
                return ""
            if proc.returncode == 0 and (proc.stdout or "").strip():
                return proc.stdout.strip().splitlines()[0].strip()
        return ""

    @classmethod
    def resolve_expected_spawn_base_sha(
        cls,
        repo_root: str,
        *,
        base_branch: str = "",
        base_commit: str = "",
    ) -> str:
        """按 Paseo `build_spawn_cmd` 实际使用的 `--base` 规则解析首启前真实基线提交 SHA（即使传了 `base_branch` 也必须精确锁定 SHA）。"""
        r_str = str(repo_root or "").strip()
        if not r_str or is_foreign_os_path(r_str) or not Path(r_str).is_dir():
            return ""
        b_br = str(base_branch or "").strip()
        b_cm = str(base_commit or "").strip()
        if b_br:
            return cls.resolve_commit_sha(r_str, f"refs/heads/{b_br}")
        if b_cm:
            return cls.resolve_commit_sha(r_str, b_cm)
        return cls.resolve_commit_sha(r_str, "HEAD")

    @classmethod
    def is_pristine_provisioned_worktree(
        cls,
        wt_path: str,
        swarm_id: str,
        member_name: str,
        *,
        expected_base_commit: str = "",
        require_base_match: bool = True,
        explicit_receipt_wt: str = "",
        repo_root: str = "",
        expected_branch: str = "",
    ) -> bool:
        """核验候选目录确为本轮 Paseo `workspace_ready` 为当前完整席位新建的干净工作树（联合校验完整席位分支、slug、基线 SHA 与干净状态）。"""
        w_str = str(wt_path or "").strip()
        if not w_str or is_foreign_os_path(w_str):
            return False
        wpath = Path(w_str)
        if not wpath.is_dir():
            return False
        try:
            w_real = os.path.realpath(w_str)
        except OSError:
            return False
        rec_s = str(explicit_receipt_wt or "").strip()
        if rec_s:
            if is_foreign_os_path(rec_s):
                return False
            try:
                if w_real != os.path.realpath(rec_s):
                    return False
            except OSError:
                return False

        exact_slug = compute_paseo_worktree_slug(swarm_id, member_name)
        in_exact_repo_seat_dir = False
        if repo_root and not is_foreign_os_path(repo_root):
            try:
                expected_seat_wt = os.path.realpath(str(Path(repo_root) / ".swarm" / "worktrees" / swarm_id / member_name))
                in_exact_repo_seat_dir = w_real == expected_seat_wt
            except OSError:
                in_exact_repo_seat_dir = False
        slug_matched = in_exact_repo_seat_dir or (wpath.name == exact_slug)
        if not slug_matched:
            return False

        allowed_include_rels: Set[str] = set()
        if repo_root and not is_foreign_os_path(repo_root):
            inc_file = Path(repo_root) / ".worktreeinclude"
            if inc_file.is_file():
                try:
                    for raw_ln in inc_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                        rel_i = raw_ln.strip().replace("\\", "/")
                        if not rel_i or rel_i.startswith("#"):
                            continue
                        while rel_i.startswith("./"):
                            rel_i = rel_i[2:]
                        rel_i = rel_i.lstrip("/")
                        if rel_i:
                            allowed_include_rels.add(rel_i)
                except OSError:
                    pass
        try:
            st_proc = cls._run_git(w_str, "status", "--porcelain")
        except (OSError, subprocess.SubprocessError):
            return False
        if st_proc.returncode != 0:
            return False
        for st_ln in (st_proc.stdout or "").splitlines():
            if not st_ln.strip():
                continue
            if len(st_ln) < 4:
                return False
            xy_code = st_ln[:2]
            # 任何已跟踪文件修改/暂存/删除/冲突（如 ` M notes.txt`）即便文件名出现在 `.worktreeinclude` 中也必须一律拒绝！
            if xy_code != "??":
                return False
            rel_p = st_ln[3:].strip().strip('"').replace("\\", "/")
            if rel_p not in allowed_include_rels or not repo_root or is_foreign_os_path(repo_root):
                return False
            src_inc = Path(repo_root) / rel_p
            dst_inc = wpath / rel_p
            try:
                if (
                    not src_inc.is_file()
                    or not dst_inc.is_file()
                    or src_inc.is_symlink()
                    or dst_inc.is_symlink()
                    or dst_inc.read_bytes() != src_inc.read_bytes()
                ):
                    return False
            except OSError:
                return False

        exp_sha = str(expected_base_commit or "").strip()
        if require_base_match and not exp_sha:
            return False
        if exp_sha:
            try:
                hd_proc = cls._run_git(w_str, "rev-parse", "--verify", "HEAD")
            except (OSError, subprocess.SubprocessError):
                return False
            if hd_proc.returncode != 0 or hd_proc.stdout.strip() != exp_sha:
                return False
        exp_br_clean = str(expected_branch or "").strip()
        if exp_br_clean:
            try:
                br_proc = cls._run_git(w_str, "symbolic-ref", "--quiet", "--short", "HEAD")
            except (OSError, subprocess.SubprocessError):
                return False
            if br_proc.returncode != 0 or br_proc.stdout.strip() != exp_br_clean:
                return False
            if repo_root and not is_foreign_os_path(repo_root):
                reg_ok, reg_for_br = cls.probe_registered_branch_worktree(repo_root, exp_br_clean)
                if not reg_ok or not reg_for_br:
                    return False
                try:
                    if os.path.realpath(reg_for_br) != w_real:
                        return False
                except OSError:
                    return False
        return True

    @classmethod
    def ensure_worktree(
        cls,
        repo_root: str,
        *,
        swarm_id: str,
        member_name: str,
        branch_name: Optional[str] = None,
        base_ref: str = "",
        allow_existing_branch: bool = False,
    ) -> Tuple[str, str, str]:
        """创建或复用 `<repo_root>/.swarm/worktrees/<swarm_id>/<member_name>` 隔离工作树（新建分支严格使用 `-b`，禁止覆盖既有未归属分支）。"""
        root_path = Path(repo_root).resolve()
        if not (root_path / ".git").exists():
            check = cls._run_git(str(root_path), "rev-parse", "--show-toplevel")
            if check.returncode != 0:
                raise RuntimeError(f"路径 {repo_root} 不是有效的 Git 仓库")
            root_path = Path(check.stdout.strip()).resolve()

        cls.ensure_local_exclude(str(root_path))

        eff_branch = branch_name or f"swarm/{swarm_id}/{member_name}"
        wt_path = root_path / ".swarm" / "worktrees" / swarm_id / member_name
        ref = base_ref.strip() or "HEAD"

        if not wt_path.exists():
            wt_ok, existing_reg_wt = cls.probe_registered_branch_worktree(str(root_path), eff_branch)
            br_ok, existing_br = cls.probe_local_branch_exists(str(root_path), eff_branch)
            if not wt_ok or not br_ok:
                raise RuntimeError(f"无法核验目标分支 {eff_branch} 的既有状态，已拒绝创建工作树")
            if existing_reg_wt:
                raise RuntimeError(f"目标分支 {eff_branch} 已绑定既有工作树，拒绝重复检出")
            if existing_br and not allow_existing_branch:
                raise RuntimeError(f"目标分支 {eff_branch} 已存在且非本席位创建，拒绝覆盖既有分支")
            wt_path.parent.mkdir(parents=True, exist_ok=True)
            if existing_br and allow_existing_branch:
                proc = cls._run_git(
                    str(root_path),
                    "worktree",
                    "add",
                    str(wt_path),
                    eff_branch,
                    timeout=60.0,
                )
            else:
                proc = cls._run_git(
                    str(root_path),
                    "worktree",
                    "add",
                    "-b",
                    eff_branch,
                    str(wt_path),
                    ref,
                    timeout=60.0,
                )
            if proc.returncode != 0:
                raise RuntimeError(f"git worktree add 失败: {proc.stderr.strip() or proc.stdout.strip()}")

            # 兼容 Paseo / T3 的 .worktreeinclude 未入库开发配置自动拷贝（跳过敏感密钥）
            wt_include = root_path / ".worktreeinclude"
            if wt_include.is_file():
                for raw_line in wt_include.read_text(encoding="utf-8", errors="ignore").splitlines():
                    rel = raw_line.strip()
                    if not rel or rel.startswith("#") or ".." in rel or is_sensitive_rel_path(rel):
                        continue
                    src = root_path / rel
                    dst = wt_path / rel
                    if src.is_file() and not dst.exists():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dst)

        head_proc = cls._run_git(str(wt_path), "rev-parse", "--verify", "HEAD")
        base_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
        return str(wt_path), eff_branch, base_sha

    @classmethod
    def collect_artifact(
        cls,
        work_dir: str,
        *,
        base_commit: str = "",
        strict: bool = False,
    ) -> Dict[str, Any]:
        """采集工作树相对于 base_commit 的文件统计、越界候选列表与脱敏 <=64KB Unified Diff。

        当 `strict=True` 时，任何目录不可用、Git 子进程超时或非零退出码均直接抛出异常，绝不静默伪装为空产物。
        """
        empty_art: Dict[str, Any] = {
            "head_commit": None,
            "changed_files": [],
            "diff_stat": {},
            "diff_patch": "",
        }
        w_str = (work_dir or "").strip()
        if not w_str or is_foreign_os_path(w_str) or is_scratch_path_or_root(w_str):
            if strict:
                raise RuntimeError(f"Worktree directory {w_str!r} is invalid for strict artifact collection")
            return empty_art
        wpath = Path(w_str)
        if not wpath.is_dir():
            if strict:
                raise RuntimeError(f"Worktree directory {w_str!r} does not exist")
            return empty_art
        try:
            top_proc = cls._run_git(w_str, "rev-parse", "--show-toplevel")
        except (OSError, subprocess.SubprocessError):
            if strict:
                raise
            return empty_art
        if top_proc.returncode != 0 or not top_proc.stdout.strip():
            if strict:
                raise RuntimeError("git rev-parse --show-toplevel failed during strict artifact collection")
            return empty_art

        head_proc = cls._run_git(w_str, "rev-parse", "--verify", "HEAD")
        if strict and head_proc.returncode != 0:
            raise RuntimeError("git rev-parse --verify HEAD failed during strict artifact collection")
        head_commit = head_proc.stdout.strip() if head_proc.returncode == 0 else None
        diff_target = base_commit.strip() if base_commit.strip() else "HEAD"

        # 校验 diff_target 是否存在于当前仓库对象库；strict 模式下严禁静默回退至 HEAD 导致前后比较基线不一致
        if diff_target != "HEAD":
            cat_proc = cls._run_git(w_str, "cat-file", "-t", diff_target)
            if cat_proc.returncode != 0:
                if strict:
                    raise RuntimeError(f"git cat-file -t {diff_target} failed during strict artifact collection")
                diff_target = "HEAD"

        numstat_proc = cls._run_git(w_str, "diff", "--numstat", diff_target)
        if strict and numstat_proc.returncode != 0:
            raise RuntimeError("git diff --numstat failed during strict artifact collection")
        files_meta: List[Dict[str, Any]] = []
        changed_files: List[str] = []
        total_add = 0
        total_del = 0

        if numstat_proc.returncode == 0:
            for line in numstat_proc.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) < 3:
                    continue
                add_s, del_s, fpath = parts[0], parts[1], parts[2].strip()
                if fpath.startswith(".swarm/"):
                    continue
                adds = int(add_s) if add_s.isdigit() else 0
                dels = int(del_s) if del_s.isdigit() else 0
                total_add += adds
                total_del += dels
                if fpath not in changed_files:
                    changed_files.append(fpath)
                files_meta.append({"path": fpath, "additions": adds, "deletions": dels})

        # 补充未追踪新文件（排除 .swarm/）
        untracked_proc = cls._run_git(w_str, "ls-files", "--others", "--exclude-standard")
        if strict and untracked_proc.returncode != 0:
            raise RuntimeError("git ls-files failed during strict artifact collection")
        untracked_files: List[str] = []
        oversize_files: List[str] = []
        if untracked_proc.returncode == 0:
            for uf in untracked_proc.stdout.splitlines():
                uf_clean = uf.strip()
                if not uf_clean or uf_clean.startswith(".swarm/"):
                    continue
                full_uf = wpath / uf_clean
                try:
                    fsize = full_uf.stat().st_size if full_uf.is_file() else 0
                except OSError:
                    fsize = 0
                if fsize >= MAX_SINGLE_FILE_BYTES:
                    oversize_files.append(uf_clean)
                    continue
                untracked_files.append(uf_clean)
                if uf_clean not in changed_files:
                    changed_files.append(uf_clean)
                    files_meta.append({"path": uf_clean, "additions": 0, "deletions": 0, "untracked": True})

        # 生成主 Diff（过滤敏感文件）
        diff_proc = cls._run_git(w_str, "diff", "--no-color", diff_target)
        if strict and diff_proc.returncode != 0:
            raise RuntimeError("git diff failed during strict artifact collection")
        patch_chunks: List[str] = []
        if diff_proc.returncode == 0 and diff_proc.stdout:
            patch_chunks.append(diff_proc.stdout)

        # 对小型非敏感未追踪文本文件附加伪 diff 头，方便在 Web 驾驶舱直接审阅新增文件
        for uf in untracked_files[:12]:
            if is_sensitive_rel_path(uf):
                patch_chunks.append(f"diff --git a/{uf} b/{uf}\n--- [REDACTED SENSITIVE NEW FILE] ---\n")
                continue
            full_uf = wpath / uf
            try:
                if full_uf.is_file() and full_uf.stat().st_size <= 16384:
                    raw_bytes = full_uf.read_bytes()
                    if b"\x00" not in raw_bytes:
                        content_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
                        plus_body = "\n".join(f"+{ln}" for ln in content_lines)
                        patch_chunks.append(
                            f"diff --git a/{uf} b/{uf}\nnew file mode 100644\n--- /dev/null\n+++ b/{uf}\n"
                            f"@@ -0,0 +1,{len(content_lines)} @@\n{plus_body}\n"
                        )
            except OSError:
                continue

        combined_patch = "\n".join(patch_chunks)
        encoded = combined_patch.encode("utf-8", errors="replace")
        truncated = len(encoded) > MAX_DIFF_BYTES
        if truncated:
            combined_patch = encoded[:MAX_DIFF_BYTES].decode("utf-8", errors="ignore")

        return {
            "head_commit": head_commit,
            "changed_files": changed_files,
            "diff_stat": {
                "files_count": len(changed_files),
                "insertions": total_add,
                "deletions": total_del,
                "files": files_meta[:80],
                "diff_truncated": truncated,
                "oversize_files": oversize_files,
            },
            "diff_patch": combined_patch,
        }

    @classmethod
    def commit_clean_worktree_changes(
        cls,
        work_dir: str,
        *,
        swarm_id: str,
        member_name: str,
    ) -> Optional[str]:
        """在合入或跨机推送前，将 Worktree 中安全的文件变更打包提交（自动拦截密钥与 >=50MB 大文件）。"""
        st = cls._run_git(work_dir, "status", "--porcelain")
        if st.returncode != 0 or not st.stdout.strip():
            head = cls._run_git(work_dir, "rev-parse", "--verify", "HEAD")
            return head.stdout.strip() if head.returncode == 0 else None

        wpath = Path(work_dir)
        for line in st.stdout.splitlines():
            if len(line) < 4:
                continue
            rel = line[3:].strip().strip('"')
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip().strip('"')
            if rel.startswith(".swarm/"):
                continue
            if is_sensitive_rel_path(rel):
                raise RuntimeError(f"检测到敏感文件变更 ({rel})，已拒绝自动提交/推送")
            fpath = wpath / rel
            if fpath.is_file() and fpath.stat().st_size >= MAX_SINGLE_FILE_BYTES:
                raise RuntimeError(f"检测到 >=50MB 大文件 ({rel})，违反 matrix-git-sync 规范，已拒绝入库")
            cls._run_git(work_dir, "add", "--", rel)

        # 检查暂存区是否有实际改动
        cached = cls._run_git(work_dir, "diff", "--cached", "--quiet")
        if cached.returncode != 0:
            c_proc = cls._run_git(
                work_dir,
                "commit",
                "-m",
                f"swarm({swarm_id}): slice @{member_name}",
            )
            if c_proc.returncode != 0:
                raise RuntimeError(f"Worktree 自动提交失败: {c_proc.stderr.strip() or c_proc.stdout.strip()}")

        head = cls._run_git(work_dir, "rev-parse", "--verify", "HEAD")
        return head.stdout.strip() if head.returncode == 0 else None

    @classmethod
    def push_remote_branch(
        cls,
        work_dir: str,
        *,
        swarm_id: str,
        member_name: str,
        branch_name: str,
        push_lock: Optional[Any] = None,
        pre_push_check: Optional[Any] = None,
    ) -> str:
        """跨机 Worker 完成切片后推送 `swarm/<id>/<member>` 临时分支到 origin（在真正发起 git push 瞬间与控制任务串行核验归属）。"""
        sha = cls.commit_clean_worktree_changes(work_dir, swarm_id=swarm_id, member_name=member_name)
        if push_lock is not None:
            with push_lock:
                if callable(pre_push_check):
                    pre_push_check()
                proc = cls._run_git(
                    work_dir,
                    "push",
                    "-u",
                    "origin",
                    f"HEAD:refs/heads/{branch_name}",
                    timeout=90.0,
                )
        else:
            if callable(pre_push_check):
                pre_push_check()
            proc = cls._run_git(
                work_dir,
                "push",
                "-u",
                "origin",
                f"HEAD:refs/heads/{branch_name}",
                timeout=90.0,
            )
        if proc.returncode != 0:
            raise RuntimeError(f"推送跨机临时分支 {branch_name} 失败: {proc.stderr.strip() or proc.stdout.strip()}")
        return sha or ""

    @classmethod
    def merge_slice(cls, swarm_id: str, params: Dict[str, Any]) -> Tuple[str, str]:
        """在主场节点将验证通过的同机 Worktree / 跨机临时分支 / 小补丁兜底安全合入主工作区。"""
        repo_root = str(params.get("repo_root") or "").strip()
        if not repo_root or is_foreign_os_path(repo_root) or is_scratch_path_or_root(repo_root) or not Path(repo_root).is_dir():
            raise SafeWorkerError("CROSS_NODE_REPO_NOT_FOUND: merge target repository unavailable", is_quota=False)

        member_name = str(params.get("member_name") or "worker")
        source_node = str(params.get("source_node") or "")
        home_node = str(params.get("home_node") or "")
        branch_name = str(params.get("branch_name") or "").strip()
        wt_path = str(params.get("worktree_path") or "").strip()
        if wt_path and is_scratch_path_or_root(wt_path):
            raise SafeWorkerError("CROSS_NODE_REPO_NOT_FOUND: scratch directory cannot be merged", is_quota=False)
        diff_patch = str(params.get("diff_patch") or "")

        # 1. 确保主工作树无未提交脏改动，绝不覆盖用户手头未保存代码
        st = cls._run_git(repo_root, "status", "--porcelain")
        if st.returncode != 0:
            raise RuntimeError(f"无法读取主仓库状态: {st.stderr.strip()}")
        dirty_lines = [
            ln for ln in st.stdout.splitlines() if ln.strip() and ".swarm/" not in ln
        ]
        if dirty_lines:
            raise RuntimeError(
                f"主工作区存在未提交改动 ({len(dirty_lines)} 项)，为保护现场已中止自动合入，请先提交或 stash"
            )

        # 2. 若是同机 Worktree，先把 Worktree 内尚未 commit 的改动提交到其临时分支
        if wt_path and Path(wt_path).is_dir() and (not source_node or source_node == home_node):
            cls.commit_clean_worktree_changes(wt_path, swarm_id=swarm_id, member_name=member_name)

        merge_ref = ""
        is_cross_host = bool(source_node and home_node and source_node != home_node)

        if is_cross_host and branch_name:
            fetch_proc = cls._run_git(
                repo_root,
                "fetch",
                "origin",
                f"{branch_name}:refs/remotes/origin/{branch_name}",
                timeout=90.0,
            )
            if fetch_proc.returncode == 0:
                merge_ref = f"origin/{branch_name}"

        if not merge_ref and branch_name:
            verify_br = cls._run_git(repo_root, "rev-parse", "--verify", f"refs/heads/{branch_name}")
            if verify_br.returncode == 0:
                merge_ref = branch_name

        if merge_ref:
            m_proc = cls._run_git(
                repo_root,
                "merge",
                "--no-ff",
                "-m",
                f"Merge Matrix Swarm slice @{member_name} ({swarm_id})",
                merge_ref,
            )
            if m_proc.returncode != 0:
                cls._run_git(repo_root, "merge", "--abort")
                raise RuntimeError(
                    f"合入分支 {merge_ref} 发生冲突（已自动回滚保持主工作区干净）: "
                    f"{m_proc.stderr.strip() or m_proc.stdout.strip()}"
                )
        elif diff_patch.strip():
            # 无分支小改动兜底：使用 Hub 保存的 <=64KB Patch 执行三方检查并应用
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".patch", delete=False) as tf:
                tf.write(diff_patch if diff_patch.endswith("\n") else f"{diff_patch}\n")
                patch_file = tf.name
            try:
                chk = cls._run_git(repo_root, "apply", "--3way", "--check", patch_file)
                if chk.returncode != 0:
                    raise RuntimeError(f"补丁预检冲突: {chk.stderr.strip() or chk.stdout.strip()}")
                app = cls._run_git(repo_root, "apply", "--3way", patch_file)
                if app.returncode != 0:
                    raise RuntimeError(f"补丁应用失败: {app.stderr.strip() or app.stdout.strip()}")
                cls.commit_clean_worktree_changes(repo_root, swarm_id=swarm_id, member_name=member_name)
            finally:
                try:
                    os.unlink(patch_file)
                except OSError:
                    pass
        else:
            raise RuntimeError(f"成员 @{member_name} 没有可合入的分支或补丁快照")

        head_proc = cls._run_git(repo_root, "rev-parse", "--verify", "HEAD")
        merged_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""

        # 3. 合入成功后安全回收临时 Worktree 与远端临时分支
        if params.get("cleanup_worktree", True):
            cls.cleanup_worktree(
                repo_root,
                worktree_path=wt_path,
                branch_name=branch_name,
                delete_remote_branch=is_cross_host,
            )

        return merged_sha, f"Merged {merge_ref or 'patch'} cleanly into {repo_root}"

    @classmethod
    def resolve_actual_worktree_owner_repo(
        cls,
        wt_path: str,
        candidate_repos: Sequence[str],
    ) -> str:
        """在多候选仓库存在目录归属冲突时，先通过实际 worktree list / .git 元数据 / 物理前缀核实真实登记属主。"""
        clean_repos: List[str] = []
        for rp in candidate_repos:
            s_rp = str(rp or "").strip()
            if s_rp not in clean_repos:
                clean_repos.append(s_rp)
        non_empty_repos = [r for r in clean_repos if r]
        if not non_empty_repos:
            return ""
        if len(non_empty_repos) == 1:
            return non_empty_repos[0]

        target_abs = os.path.abspath(wt_path)
        target_rp = os.path.realpath(wt_path) if Path(wt_path).exists() else target_abs

        # 1) 优先向各候选仓库实际查询 git worktree list --porcelain 核实当前登记归属
        any_porcelain_seen = False
        for rp in non_empty_repos:
            if not is_foreign_os_path(rp) and Path(rp).is_dir():
                try:
                    ls_p = cls._run_git(rp, "worktree", "list", "--porcelain")
                    ls_out = str(ls_p.stdout or "")
                    if ls_p.returncode == 0 and "worktree " in ls_out:
                        any_porcelain_seen = True
                        for ln in ls_out.splitlines():
                            if ln.startswith("worktree "):
                                entry_p = ln[len("worktree "):].strip()
                                if entry_p and (
                                    os.path.realpath(entry_p) == target_rp
                                    or os.path.abspath(entry_p) == target_abs
                                ):
                                    return rp
                except (OSError, subprocess.SubprocessError):
                    pass

        # 2) 检查目标目录内 .git 文件指向的真实仓库
        dot_git = Path(wt_path) / ".git"
        if dot_git.is_file():
            try:
                raw_gd = dot_git.read_text(encoding="utf-8", errors="replace").strip()
                if raw_gd.startswith("gitdir:"):
                    gd_str = raw_gd[len("gitdir:"):].strip()
                    gd_norm = os.path.normpath(
                        os.path.join(os.path.abspath(wt_path), gd_str) if not os.path.isabs(gd_str) else gd_str
                    )
                    for rp in non_empty_repos:
                        if not is_foreign_os_path(rp):
                            rp_norm = os.path.normpath(os.path.abspath(rp))
                            if gd_norm.startswith(rp_norm + os.sep):
                                return rp
            except OSError:
                pass

        # 3) 物理路径归属前缀匹配；若多仓冲突且现存目录未能通过 worktree list / .git / 物理子目录确认真实归属（含查询超时、报错或均未登记），严禁盲猜最后仓库！
        for rp in reversed(non_empty_repos):
            rp_abs = os.path.abspath(rp)
            if target_abs.startswith(rp_abs + os.sep):
                return rp
        if Path(wt_path).exists() and not is_scratch_path(wt_path):
            return ""
        return non_empty_repos[-1]

    @classmethod
    def cleanup_worktree(
        cls,
        repo_root: str,
        *,
        worktree_path: Optional[str],
        branch_name: Optional[str],
        delete_remote_branch: bool = False,
        swarm_id: str = "",
        member_name: str = "",
        strict: bool = False,
        progress_out: Optional[Dict[str, bool]] = None,
    ) -> None:
        dir_done = False
        branch_done = False
        if progress_out is not None:
            progress_out["dir_cleaned"] = False
            progress_out["branch_cleaned"] = False

        try:
            if worktree_path and is_scratch_path(worktree_path):
                cleanup_scratch_dir(
                    worktree_path,
                    expected_swarm_id=swarm_id,
                    expected_member=member_name,
                )
                if strict and Path(worktree_path).exists():
                    raise SafeWorkerError(f"scratch directory cleanup failed: {worktree_path}", is_quota=False)
                dir_done = True
                if progress_out is not None:
                    progress_out["dir_cleaned"] = True
                return

            dir_errors: List[str] = []
            branch_errors: List[str] = []
            has_valid_repo = bool(repo_root and not is_foreign_os_path(repo_root) and Path(repo_root).is_dir())
            if worktree_path and bool(repo_root) and _paths_refer_to_same_location(worktree_path, repo_root):
                # worktree_path 与目标主仓库指向同一物理位置（含符号链接/samefile/realpath 别名）：入口同时阻断目录删除与主仓分支清理！
                dir_done = True
                branch_done = True
                if progress_out is not None:
                    progress_out["dir_cleaned"] = True
                    progress_out["branch_cleaned"] = True
                return
            if worktree_path:
                try:
                    # 仅允许清理路径中带 worktree / .swarm 标识的受管目录，绝不误删主工作树（含符号链接/samefile 别名）
                    norm_wt = str(Path(worktree_path).resolve()) if Path(worktree_path).exists() else os.path.abspath(worktree_path)
                    norm_root = str(Path(repo_root).resolve()) if has_valid_repo else ""
                    is_same_as_root = has_valid_repo and _paths_refer_to_same_location(worktree_path, repo_root)
                    is_managed_wt_path = (not is_same_as_root) and norm_wt != norm_root and (".swarm/" in norm_wt or "worktree" in norm_wt.lower())
                    if is_managed_wt_path:
                        if strict and not has_valid_repo:
                            dir_errors.append(f"repository unavailable for worktree cleanup: {repo_root!r}")
                        elif has_valid_repo:
                            wt_proc = cls._run_git(repo_root, "worktree", "remove", "--force", norm_wt)
                            wt_rm_rc = int(wt_proc.returncode)
                            wt_err_l = f"{wt_proc.stdout or ''}\n{wt_proc.stderr or ''}".strip().lower()
                            if wt_rm_rc == 0:
                                if Path(norm_wt).exists():
                                    shutil.rmtree(norm_wt, ignore_errors=True)
                                if strict and Path(norm_wt).exists():
                                    dir_errors.append(f"worktree directory still exists: {norm_wt}")
                            elif not strict:
                                if Path(norm_wt).exists():
                                    shutil.rmtree(norm_wt, ignore_errors=True)
                            else:
                                # strict 模式：
                                # 1) 若目录已不存在且当前仓库未登记，视为幂等已删（0 次 rmtree）；
                                # 2) 若目录仍存在，绝不能仅凭当前仓库未登记就强删异仓工作树！必须同时满足：非 locked、位于当前仓库物理子目录内、无 .git 元数据、且对目录自身执行 worktree list 证明其回溯主仓正是当前仓库且未登记。
                                is_locked_err = "locked" in wt_err_l
                                target_rp = os.path.realpath(norm_wt)
                                norm_root_rp = os.path.realpath(norm_root)
                                unregistered_in_repo = False
                                if not is_locked_err:
                                    ls_proc = cls._run_git(repo_root, "worktree", "list", "--porcelain")
                                    ls_out = str(ls_proc.stdout or "")
                                    if ls_proc.returncode == 0 and "worktree " in ls_out:
                                        reg_paths = [
                                            os.path.realpath(ln[len("worktree "):].strip())
                                            for ln in ls_out.splitlines()
                                            if ln.startswith("worktree ")
                                        ]
                                        unregistered_in_repo = (target_rp not in reg_paths) and (norm_wt not in reg_paths)
                                if not Path(norm_wt).exists():
                                    if not unregistered_in_repo:
                                        dir_errors.append(f"git worktree remove failed (rc={wt_rm_rc})")
                                else:
                                    proven_same_repo_orphan = False
                                    if (
                                        unregistered_in_repo
                                        and target_rp.startswith(norm_root_rp + os.sep)
                                        and not (Path(norm_wt) / ".git").exists()
                                    ):
                                        self_ls = cls._run_git(norm_wt, "worktree", "list", "--porcelain")
                                        self_out = str(self_ls.stdout or "")
                                        if self_ls.returncode == 0 and "worktree " in self_out:
                                            self_regs = [
                                                os.path.realpath(ln[len("worktree "):].strip())
                                                for ln in self_out.splitlines()
                                                if ln.startswith("worktree ")
                                            ]
                                            if self_regs and self_regs[0] == norm_root_rp and target_rp not in self_regs and norm_wt not in self_regs:
                                                proven_same_repo_orphan = True
                                    if proven_same_repo_orphan:
                                        try:
                                            os.rmdir(norm_wt)
                                        except OSError as rmdir_exc:
                                            dir_errors.append(
                                                f"orphan worktree directory not empty or unremovable ({rmdir_exc}): {norm_wt}"
                                            )
                                        if Path(norm_wt).exists() and not dir_errors:
                                            dir_errors.append(f"worktree directory still exists: {norm_wt}")
                                    else:
                                        dir_errors.append(f"git worktree remove failed (rc={wt_rm_rc})")
                        elif Path(norm_wt).exists():
                            shutil.rmtree(norm_wt, ignore_errors=True)
                except (OSError, subprocess.SubprocessError) as exc_dir:
                    if strict:
                        dir_errors.append(f"worktree cleanup error: {exc_dir}")

                # 目录核验完成即刻独立落账，确保后续任何分支返回非零或抛出 TimeoutExpired / OSError 都完整保留目录已清证据！
                dir_done = not dir_errors
                if progress_out is not None:
                    progress_out["dir_cleaned"] = dir_done

            if branch_name and branch_name.startswith("swarm/"):
                if not has_valid_repo:
                    if strict:
                        branch_errors.append(f"repository unavailable for branch cleanup: {branch_name}")
                else:
                    try:
                        br_proc = cls._run_git(repo_root, "branch", "-D", branch_name)
                        if strict and br_proc.returncode != 0:
                            br_err_l = f"{br_proc.stdout or ''}\n{br_proc.stderr or ''}".strip().lower()
                            ref_proc = cls._run_git(repo_root, "show-ref", "--verify", f"refs/heads/{branch_name}")
                            br_already_absent = (
                                ("not found" in br_err_l)
                                and (ref_proc.returncode != 0)
                                and not (Path(repo_root) / ".git" / "refs" / "heads" / branch_name).exists()
                            )
                            if not br_already_absent:
                                branch_errors.append(f"git branch -D {branch_name} failed (rc={br_proc.returncode})")
                        if delete_remote_branch:
                            cls._run_git(repo_root, "push", "origin", "--delete", branch_name, timeout=30.0)
                    except (OSError, subprocess.SubprocessError) as exc_br:
                        if strict:
                            branch_errors.append(f"git branch cleanup error for {branch_name}: {exc_br}")

                branch_done = not branch_errors
                if progress_out is not None:
                    progress_out["branch_cleaned"] = branch_done

            cleanup_errors = dir_errors + branch_errors
            if strict and cleanup_errors:
                err_obj = SafeWorkerError("; ".join(cleanup_errors), is_quota=False)
                err_obj.dir_cleaned = dir_done  # type: ignore[attr-defined]
                err_obj.branch_cleaned = branch_done  # type: ignore[attr-defined]
                raise err_obj
        except BaseException as raw_exc:
            try:
                setattr(raw_exc, "dir_cleaned", dir_done)
                setattr(raw_exc, "branch_cleaned", branch_done)
            except Exception:
                pass
            raise


# ==================== 异构 Agent 执行驱动（Paseo 优先 + 原生 CLI 兜底） ====================


def _parse_paseo_ts(raw: Any) -> Optional[float]:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    try:
        norm = f"{s[:-1]}+00:00" if s.endswith("Z") else s
        return __import__("datetime").datetime.fromisoformat(norm).timestamp()
    except Exception:
        return None


class PaseoWorkerDriver:
    """对接本机私有 matrix-paseo.service (private.sock) 的会话与 Worktree 驱动。"""

    def __init__(self, paseo_bin: str, paseo_env: Dict[str, str]) -> None:
        self.paseo_bin = paseo_bin
        self.paseo_env = paseo_env

    def build_spawn_cmd(
        self,
        swarm_id: str,
        params: Dict[str, Any],
        prompt: str,
        *,
        resolved_cwd: str = "",
        is_scratch: bool = False,
    ) -> List[str]:
        member = str(params.get("member_name") or "worker")
        raw_pm = str(params.get("provider_model") or "codex/gpt-6.3-astra@max").strip()
        clean_pm, _slug, _fam, effort = split_provider_model_and_effort(
            raw_pm,
            explicit_effort=params.get("reasoning_effort"),
        )
        if clean_pm.endswith("/default"):
            clean_pm = clean_pm.split("/", 1)[0]
        existing_wt = str(params.get("worktree_path") or "").strip()
        has_existing_wt = bool(existing_wt and not is_foreign_os_path(existing_wt) and Path(existing_wt).is_dir())
        eff_cwd = (resolved_cwd or "").strip()
        if not eff_cwd:
            eff_cwd, is_scratch, _note = resolve_worker_cwd(
                str(params.get("repo_root") or ""),
                worktree_path=existing_wt,
                workspace_mode=str(params.get("workspace_mode") or "inherit"),
                role=str(params.get("role") or ""),
                owned_paths=list(params.get("owned_paths") or []),
                branch_name=str(params.get("branch_name") or ""),
                swarm_id=swarm_id,
                member_name=member,
                driver="paseo",
                provider_model=clean_pm,
            )
        ws_mode = str(params.get("workspace_mode") or "inherit")
        role_val = str(params.get("role") or "author")
        branch_name = str(params.get("branch_name") or f"swarm/{swarm_id}/{member}")
        slug = compute_paseo_worktree_slug(swarm_id, member)
        spawn_nonce = str(params.get("_paseo_spawn_nonce") or "").strip()
        title_str = f"[{swarm_id}] @{member} [{spawn_nonce}]" if spawn_nonce else f"[{swarm_id}] @{member}"

        cmd = [
            self.paseo_bin,
            "run",
            "--no-wait",
            "--json",
            "--title",
            title_str,
            "--provider",
            clean_pm,
            "--cwd",
            eff_cwd,
            "--env",
            f"MATRIX_SWARM_ID={swarm_id}",
            "--env",
            f"MATRIX_SWARM_MEMBER={member}",
            "--env",
            f"MATRIX_SWARM_ROLE={role_val}",
            "--env",
            "MATRIX_SWARM_MANAGED_WORKER=1",
        ]
        if spawn_nonce:
            cmd.extend(["--env", f"MATRIX_SWARM_SPAWN_NONCE={spawn_nonce}"])
        if effort:
            cmd.extend(["--thinking", effort])
        pm_low = clean_pm.lower()
        is_readonly = role_val in ("verifier", "visual-verifier", "researcher") and ws_mode == "inherit"
        if any(k in pm_low for k in ("antigravity", "gemini", "neon", "carbon", "helium")):
            agy_tok_flag = str(self.paseo_env.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE") or "1").strip()
            cmd.extend(["--env", f"AGY_CLI_FORCE_FILE_TOKEN_STORAGE={agy_tok_flag}"])
        elif any(k in pm_low for k in ("claude", "opus", "sonnet", "fable", "haiku")):
            cmd.extend(["--mode", "auto" if is_readonly else "bypassPermissions"])
        elif any(k in pm_low for k in ("codex", "gpt-", "astra", "sol", "terra", "luna")):
            cmd.extend(["--mode", "auto-review" if is_readonly else "full-access"])
            if is_swarm_codex_home_isolation_enabled(self.paseo_env):
                cmd.extend(["--env", f"CODEX_HOME={get_swarm_codex_home(self.paseo_env)}"])

        # 仅转发经实时探活的无凭据本机回环代理至 Paseo `--env`（绝不将外部或含凭据 URL 暴露于 argv），并对失效回环键显式置空
        safe_proxy_kv, clear_proxy_keys = resolve_safe_loopback_proxy_controls(self.paseo_env)
        for pk in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
            pv = safe_proxy_kv.get(pk)
            if pv:
                cmd.extend(["--env", f"{pk}={pv}"])
        for dead_pk in clear_proxy_keys:
            cmd.extend(["--env", f"{dead_pk}="])

        if ws_mode in ("worktree", "branch") and not has_existing_wt and not is_scratch:
            cmd.extend(
                [
                    "--new-workspace",
                    "worktree",
                    "--worktree-mode",
                    "branch-off",
                    "--new-branch",
                    branch_name,
                    "--worktree-slug",
                    slug,
                ]
            )
            base_commit = str(params.get("base_commit") or "").strip()
            base_branch = str(params.get("base_branch") or "").strip()
            if base_branch:
                cmd.extend(["--base", f"refs/heads/{base_branch}"])
            elif base_commit:
                cmd.extend(["--base", base_commit])

        cmd.append(prompt)
        return cmd

    @staticmethod
    def _try_extract_json_spawn_receipt_detail(
        raw_output: Any,
        *,
        home_dir: str = "",
    ) -> Tuple[str, str, bool, bool, bool]:
        """从完整顶层 JSON 记录中提取 agent 会话创建回执 `(agent_id, wt_path, needs_reconcile, saw_failed_creation, saw_cwd_conflict)`。

        - 严格只解析 stack 深度 0 的完整顶层 JSON 对象/数组，外层残缺时绝不降入内层子对象；
        - 明确的 agent 创建信号伴随失败态（如 `type=agent_created, agentId=..., Status=failed`）时返回 `("", "", True, True, ...)`，
          强制走 `spawn_nonce` 对账并锁定失败终态，严禁重跑 `paseo run` 或降级 CLI；
        - 递归路径收集检出记录内或跨事件路径冲突时显式返回 `saw_cwd_conflict=True`，由调用方直接锁存至 `workspace_state`，严禁当作缺 `cwd` 走 `inspect` 补查覆盖！
        """
        if raw_output is None:
            return ("", "", False, False, False)
        if isinstance(raw_output, bytes):
            txt = raw_output.decode("utf-8", errors="replace").strip()
        else:
            txt = str(raw_output).strip()
        if not txt:
            return ("", "", False, False, False)
        parsed_dicts, had_corrupt = _parse_top_level_json_dicts(txt)
        found_pairs: List[Tuple[str, str]] = []
        any_conflict = False
        saw_failed_creation = False
        saw_cwd_conflict = False
        for parsed in parsed_dicts:
            if _is_paseo_failed_agent_creation_payload(parsed):
                saw_failed_creation = True
                any_conflict = True
                _fc_cwd, fc_cwd_conf = _extract_paseo_cwd_and_conflict(parsed, home_dir=home_dir)
                if fc_cwd_conf:
                    saw_cwd_conflict = True
                continue
            if _is_paseo_non_agent_event_payload(parsed):
                continue
            aid, has_conflict = _extract_paseo_agent_id_and_conflict(parsed, is_spawn_event_stream=True)
            if has_conflict:
                any_conflict = True
                _hc_cwd, hc_cwd_conf = _extract_paseo_cwd_and_conflict(parsed, home_dir=home_dir)
                if hc_cwd_conf:
                    saw_cwd_conflict = True
                continue
            if aid:
                p_cwd, p_cwd_conf = _extract_paseo_cwd_and_conflict(parsed, home_dir=home_dir)
                if p_cwd_conf:
                    saw_cwd_conflict = True
                    found_pairs.append((aid, ""))
                else:
                    found_pairs.append((aid, p_cwd))
        distinct_aids = {a for a, _w in found_pairs}
        distinct_wts = {_norm_local_ws_hint_path(w) for _a, w in found_pairs if w}
        if len(distinct_wts) > 1:
            saw_cwd_conflict = True
        if had_corrupt or any_conflict or saw_failed_creation or len(distinct_aids) > 1:
            return ("", "", True, saw_failed_creation, saw_cwd_conflict)
        if len(distinct_aids) == 1 and found_pairs:
            best_aid = found_pairs[-1][0]
            best_wt = "" if saw_cwd_conflict else next((w for _a, w in reversed(found_pairs) if w), "")
            return (best_aid, best_wt, False, False, saw_cwd_conflict)
        return ("", "", False, False, saw_cwd_conflict)

    @classmethod
    def _try_extract_json_spawn_receipt_info(cls, raw_output: Any, *, home_dir: str = "") -> Tuple[str, str, bool, bool]:
        aid, wt, needs_reconcile, saw_failed, _saw_cwd_conf = cls._try_extract_json_spawn_receipt_detail(
            raw_output,
            home_dir=home_dir,
        )
        return (aid, wt, needs_reconcile, saw_failed)

    @staticmethod
    def _inspect_stderr_structured_agent_events(raw_err: Any) -> Tuple[bool, bool, Set[str]]:
        """独立解析 `stderr`（及 `TimeoutExpired.stderr`）中的结构化 agent 事件。

        - 普通诊断文本与仅带通用 `id`（无明确 agent 创建信号）的诊断对象绝不作为会话凭据；
        - 一旦 `stderr` 出现明确 `agent_created` / `agentId` 创建信号（含伴失败态）或结构化 JSON 截断，立即标记走 `spawn_nonce` 对账并合并失败锁定！
        """
        if raw_err is None:
            return (False, False, set())
        txt = (
            raw_err.decode("utf-8", errors="replace").strip()
            if isinstance(raw_err, bytes)
            else str(raw_err).strip()
        )
        if not txt:
            return (False, False, set())
        if not re.search(
            r'(?:\{\s*"|\[\s*(?:\{|\[|"[^"\r\n]*"\s*,|(?:null|true|false|-?\d+(?:\.\d+)?)\s*,))',
            txt,
        ):
            return (False, False, set())
        parsed_dicts, had_corrupt = _parse_top_level_json_dicts(txt)
        needs_rec = bool(had_corrupt)
        saw_failed_create = False
        exp_aids: Set[str] = set()
        for parsed in parsed_dicts:
            if _is_paseo_failed_agent_creation_payload(parsed):
                saw_failed_create = True
                needs_rec = True
                continue
            if _is_paseo_non_agent_event_payload(parsed):
                continue
            containers, tags = _collect_paseo_event_containers_and_tags(parsed)
            if not _has_explicit_paseo_agent_creation_signal(containers, tags):
                continue
            aid, has_conf = _extract_paseo_agent_id_and_conflict(parsed, is_spawn_event_stream=True)
            needs_rec = True
            if has_conf or not aid:
                exp_aids.add("__conflict__")
            else:
                exp_aids.add(aid)
        return (needs_rec, saw_failed_create, exp_aids)

    @classmethod
    def _try_extract_json_spawn_receipt_with_status(cls, raw_output: Any) -> Tuple[str, str, bool]:
        aid, wt, needs_reconcile, _saw_failed = cls._try_extract_json_spawn_receipt_info(raw_output)
        return (aid, wt, needs_reconcile)

    @classmethod
    def _try_extract_json_spawn_receipt(cls, raw_output: Any) -> Tuple[str, str]:
        aid, wt, _needs_reconcile = cls._try_extract_json_spawn_receipt_with_status(raw_output)
        return (aid, wt)

    def _reconcile_unknown_spawn_with_failed_set(
        self,
        swarm_id: str,
        member_name: str,
        *,
        spawn_nonce: str = "",
        known_session_ids: Sequence[str] = (),
    ) -> Tuple[str, List[Tuple[str, str]], Set[str], Set[str]]:
        """按本次 `paseo run` 注入的唯一 `spawn_nonce` 在 `paseo ls --json` 已建会话清单中对账（含 `status=error/failed`、实包 `name` 标题与 `~/` 路径还原及记录内多路径冲突标记）。"""
        nonce_clean = str(spawn_nonce or "").strip()
        if not nonce_clean:
            return ("none", [], set(), set())
        clean_env = strip_internal_matrix_env(self.paseo_env)
        cli_home = _resolve_paseo_cli_home(clean_env)
        try:
            proc = subprocess.run(
                [self.paseo_bin, "ls", "--json"],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=8.0,
            )
        except (OSError, subprocess.SubprocessError):
            return ("error", [], set(), set())
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return ("error", [], set(), set())
        try:
            parsed = json.loads(proc.stdout)
        except ValueError:
            return ("error", [], set(), set())

        items: Any = None
        if isinstance(parsed, list):
            items = parsed
        elif isinstance(parsed, dict):
            for list_k in ("agents", "data", "items", "sessions"):
                if isinstance(parsed.get(list_k), list):
                    items = parsed[list_k]
                    break
        if not isinstance(items, list):
            return ("error", [], set(), set())

        expected_full_title = f"[{swarm_id}] @{member_name} [{nonce_clean}]"
        nonce_tag = f"[{nonce_clean}]"
        known_set = {str(x).strip() for x in known_session_ids if str(x).strip()}
        matches: List[Tuple[str, str]] = []
        failed_sids: Set[str] = set()
        cwd_conflict_sids: Set[str] = set()
        for raw_it in items:
            if not isinstance(raw_it, dict):
                continue
            it = _unwrap_paseo_payload(raw_it)
            if not it:
                continue
            cand_titles: List[str] = []
            for raw_tv in (
                it.get("Title"),
                it.get("title"),
                it.get("Name"),
                it.get("name"),
                raw_it.get("Title"),
                raw_it.get("title"),
                raw_it.get("Name"),
                raw_it.get("name"),
            ):
                if isinstance(raw_tv, str):
                    tv_clean = raw_tv.strip()
                    if tv_clean and tv_clean != "-" and tv_clean not in cand_titles:
                        cand_titles.append(tv_clean)

            env_obj = it.get("Env") or it.get("env") or raw_it.get("Env") or raw_it.get("env")
            if not isinstance(env_obj, dict):
                cfg_obj = it.get("Config") or it.get("config") or raw_it.get("Config") or raw_it.get("config")
                env_obj = (cfg_obj.get("env") or cfg_obj.get("Env")) if isinstance(cfg_obj, dict) else None
            env_nonce = str(env_obj.get("MATRIX_SWARM_SPAWN_NONCE") or "").strip() if isinstance(env_obj, dict) else ""
            env_sw = str(env_obj.get("MATRIX_SWARM_ID") or "").strip() if isinstance(env_obj, dict) else ""
            env_mb = str(env_obj.get("MATRIX_SWARM_MEMBER") or "").strip() if isinstance(env_obj, dict) else ""

            if len(cand_titles) > 1 and (
                expected_full_title in cand_titles
                or any(nonce_tag in t_c for t_c in cand_titles)
                or (env_nonce and env_nonce == nonce_clean)
            ):
                return ("error", [], set(), set())

            single_title = cand_titles[0] if len(cand_titles) == 1 else ""
            if env_nonce and env_nonce == nonce_clean:
                if (single_title and single_title != expected_full_title) or (
                    env_sw and env_sw != swarm_id
                ) or (
                    env_mb and env_mb != member_name
                ):
                    return ("error", [], set(), set())
            if single_title == expected_full_title:
                if (env_nonce and env_nonce != nonce_clean) or (
                    env_sw and env_sw != swarm_id
                ) or (
                    env_mb and env_mb != member_name
                ):
                    return ("error", [], set(), set())

            nonce_matched = bool(
                single_title == expected_full_title
                or (env_nonce and env_nonce == nonce_clean)
            )
            if not nonce_matched:
                continue
            sid, has_id_conflict = _extract_paseo_agent_id_and_conflict(
                raw_it,
                is_spawn_event_stream=False,
                allow_failed_session_state=True,
            )
            if has_id_conflict or not sid:
                return ("error", [], set(), set())
            if sid in known_set:
                continue
            it_containers, it_tags = _collect_paseo_event_containers_and_tags(raw_it)
            is_failed_sess = any(_has_paseo_negative_indicator(tg) for tg in it_tags) or any(
                _is_paseo_error_or_non_success_container(c_d) for c_d in it_containers
            )
            if is_failed_sess:
                failed_sids.add(sid)
            it_cwd, it_cwd_conf = _extract_paseo_cwd_and_conflict(raw_it, home_dir=cli_home)
            if it_cwd_conf:
                cwd_conflict_sids.add(sid)
                it_cwd = ""
            matches.append((sid, it_cwd))

        if len(matches) == 1:
            return ("matched", matches, failed_sids, cwd_conflict_sids)
        if len(matches) > 1:
            return ("ambiguous", matches, failed_sids, cwd_conflict_sids)
        return ("none", [], set(), set())

    def reconcile_unknown_spawn(
        self,
        swarm_id: str,
        member_name: str,
        *,
        spawn_nonce: str = "",
        known_session_ids: Sequence[str] = (),
    ) -> Tuple[str, List[Tuple[str, str]]]:
        """仅按本次 `paseo run` 注入的唯一 `spawn_nonce` 对账新建会话；未证实本次归属的旧同标题会话一律禁止认领或纳入清理！"""
        st, matches, _failed_sids, _cwd_conflict_sids = self._reconcile_unknown_spawn_with_failed_set(
            swarm_id,
            member_name,
            spawn_nonce=spawn_nonce,
            known_session_ids=known_session_ids,
        )
        return (st, matches)

    def spawn(
        self,
        swarm_id: str,
        params: Dict[str, Any],
        prompt: str,
        *,
        resolved_cwd: str = "",
        is_scratch: bool = False,
        can_retry: Optional[Callable[[], bool]] = None,
        pre_attempt_check: Optional[Callable[[int], None]] = None,
        on_session_created: Optional[Callable[[str, str], None]] = None,
        on_worktree_provisioned: Optional[Callable[[str, str], None]] = None,
        known_session_ids: Sequence[str] = (),
        seat_owned_worktrees: Sequence[str] = (),
        seat_owned_branches: Sequence[str] = (),
        launch_lock: Optional[Any] = None,
        workspace_state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if isinstance(workspace_state, dict):
            workspace_state["driver_checked"] = True
        raw_pm = str(params.get("provider_model") or "codex/gpt-6.3-astra@max").strip().lower()
        if any(k in raw_pm for k in ("codex", "gpt-", "astra", "sol", "terra", "luna")):
            paseo_home_dir = Path(
                str(self.paseo_env.get("PASEO_HOME") or (Path.home() / ".local" / "share" / "MatrixAIHub" / "paseo" / "home"))
            )
            try:
                ensure_swarm_codex_home(
                    base_env=self.paseo_env,
                    trusted_paths=[
                        str(params.get("repo_root") or ""),
                        resolved_cwd,
                        str(paseo_home_dir / "worktrees"),
                        str(get_scratch_root()),
                    ],
                )
            except Exception as exc_ch:
                logger.warning("Failed to prepare isolated CODEX_HOME before Paseo spawn: %s", exc_ch)

        max_attempts = max(1, min(3, int(params.get("_paseo_spawn_attempts") or 2)))
        raw_backoff = params.get("_paseo_spawn_retry_backoff_sec")
        retry_backoff_sec = max(0.0, float(1.5 if raw_backoff is None else raw_backoff))
        ws_mode = str(params.get("workspace_mode") or "inherit")
        repo_root = str(params.get("repo_root") or "").strip()
        member = str(params.get("member_name") or "worker")
        exp_branch = str(params.get("branch_name") or f"swarm/{swarm_id}/{member}")

        seat_wt_reals = {
            os.path.realpath(str(w))
            for w in seat_owned_worktrees
            if str(w or "").strip() and not is_foreign_os_path(str(w))
        }
        seat_br_set = {str(b).strip() for b in seat_owned_branches if str(b or "").strip()}
        pre_reg_wt: Optional[str] = None
        pre_absence_confirmed = False
        pre_expected_base_sha = ""
        existing_wt_param = str(params.get("worktree_path") or "").strip()
        has_existing_wt = bool(existing_wt_param and not is_foreign_os_path(existing_wt_param) and Path(existing_wt_param).is_dir())
        if ws_mode in ("worktree", "branch") and not is_scratch and repo_root:
            outer_pre_ok = True if not isinstance(workspace_state, dict) else bool(workspace_state.get("pre_absence_confirmed", True))
            wt_probe_ok, pre_reg_wt = GitWorktreeManager.probe_registered_branch_worktree(repo_root, exp_branch)
            br_probe_ok, pre_br_exists = GitWorktreeManager.probe_local_branch_exists(repo_root, exp_branch)
            pre_absence_confirmed = bool(
                outer_pre_ok and wt_probe_ok and br_probe_ok and pre_reg_wt is None and not pre_br_exists
            )
            if isinstance(workspace_state, dict):
                workspace_state["pre_absence_confirmed"] = pre_absence_confirmed
                workspace_state["pre_reg_wt"] = pre_reg_wt
            pre_expected_base_sha = GitWorktreeManager.resolve_expected_spawn_base_sha(
                repo_root,
                base_branch=str(params.get("base_branch") or ""),
                base_commit=str(params.get("base_commit") or ""),
            )
        can_adopt_branch_wt = (
            has_existing_wt
            or pre_absence_confirmed
            or (exp_branch in seat_br_set)
            or (bool(pre_reg_wt) and os.path.realpath(pre_reg_wt) in seat_wt_reals)
        )
        # 无席位归属且任一建树前预查未确认不存在（已存在非本席位分支/工作树或 Git 探测失败）时，必须在发起 `paseo run` 前直接阻断新建！
        if ws_mode in ("worktree", "branch") and not is_scratch and not has_existing_wt and repo_root and not can_adopt_branch_wt:
            raise SafeWorkerError(
                f"WORKSPACE_CREATE_FAILED: target branch {exp_branch} already exists or pre-spawn git verification failed",
                is_quota=False,
            )

        obtained_agent_id = ""
        obtained_wt_path = ""
        reconciled_session_failed = False
        observed_ws_receipt_wt = ""
        observed_ws_receipt_conflict = False
        verified_reused_wt = ""
        last_exc: Optional[BaseException] = None

        def _record_ws_output_evidence(raw_txt_ev: Any, *, include_generic_agent_cwd: bool = False, home_dir: str = "") -> None:
            nonlocal observed_ws_receipt_wt, observed_ws_receipt_conflict
            h_wt, h_conf = _extract_paseo_workspace_path_hint_and_conflict(
                raw_txt_ev,
                include_generic_agent_cwd=include_generic_agent_cwd,
                home_dir=home_dir,
            )
            if h_conf:
                observed_ws_receipt_conflict = True
            if h_wt:
                if observed_ws_receipt_wt and _norm_local_ws_hint_path(observed_ws_receipt_wt) != _norm_local_ws_hint_path(h_wt):
                    observed_ws_receipt_conflict = True
                else:
                    observed_ws_receipt_wt = h_wt
            if isinstance(workspace_state, dict):
                workspace_state["ws_receipt_wt"] = observed_ws_receipt_wt
                workspace_state["ws_receipt_conflict"] = observed_ws_receipt_conflict

        def _can_hand_off_verified_worktree(cand_wt: str, local_receipt_wt: str = "") -> bool:
            """所有 `on_worktree_provisioned` 调用前的统一闸门：核对累计工作区回执路径与冲突标志，任何路径矛盾均只允许登记会话 ID，严禁交接工作树！"""
            nonlocal observed_ws_receipt_conflict
            if observed_ws_receipt_conflict:
                return False
            loc_clean = str(local_receipt_wt or "").strip()
            if observed_ws_receipt_wt and loc_clean:
                if _norm_local_ws_hint_path(observed_ws_receipt_wt) != _norm_local_ws_hint_path(loc_clean):
                    observed_ws_receipt_conflict = True
                    if isinstance(workspace_state, dict):
                        workspace_state["ws_receipt_conflict"] = True
                    return False
            eff_expected_wt = observed_ws_receipt_wt or loc_clean
            if eff_expected_wt and _norm_local_ws_hint_path(cand_wt) != _norm_local_ws_hint_path(eff_expected_wt):
                return False
            return GitWorktreeManager.is_pristine_provisioned_worktree(
                cand_wt,
                swarm_id,
                member,
                expected_base_commit=pre_expected_base_sha,
                require_base_match=True,
                explicit_receipt_wt=eff_expected_wt,
                repo_root=repo_root,
                expected_branch=exp_branch,
            )

        def _handle_unknown_run_outcome(reason_msg: str, cur_nonce: str) -> Tuple[str, str]:
            nonlocal reconciled_session_failed, observed_ws_receipt_conflict
            rec_st, rec_matches, rec_failed_sids, rec_cwd_conflict_sids = self._reconcile_unknown_spawn_with_failed_set(
                swarm_id,
                member,
                spawn_nonce=cur_nonce,
                known_session_ids=known_session_ids,
            )
            if rec_st == "matched" and len(rec_matches) == 1:
                m_sid, m_wt = rec_matches[0]
                if m_sid in rec_failed_sids:
                    reconciled_session_failed = True
                if m_sid in rec_cwd_conflict_sids:
                    observed_ws_receipt_conflict = True
                    if isinstance(workspace_state, dict):
                        workspace_state["ws_receipt_conflict"] = True
                    m_wt = ""
                return (m_sid, m_wt)
            if rec_st == "ambiguous":
                amb_norm_wts = {
                    _norm_local_ws_hint_path(w)
                    for _s, w in rec_matches
                    if str(w or "").strip()
                }
                if (
                    bool(rec_cwd_conflict_sids)
                    or len(amb_norm_wts) > 1
                    or (
                        observed_ws_receipt_wt
                        and any(nw != _norm_local_ws_hint_path(observed_ws_receipt_wt) for nw in amb_norm_wts)
                    )
                ):
                    observed_ws_receipt_conflict = True
                    if isinstance(workspace_state, dict):
                        workspace_state["ws_receipt_conflict"] = True
                handed_off_amb_wt = False
                for amb_sid, amb_wt in rec_matches:
                    if callable(on_session_created):
                        on_session_created(amb_sid, amb_wt)
                    if (
                        not handed_off_amb_wt
                        and not observed_ws_receipt_conflict
                        and amb_wt
                        and ws_mode in ("worktree", "branch")
                        and not is_scratch
                        and not has_existing_wt
                        and repo_root
                        and can_adopt_branch_wt
                        and pre_absence_confirmed
                        and pre_reg_wt is None
                        and callable(on_worktree_provisioned)
                    ):
                        post_amb_ok, reg_amb_wt = GitWorktreeManager.probe_registered_branch_worktree(repo_root, exp_branch)
                        if post_amb_ok and reg_amb_wt and _can_hand_off_verified_worktree(reg_amb_wt, amb_wt):
                            handed_off_amb_wt = True
                            on_worktree_provisioned(reg_amb_wt, exp_branch)
                raise _PaseoOutcomeUnconfirmedError(
                    f"{reason_msg} (reconciled {len(rec_matches)} ambiguous Paseo sessions for nonce={cur_nonce})"
                )
            raise _PaseoOutcomeUnconfirmedError(reason_msg)

        def _inspect_and_adopt_worktree_after_fail(fail_exc: BaseException, *, home_dir: str = "") -> None:
            nonlocal verified_reused_wt
            if (
                verified_reused_wt
                or observed_ws_receipt_conflict
                or ws_mode not in ("worktree", "branch")
                or is_scratch
                or str(params.get("worktree_path") or "").strip()
                or not repo_root
            ):
                return
            has_ws_ev, receipt_wt = _extract_paseo_workspace_creation_evidence(fail_exc, home_dir=home_dir)
            post_wt_ok, reg_wt = GitWorktreeManager.probe_registered_branch_worktree(repo_root, exp_branch)
            post_br_ok, post_br_exists = GitWorktreeManager.probe_local_branch_exists(repo_root, exp_branch)
            if post_wt_ok and reg_wt and not observed_ws_receipt_conflict and (
                (
                    os.path.realpath(reg_wt) in seat_wt_reals
                    and (not observed_ws_receipt_wt or _norm_local_ws_hint_path(reg_wt) == _norm_local_ws_hint_path(observed_ws_receipt_wt))
                )
                or (
                    can_adopt_branch_wt
                    and pre_absence_confirmed
                    and pre_reg_wt is None
                    and has_ws_ev
                    and _can_hand_off_verified_worktree(reg_wt, receipt_wt)
                )
            ):
                verified_reused_wt = reg_wt
                if callable(on_worktree_provisioned):
                    on_worktree_provisioned(reg_wt, exp_branch)
                return
            if (
                pre_absence_confirmed
                and (exp_branch not in seat_br_set)
                and (not post_wt_ok or not post_br_ok or reg_wt is not None or post_br_exists)
            ):
                raise RuntimeError(
                    f"WORKSPACE_CREATE_FAILED: unowned concurrent branch or worktree detected on {exp_branch}"
                )

        for attempt in range(1, max_attempts + 1):
            attempt_nonce = str(params.get("_paseo_spawn_nonce") or f"spn_{secrets.token_hex(6)}")
            attempt_params = dict(params)
            attempt_params["_paseo_spawn_nonce"] = attempt_nonce
            if verified_reused_wt:
                attempt_params["worktree_path"] = verified_reused_wt
            attempt_cwd = verified_reused_wt or resolved_cwd

            live_run_env, _has_lp, _dead_lp = resolve_live_proxy_env(self.paseo_env)
            clean_run_env = strip_internal_matrix_env(live_run_env)
            run_cli_home = _resolve_paseo_cli_home(clean_run_env)
            cmd = self.build_spawn_cmd(
                swarm_id,
                attempt_params,
                prompt,
                resolved_cwd=attempt_cwd,
                is_scratch=is_scratch,
            )

            use_real_popen = (
                launch_lock is not None
                and getattr(subprocess.run, "__module__", "") == "subprocess"
            )
            try:
                try:
                    if use_real_popen:
                        with launch_lock:
                            if callable(pre_attempt_check):
                                pre_attempt_check(attempt)
                            if attempt >= 2 and callable(can_retry) and not bool(can_retry()):
                                raise SafeWorkerError("Task superseded before Paseo spawn retry", is_quota=False)
                            popen_p = subprocess.Popen(
                                cmd,
                                env=clean_run_env,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                text=True,
                            )
                        try:
                            p_out_s, p_err_s = popen_p.communicate(timeout=60.0)
                        except subprocess.TimeoutExpired as exc_c1:
                            def _coerce_p_text(v: Any) -> str:
                                if v is None:
                                    return ""
                                return v.decode("utf-8", errors="replace") if isinstance(v, bytes) else str(v)

                            first_out = _coerce_p_text(
                                exc_c1.stdout if getattr(exc_c1, "stdout", None) is not None else getattr(exc_c1, "output", None)
                            )
                            first_err = _coerce_p_text(getattr(exc_c1, "stderr", None))
                            try:
                                popen_p.terminate()
                            except Exception:
                                pass
                            extra_out = ""
                            extra_err = ""
                            try:
                                if popen_p.poll() is None:
                                    popen_p.kill()
                                c2_out, c2_err = popen_p.communicate(timeout=2.0)
                                extra_out = _coerce_p_text(c2_out)
                                extra_err = _coerce_p_text(c2_err)
                            except subprocess.TimeoutExpired as exc_c2:
                                extra_out = _coerce_p_text(
                                    exc_c2.stdout if getattr(exc_c2, "stdout", None) is not None else getattr(exc_c2, "output", None)
                                )
                                extra_err = _coerce_p_text(getattr(exc_c2, "stderr", None))
                            except Exception:
                                pass
                            merged_out = extra_out if (extra_out and first_out in extra_out) else f"{first_out}\n{extra_out}".strip()
                            merged_err = extra_err if (extra_err and first_err in extra_err) else f"{first_err}\n{extra_err}".strip()
                            raise subprocess.TimeoutExpired(cmd, 60.0, output=merged_out, stderr=merged_err)
                        proc_rc = int(popen_p.returncode if popen_p.returncode is not None else 1)
                        raw_out = (p_out_s or "").strip()
                        raw_err = (p_err_s or "").strip()
                    else:
                        if launch_lock is not None:
                            with launch_lock:
                                if callable(pre_attempt_check):
                                    pre_attempt_check(attempt)
                                if attempt >= 2 and callable(can_retry) and not bool(can_retry()):
                                    raise SafeWorkerError("Task superseded before Paseo spawn retry", is_quota=False)
                        else:
                            if callable(pre_attempt_check):
                                pre_attempt_check(attempt)
                            if attempt >= 2 and callable(can_retry) and not bool(can_retry()):
                                raise SafeWorkerError("Task superseded before Paseo spawn retry", is_quota=False)
                        proc = subprocess.run(
                            cmd,
                            env=clean_run_env,
                            capture_output=True,
                            text=True,
                            timeout=60.0,
                        )
                        proc_rc = proc.returncode
                        raw_out = (proc.stdout or "").strip()
                        raw_err = (proc.stderr or "").strip()
                except subprocess.TimeoutExpired as exc_to:
                    to_raw = exc_to.stdout if getattr(exc_to, "stdout", None) is not None else getattr(exc_to, "output", None)
                    to_err = getattr(exc_to, "stderr", None)
                    _record_ws_output_evidence(to_raw, include_generic_agent_cwd=True, home_dir=run_cli_home)
                    _record_ws_output_evidence(to_err, include_generic_agent_cwd=False, home_dir=run_cli_home)
                    # 超时异常分别解析 stdout 与 stderr 的完整结构化事件，合并路径矛盾与失败证据！
                    to_aid, to_wt, to_reconcile, to_saw_failed, to_saw_cwd_conf = self._try_extract_json_spawn_receipt_detail(
                        to_raw,
                        home_dir=run_cli_home,
                    )
                    if to_saw_cwd_conf:
                        observed_ws_receipt_conflict = True
                        if isinstance(workspace_state, dict):
                            workspace_state["ws_receipt_conflict"] = True
                    to_err_rec, to_err_saw_failed, to_err_aids = self._inspect_stderr_structured_agent_events(to_err)
                    if to_saw_failed or to_err_saw_failed:
                        reconciled_session_failed = True
                    to_stderr_conflict = (
                        to_err_saw_failed
                        or ("__conflict__" in to_err_aids)
                        or bool(to_aid and to_err_aids and to_err_aids != {to_aid})
                        or bool(to_err_rec and not to_err_aids)
                    )
                    if to_aid and not to_reconcile and not to_stderr_conflict:
                        obtained_agent_id = to_aid
                        obtained_wt_path = "" if observed_ws_receipt_conflict else to_wt
                        break
                    obtained_agent_id, obtained_wt_path = _handle_unknown_run_outcome(
                        "paseo run timed out before returning complete creation receipt",
                        attempt_nonce,
                    )
                    break

                _record_ws_output_evidence(raw_out, include_generic_agent_cwd=True, home_dir=run_cli_home)
                _record_ws_output_evidence(raw_err, include_generic_agent_cwd=False, home_dir=run_cli_home)
                # 分别解析 stdout 与 stderr 结构化事件并合并矛盾/失败证据（普通诊断文本与 stderr 通用 id 绝不作为会话凭据）
                early_json_aid, early_json_wt, early_needs_reconcile, early_saw_failed, early_saw_cwd_conf = (
                    self._try_extract_json_spawn_receipt_detail(
                        raw_out,
                        home_dir=run_cli_home,
                    )
                )
                if early_saw_cwd_conf:
                    observed_ws_receipt_conflict = True
                    if isinstance(workspace_state, dict):
                        workspace_state["ws_receipt_conflict"] = True
                err_needs_rec, err_saw_failed, err_exp_aids = self._inspect_stderr_structured_agent_events(raw_err)
                if early_saw_failed or err_saw_failed:
                    reconciled_session_failed = True
                stderr_conflicts_stdout = (
                    err_saw_failed
                    or ("__conflict__" in err_exp_aids)
                    or bool(early_json_aid and err_exp_aids and err_exp_aids != {early_json_aid})
                    or bool(err_needs_rec and not err_exp_aids)
                )
                if early_json_aid and not early_needs_reconcile and not stderr_conflicts_stdout:
                    obtained_agent_id = early_json_aid
                    obtained_wt_path = "" if observed_ws_receipt_conflict else early_json_wt
                    break
                if early_needs_reconcile or err_needs_rec or stderr_conflicts_stdout:
                    combined_rec = f"{raw_err}\n{raw_out}".strip()
                    obtained_agent_id, obtained_wt_path = _handle_unknown_run_outcome(
                        combined_rec or "paseo run returned truncated or conflicting JSON receipt",
                        attempt_nonce,
                    )
                    break

                if proc_rc != 0:
                    combined = f"{raw_err}\n{raw_out}".strip()
                    if "outcome_unknown" in combined.lower():
                        obtained_agent_id, obtained_wt_path = _handle_unknown_run_outcome(
                            combined or "paseo run returned REQUEST_OUTCOME_UNKNOWN",
                            attempt_nonce,
                        )
                        break
                    raise RuntimeError(combined or f"paseo run exited with {proc_rc}")

                agent_id = ""
                wt_path = ""
                cand_line = raw_out.splitlines()[-1].strip() if raw_out else ""
                if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,127}", cand_line):
                    agent_id = cand_line

                if not agent_id:
                    obtained_agent_id, obtained_wt_path = _handle_unknown_run_outcome(
                        "paseo run exited 0 without valid session id",
                        attempt_nonce,
                    )
                    break

                obtained_agent_id = agent_id
                obtained_wt_path = wt_path
                break
            except RuntimeError as exc_sp:
                last_exc = exc_sp
                if isinstance(exc_sp, (_PaseoOutcomeUnconfirmedError, SafeWorkerError)):
                    raise
                # 首轮一旦在 workspace_ready 后进入 agent 阶段失败，必须在重试前立即核验并持久化新工作树，杜绝次轮 connection refused 或取消时丢失待清记录！
                try:
                    _inspect_and_adopt_worktree_after_fail(exc_sp, home_dir=run_cli_home)
                except RuntimeError as exc_adopt:
                    last_exc = exc_adopt
                    raise exc_adopt
                retryable = is_retryable_paseo_create_error(exc_sp)
                if attempt >= max_attempts or not retryable:
                    raise
                if callable(can_retry) and not bool(can_retry()):
                    raise
                logger.warning(
                    "Paseo spawn attempt %d/%d failed for [%s] @%s (%s); retrying in %.1fs",
                    attempt,
                    max_attempts,
                    swarm_id,
                    member,
                    redact_sensitive_text(str(exc_sp))[:180],
                    retry_backoff_sec,
                )
                slept = 0.0
                while slept < retry_backoff_sec:
                    if callable(can_retry) and not bool(can_retry()):
                        raise
                    step_s = min(0.05, retry_backoff_sec - slept)
                    time.sleep(step_s)
                    slept += step_s
                if callable(can_retry) and not bool(can_retry()):
                    raise

        if not obtained_agent_id:
            assert last_exc is not None
            raise last_exc

        # 拿到 session_id 后立即登记并退出 `paseo run` 循环；若缺 cwd 且尚未检出路径冲突，仅单独重试只读 inspect 并统一核验路径冲突！
        if callable(on_session_created):
            on_session_created(obtained_agent_id, obtained_wt_path)
        if not obtained_wt_path and not observed_ws_receipt_conflict:
            insp_cli_home = _resolve_paseo_cli_home(self.paseo_env)
            for insp_try in range(2):
                try:
                    insp = self.inspect(obtained_agent_id)
                    insp_cwd, insp_cwd_conf = _extract_paseo_cwd_and_conflict(insp, home_dir=insp_cli_home)
                    if insp_cwd_conf:
                        observed_ws_receipt_conflict = True
                        if isinstance(workspace_state, dict):
                            workspace_state["ws_receipt_conflict"] = True
                        obtained_wt_path = ""
                        break
                    if insp_cwd:
                        obtained_wt_path = insp_cwd
                        if callable(on_session_created):
                            on_session_created(obtained_agent_id, obtained_wt_path)
                        break
                except (subprocess.TimeoutExpired, OSError, RuntimeError):
                    pass
                if insp_try == 0 and not obtained_wt_path and not observed_ws_receipt_conflict:
                    time.sleep(0.05)

        if observed_ws_receipt_wt and obtained_wt_path:
            if _norm_local_ws_hint_path(observed_ws_receipt_wt) != _norm_local_ws_hint_path(obtained_wt_path):
                observed_ws_receipt_conflict = True
                if isinstance(workspace_state, dict):
                    workspace_state["ws_receipt_conflict"] = True
        out_spawn: Dict[str, Any] = {
            "driver_session_id": obtained_agent_id,
            "worktree_path": obtained_wt_path,
            "ws_receipt_wt": observed_ws_receipt_wt,
            "ws_receipt_conflict": observed_ws_receipt_conflict,
        }
        if reconciled_session_failed:
            out_spawn["reconciled_failed"] = True
        return out_spawn

    def wake(self, session_id: str, prompt: str) -> Dict[str, Any]:
        # 必须使用 --no-wait 异步入队并指定 --behavior queue；严格校验 Paseo 0.22.3 JSON 回执中的目标 agentId 与合法投递状态
        clean_target = (session_id or "").strip()
        if not clean_target:
            raise RuntimeError("paseo send requires non-empty session_id")
        if is_swarm_codex_home_isolation_enabled(self.paseo_env):
            try:
                if get_swarm_codex_home(self.paseo_env).is_dir():
                    ensure_swarm_codex_home(base_env=self.paseo_env)
            except Exception:
                pass
        proc = subprocess.run(
            [
                self.paseo_bin,
                "send",
                "--no-wait",
                "--behavior",
                "queue",
                "--json",
                clean_target,
                prompt,
            ],
            env=strip_internal_matrix_env(self.paseo_env),
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(err or f"paseo send failed for {clean_target}")
        raw_out = (proc.stdout or "").strip()
        if not raw_out:
            raise RuntimeError(f"paseo send returned empty receipt for {clean_target}")
        try:
            parsed = json.loads(raw_out)
        except ValueError as exc:
            raise RuntimeError(f"paseo send returned malformed JSON receipt for {clean_target}") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError(f"paseo send returned non-object receipt for {clean_target}")
        payload = (
            parsed["data"]
            if (parsed.get("type") == "single" and isinstance(parsed.get("data"), dict))
            else parsed
        )
        if payload.get("error") or payload.get("ok") is False:
            raise RuntimeError(str(payload.get("error") or f"paseo send rejected for {clean_target}"))
        receipt_id = _extract_paseo_id(payload)
        id_matches = bool(
            receipt_id
            and (
                receipt_id == clean_target
                or (len(clean_target) >= 4 and receipt_id.startswith(clean_target))
                or (len(receipt_id) >= 4 and clean_target.startswith(receipt_id))
            )
        )
        if not id_matches:
            raise RuntimeError(f"paseo send receipt missing or mismatched agentId for {clean_target}")
        st_val = str(
            payload.get("status")
            or payload.get("Status")
            or payload.get("deliveryStatus")
            or payload.get("delivery")
            or ""
        ).strip().lower()
        if st_val not in ("sent", "queued"):
            raise RuntimeError(f"paseo send rejected with status={st_val or 'missing'} for {clean_target}")
        return {"status": st_val, "agent_id": receipt_id, "raw": payload}

    def allow_pending_permissions(
        self,
        session_id: str,
        perms: Optional[List[Any]] = None,
        readonly: bool = False,
        scratch_readonly: bool = False,
        timeout: float = 10.0,
    ) -> None:
        clean_env = strip_internal_matrix_env(self.paseo_env)
        eff_to = max(0.05, float(timeout))
        if (readonly or scratch_readonly) and perms:
            # scratch 无仓模式仅允许黑板 MCP 工具，拒绝 shell/文件读写等一切非黑板工具
            for p in perms:
                if not isinstance(p, dict):
                    continue
                req_id = str(p.get("id") or "")
                tool_name = str(p.get("tool") or "").lower()
                if scratch_readonly:
                    if not req_id:
                        continue
                    deny = not _is_board_mcp_tool_name(tool_name)
                else:
                    deny = any(w in tool_name for w in ("write", "edit", "delete", "patch", "rm"))
                if deny:
                    if not req_id:
                        continue
                    subprocess.run(
                        [self.paseo_bin, "permit", "deny", session_id, req_id],
                        env=clean_env,
                        capture_output=True,
                        text=True,
                        timeout=eff_to,
                    )
                    continue
                cmd_allow = [self.paseo_bin, "permit", "allow", session_id]
                if req_id:
                    cmd_allow.append(req_id)
                subprocess.run(cmd_allow, env=clean_env, capture_output=True, text=True, timeout=eff_to)
            return
        if scratch_readonly:
            return
        subprocess.run(
            [self.paseo_bin, "permit", "allow", session_id],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=eff_to,
        )

    def wait_until_idle(
        self,
        session_id: str,
        timeout_sec: float = 900.0,
        on_progress: Optional[Any] = None,
        readonly: bool = False,
        scratch_readonly: bool = False,
        expect_queued_turn: bool = False,
        on_inspect: Optional[Any] = None,
        idle_timeout_sec: Optional[float] = None,
    ) -> str:
        """持续跟踪 Paseo Agent 直至真实退出 running 状态，所有阻塞调用均按剩余预算限流，且返回后先复核截止时间再接受终态。"""
        clean_env = strip_internal_matrix_env(self.paseo_env)
        eff_wall = max(0.05, float(timeout_sec))
        eff_idle = (
            min(eff_wall, max(0.05, float(idle_timeout_sec)))
            if idle_timeout_sec is not None
            else eff_wall
        )
        start_mono = time.monotonic()
        wall_deadline = start_mono + eff_wall
        last_activity_mono = start_mono
        min_budget = min(eff_wall, eff_idle)
        init_sleep = min(2.0, min_budget * 0.25) if min_budget > 1.0 else min(0.05, min_budget * 0.2)
        if init_sleep > 0.0:
            time.sleep(init_sleep)

        last_status = "running"
        need_queued_recheck = bool(expect_queued_turn)
        prev_telemetry_sig: Optional[str] = None
        prev_logs_sig: Optional[Tuple[str, ...]] = None

        def _cur_deadline() -> float:
            return min(wall_deadline, last_activity_mono + eff_idle)

        def _note_activity_from_inspect(snap: Dict[str, Any], now_after: float, pre_deadline: float) -> None:
            nonlocal prev_telemetry_sig, last_activity_mono
            if now_after >= pre_deadline or not isinstance(snap, dict) or not snap:
                return
            u_at = str(snap.get("UpdatedAt") or snap.get("updatedAt") or "")
            u_usg = snap.get("LastUsage") if "LastUsage" in snap else snap.get("lastUsage")
            sig = f"{u_at}|{json.dumps(u_usg, sort_keys=True, default=str)}"
            if prev_telemetry_sig is None:
                prev_telemetry_sig = sig
            elif sig != prev_telemetry_sig:
                prev_telemetry_sig = sig
                last_activity_mono = now_after

        def _inspect_bounded() -> Optional[Dict[str, Any]]:
            pre_dl = _cur_deadline()
            rem_i = pre_dl - time.monotonic()
            if rem_i <= 0.0:
                return None
            try:
                snap = self.inspect(session_id, timeout=min(10.0, max(0.05, rem_i)))
            except subprocess.TimeoutExpired:
                return None
            now_after = time.monotonic()
            if now_after >= pre_dl or now_after >= wall_deadline:
                return None
            _note_activity_from_inspect(snap, now_after, pre_dl)
            if callable(on_inspect):
                try:
                    on_inspect(snap)
                except Exception:
                    pass
            return snap

        def _confirm_terminal_or_continue(cand_st: str) -> Optional[str]:
            nonlocal need_queued_recheck, last_status
            if time.monotonic() >= _cur_deadline():
                return "timeout"
            if not need_queued_recheck or cand_st not in ("idle", "completed"):
                return cand_st
            need_queued_recheck = False
            rem_now = _cur_deadline() - time.monotonic()
            if rem_now <= 0.0:
                return "timeout"
            grace = min(2, int(rem_now)) if rem_now >= 1.0 else 0
            if grace > 0:
                try:
                    subprocess.run(
                        [self.paseo_bin, "wait", "--timeout", str(grace), session_id],
                        env=clean_env,
                        capture_output=True,
                        text=True,
                        timeout=min(float(grace) + 1.0, max(0.05, rem_now)),
                    )
                except subprocess.TimeoutExpired:
                    pass
            elif rem_now > 0.0:
                time.sleep(min(0.1, rem_now))
            re_insp = _inspect_bounded()
            if re_insp is None:
                return "timeout"
            re_st = str(re_insp.get("Status") or re_insp.get("status") or "").strip().lower()
            if re_st:
                last_status = re_st
            if re_st in ("running", "starting", "busy", "pending"):
                return None
            return re_st or cand_st

        while True:
            if time.monotonic() >= _cur_deadline():
                break
            insp = _inspect_bounded()
            if insp is None:
                break
            pending_perms = insp.get("PendingPermissions") or insp.get("pendingPermissions") or []
            if pending_perms:
                rem_perm = _cur_deadline() - time.monotonic()
                if rem_perm <= 0.0:
                    break
                last_activity_mono = time.monotonic()
                try:
                    self.allow_pending_permissions(
                        session_id,
                        perms=pending_perms,
                        readonly=readonly,
                        scratch_readonly=scratch_readonly,
                        timeout=min(10.0, max(0.05, _cur_deadline() - time.monotonic())),
                    )
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= _cur_deadline():
                        break
            status_val = str(insp.get("Status") or insp.get("status") or "").strip().lower()
            if status_val:
                last_status = status_val
            if status_val in ("idle", "stopped", "completed", "failed", "error", "archived"):
                confirmed = _confirm_terminal_or_continue(status_val)
                if confirmed == "timeout":
                    break
                if confirmed is not None:
                    return confirmed
                continue

            rem = _cur_deadline() - time.monotonic()
            if rem <= 0.0:
                break
            wait_t0 = time.monotonic()
            if rem >= 1.0:
                slice_wait = min(20, max(1, int(rem)))
                try:
                    subprocess.run(
                        [self.paseo_bin, "wait", "--timeout", str(slice_wait), session_id],
                        env=clean_env,
                        capture_output=True,
                        text=True,
                        timeout=min(float(slice_wait) + 2.0, max(0.05, rem)),
                    )
                except subprocess.TimeoutExpired:
                    pass
            else:
                time.sleep(min(0.1, rem))

            if time.monotonic() >= _cur_deadline():
                break

            if callable(on_progress):
                pre_prog_dl = _cur_deadline()
                rem_prog = pre_prog_dl - time.monotonic()
                if rem_prog <= 0.0:
                    break
                try:
                    can_pass_budget = False
                    try:
                        p_sig = py_inspect.signature(on_progress)
                        can_pass_budget = any(
                            p.kind in (
                                py_inspect.Parameter.POSITIONAL_ONLY,
                                py_inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                py_inspect.Parameter.VAR_POSITIONAL,
                            )
                            for p in p_sig.parameters.values()
                        )
                    except (TypeError, ValueError):
                        can_pass_budget = False
                    prog_ret = on_progress(rem_prog) if can_pass_budget else on_progress()
                    now_after_prog = time.monotonic()
                    if now_after_prog >= pre_prog_dl or now_after_prog >= wall_deadline:
                        break
                    if prog_ret is True:
                        last_activity_mono = now_after_prog
                except Exception:
                    if time.monotonic() >= pre_prog_dl:
                        break
            elif eff_idle < eff_wall:
                rem_log = _cur_deadline() - time.monotonic()
                if rem_log > 0.0:
                    try:
                        cur_tail = tuple(self.fetch_log_tail(session_id, timeout=min(15.0, max(0.05, rem_log))))
                        now_log = time.monotonic()
                        if now_log < _cur_deadline() and now_log < wall_deadline:
                            if prev_logs_sig is None:
                                prev_logs_sig = cur_tail
                            elif cur_tail != prev_logs_sig:
                                prev_logs_sig = cur_tail
                                last_activity_mono = now_log
                    except Exception:
                        pass

            # 再次确认真实状态，若已不在 running 且尚未超期则结束等待
            insp2 = _inspect_bounded()
            if insp2 is None:
                break
            if not (insp2.get("PendingPermissions") or insp2.get("pendingPermissions")):
                st2 = str(insp2.get("Status") or insp2.get("status") or "").strip().lower()
                if st2:
                    last_status = st2
                if st2 and st2 not in ("running", "starting", "busy", "pending"):
                    confirmed2 = _confirm_terminal_or_continue(st2)
                    if confirmed2 == "timeout":
                        break
                    if confirmed2 is not None:
                        return confirmed2
                    continue

            elapsed_wait = time.monotonic() - wait_t0
            rem_after = _cur_deadline() - time.monotonic()
            if elapsed_wait < 0.01 and rem_after > 0.0:
                time.sleep(min(0.05, rem_after))

        return "timeout"

    def inspect(self, session_id: str, timeout: float = 10.0) -> Dict[str, Any]:
        proc = subprocess.run(
            [self.paseo_bin, "inspect", "--json", session_id],
            env=strip_internal_matrix_env(self.paseo_env),
            capture_output=True,
            text=True,
            timeout=max(0.05, float(timeout)),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                data = json.loads(proc.stdout)
                if isinstance(data, dict):
                    unwrapped = _unwrap_paseo_payload(data)
                    if unwrapped is not data and isinstance(unwrapped, dict):
                        out_d = dict(unwrapped)
                        out_d["_paseo_raw_envelope"] = data
                        return out_d
                    return unwrapped
            except ValueError:
                pass
        return {}

    def fetch_log_tail(self, session_id: str, timeout: float = 15.0) -> List[str]:
        proc = subprocess.run(
            [self.paseo_bin, "logs", session_id],
            env=strip_internal_matrix_env(self.paseo_env),
            capture_output=True,
            text=True,
            timeout=max(0.05, float(timeout)),
        )
        raw = (proc.stdout or proc.stderr or "").splitlines()
        return [ln for ln in raw if ln.strip()][-MAX_LOG_LINES:]

    @staticmethod
    def _is_target_session_absent(err_text: str, session_id: str, *, allow_already_stopped: bool = False) -> bool:
        """严格判定 Paseo CLI 非零退出是否为明确的目标会话已不存在（排除 socket/store/非目标 ID 等故障）。"""
        err_l = (err_text or "").strip().lower()
        sid_l = (session_id or "").strip().lower()
        if not err_l or not sid_l:
            return False
        # 任何连接/文件/目录/会话库/套接字/超时/权限类系统错误一律视为真实故障，严禁当成目标会话已消失！
        transport_fault_tokens = (
            "no such file",
            "directory",
            "session store",
            "store not found",
            "database",
            "config",
            "binary",
            "executable",
            "command not found",
            "daemon",
            "socket",
            "connect:",
            "connection refused",
            "permission denied",
            "access denied",
            "timed out",
            "timeout",
            "broken pipe",
            "internal error",
            "unavailable",
            "econnrefused",
            "enoent",
        )
        if any(ft in err_l for ft in transport_fault_tokens):
            return False
        # 提取完整 ID token（包含连字符/下划线/点号）后与目标 session_id 做精确全等比较，杜绝 session-1 误匹配 session-1-extra！
        id_tok = r"['\"`]?([a-z0-9_.-]+)['\"`]?"
        absent_id_patterns = [
            rf"(?:^|[\s:])(?:session|agent)\s+{id_tok}\s+(?:is\s+)?(?:not\s+found|does\s+not\s+exist|already\s+deleted)(?:$|[\s.,;!?)])",
            rf"(?:^|[\s:])(?:no\s+such|unknown)\s+(?:session|agent)\s*:?\s*{id_tok}(?:$|[\s.,;!?)])",
            rf"^{id_tok}\s*:\s*(?:(?:session|agent)\s+)?(?:not\s+found|does\s+not\s+exist|already\s+deleted)(?:$|[\s.,;!?)])",
        ]
        if allow_already_stopped:
            absent_id_patterns.append(
                rf"(?:^|[\s:])(?:session|agent)\s+{id_tok}\s+(?:is\s+)?already\s+stopped(?:$|[\s.,;!?)])"
            )
        for pat in absent_id_patterns:
            for m_hit in re.finditer(pat, err_l):
                if m_hit.group(1) == sid_l:
                    return True
        return False

    def stop(self, session_id: str) -> None:
        if not session_id:
            return
        proc = subprocess.run(
            [self.paseo_bin, "stop", session_id],
            env=strip_internal_matrix_env(self.paseo_env),
            capture_output=True,
            text=True,
            timeout=20.0,
        )
        if proc.returncode != 0:
            combined_err = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
            if self._is_target_session_absent(combined_err, session_id, allow_already_stopped=True):
                return
            raise RuntimeError(f"Paseo stop failed (rc={proc.returncode}): {(proc.stderr or proc.stdout or '').strip()[:200]}")

    def delete(self, session_id: str) -> None:
        if not session_id:
            return
        proc = subprocess.run(
            [self.paseo_bin, "delete", session_id],
            env=strip_internal_matrix_env(self.paseo_env),
            capture_output=True,
            text=True,
            timeout=25.0,
        )
        if proc.returncode != 0:
            combined_err = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
            if self._is_target_session_absent(combined_err, session_id, allow_already_stopped=False):
                return
            raise RuntimeError(f"Paseo delete failed (rc={proc.returncode}): {(proc.stderr or proc.stdout or '').strip()[:200]}")


class DirectCliWorkerDriver:
    """无 Paseo 节点（如 gpu_cluster）或 Paseo 故障时的原生 CLI + GitWorktreeManager 兜底驱动。"""

    @staticmethod
    def _extract_json_event_fields(obj: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
        """从单段 JSON 或 Codex / Claude / AGY NDJSON 事件中提取会话/线程 ID 与助手文本（兼容嵌套 item/thread/session_meta）。"""
        sid_cand: Any = (
            obj.get("conversationId")
            or obj.get("conversation_id")
            or obj.get("session_id")
            or obj.get("sessionId")
            or obj.get("thread_id")
            or obj.get("threadId")
        )
        if not sid_cand:
            for nested_key in ("thread", "session", "conversation"):
                nested_obj = obj.get(nested_key)
                if isinstance(nested_obj, dict) and nested_obj.get("id"):
                    sid_cand = nested_obj["id"]
                    break
        if not sid_cand and isinstance(obj.get("params"), dict):
            p_obj = obj["params"]
            sid_cand = p_obj.get("threadId") or p_obj.get("thread_id") or p_obj.get("sessionId") or p_obj.get("session_id")
        if not sid_cand and obj.get("type") == "session_meta" and isinstance(obj.get("payload"), dict):
            pl = obj["payload"]
            sid_cand = pl.get("session_id") or pl.get("id")

        sid_out = str(sid_cand).strip() if sid_cand and str(sid_cand).strip() else None

        text_out: Optional[str] = None
        for text_key in ("result", "response", "text", "output"):
            val = obj.get(text_key)
            if isinstance(val, str) and val.strip():
                text_out = val
                break

        if text_out is None and isinstance(obj.get("item"), dict):
            item_obj = obj["item"]
            item_type = str(item_obj.get("type") or "").strip().lower()
            if item_type in ("agent_message", "assistant_message", "message"):
                if isinstance(item_obj.get("text"), str) and item_obj["text"].strip():
                    text_out = item_obj["text"]
                elif isinstance(item_obj.get("content"), list):
                    parts = [
                        str(c.get("text"))
                        for c in item_obj["content"]
                        if isinstance(c, dict)
                        and str(c.get("type") or "") in ("output_text", "text", "")
                        and isinstance(c.get("text"), str)
                    ]
                    joined = "\n".join([p for p in parts if p.strip()])
                    if joined:
                        text_out = joined

        if text_out is None and obj.get("type") == "response_item" and isinstance(obj.get("payload"), dict):
            pl_item = obj["payload"]
            if str(pl_item.get("role") or "").lower() == "assistant" and isinstance(pl_item.get("content"), list):
                parts2 = [
                    str(c.get("text"))
                    for c in pl_item["content"]
                    if isinstance(c, dict)
                    and str(c.get("type") or "") in ("output_text", "text", "")
                    and isinstance(c.get("text"), str)
                ]
                joined2 = "\n".join([p for p in parts2 if p.strip()])
                if joined2:
                    text_out = joined2

        return sid_out, text_out

    @staticmethod
    def build_cli_command(
        provider_model: str,
        prompt: str,
        *,
        session_id: Optional[str] = None,
        role: str = "author",
        reasoning_effort: Optional[str] = None,
        scratch_readonly: bool = False,
        ephemeral: bool = False,
    ) -> Tuple[List[str], str]:
        _clean_pm, model_part, fam, effort = split_provider_model_and_effort(
            provider_model or "codex/gpt-6.3-astra@max",
            explicit_effort=reasoning_effort,
        )
        if model_part == "default":
            model_part = ""
        is_readonly = role in ("verifier", "visual-verifier", "researcher") or scratch_readonly

        if fam == "gemini":
            if scratch_readonly:
                raise SafeWorkerError(
                    "CROSS_NODE_REPO_NOT_FOUND: readonly scratch unsupported for unrestricted driver",
                    is_quota=False,
                )
            prefer_gemini_cli = str(provider_model or "").strip().lower().startswith("gemini/")
            agy_bin = find_cli_binary("agy")
            gemini_bin = find_cli_binary("gemini")
            if (prefer_gemini_cli and gemini_bin) or (not agy_bin and gemini_bin):
                cmd = [gemini_bin, "-p", prompt, "--output-format", "json"]
                if model_part:
                    cmd.extend(["-m", model_part])
                if not is_readonly:
                    cmd.append("--yolo")
                if session_id:
                    cmd.extend(["--resume", session_id])
                return cmd, "gemini"
            if not agy_bin:
                raise RuntimeError("本机未找到 agy 或 gemini CLI")
            eff_model = model_part or "gemini-4-neon-xhigh"
            cmd = [
                agy_bin,
                "-p",
                prompt,
                "--model",
                eff_model,
                "--mode",
                "auto",
                "--dangerously-skip-permissions",
                "--output-format",
                "json",
            ]
            if session_id:
                cmd.extend(["--resume", session_id])
            return cmd, "gemini"

        if fam == "claude":
            bin_path = find_cli_binary("claude")
            if not bin_path:
                raise RuntimeError("本机未找到 claude CLI")
            if scratch_readonly:
                exact_tools = ",".join(f"mcp__matrix-swarm__{t}" for t in _BOARD_READ_POST_TOOLS)
                cmd = [
                    bin_path,
                    "-p",
                    prompt,
                    "--allowedTools",
                    exact_tools,
                    "--output-format",
                    "json",
                ]
            elif is_readonly:
                cmd = [
                    bin_path,
                    "-p",
                    prompt,
                    "--allowedTools",
                    "mcp__matrix-swarm__*,Read,Grep,Glob,Bash",
                    "--output-format",
                    "json",
                ]
            else:
                cmd = [
                    bin_path,
                    "-p",
                    prompt,
                    "--permission-mode",
                    "bypassPermissions",
                    "--output-format",
                    "json",
                ]
            if model_part:
                cmd.extend(["--model", model_part])
            if effort in ("low", "medium", "high", "xhigh", "max"):
                cmd.extend(["--effort", effort])
            if session_id:
                cmd.extend(["--resume", session_id])
            return cmd, "claude"

        bin_path = find_cli_binary("codex")
        if not bin_path:
            raise RuntimeError("本机未找到 codex CLI")
        if session_id:
            cmd = [
                bin_path,
                "exec",
                "resume",
                "--json",
                "-c",
                'approval_policy="never"',
            ]
            if scratch_readonly:
                cmd.extend(["--skip-git-repo-check", "-c", 'sandbox_mode="read-only"'])
            if effort:
                cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
            cmd.extend([session_id, prompt])
        else:
            if scratch_readonly:
                # 严禁带 --approve-for-me（其默认切至 workspace-write），显式锁定 read-only + skip-git-repo-check
                cmd = [
                    bin_path,
                    "exec",
                    "-s",
                    "read-only",
                    "--skip-git-repo-check",
                    "-c",
                    'approval_policy="never"',
                    "--json",
                ]
            else:
                sb_mode = "read-only" if is_readonly else "workspace-write"
                cmd = [bin_path, "exec", "--approve-for-me", "-s", sb_mode, "--json"]
            if ephemeral:
                cmd.append("--ephemeral")
            if model_part:
                cmd.extend(["-m", model_part])
            if effort:
                cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
            cmd.append(prompt)
        return cmd, "codex"

    @staticmethod
    def _read_head_tail_text(fpath: Path, chunk_bytes: int = 65536) -> str:
        try:
            with open(fpath, "rb") as fh:
                head = fh.read(chunk_bytes)
                try:
                    fh.seek(0, os.SEEK_END)
                    total = fh.tell()
                except OSError:
                    total = len(head)
                if total <= len(head):
                    return head.decode("utf-8", errors="ignore")
                tail_off = max(len(head), total - chunk_bytes)
                fh.seek(tail_off, os.SEEK_SET)
                tail = fh.read(chunk_bytes)
            return head.decode("utf-8", errors="ignore") + "\n" + tail.decode("utf-8", errors="ignore")
        except OSError:
            return ""

    @classmethod
    def _scan_dir_files_sorted(
        cls,
        root_p: Path,
        *,
        max_depth: int = 3,
        newest_subdirs: int = 8,
        per_dir_cap: int = 4096,
    ) -> List[Tuple[float, Path]]:
        """独立预算扫描单个根路径：每层先按 st_mtime 降序排列再递归最新子目录，绝不被数百个旧文件饿死新条目。"""
        skip_names = {".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", "dist", "target"}
        collected: List[Tuple[float, Path]] = []

        def _walk(cur_p: Path, depth: int) -> None:
            if not cur_p.exists():
                return
            if cur_p.is_file():
                try:
                    collected.append((float(cur_p.stat().st_mtime), cur_p))
                except OSError:
                    pass
                return
            if depth <= 0:
                return
            dir_entries: List[Tuple[float, Path, bool]] = []
            scanned = 0
            try:
                with os.scandir(str(cur_p)) as it:
                    for entry in it:
                        if scanned >= per_dir_cap:
                            break
                        if entry.name in skip_names:
                            continue
                        scanned += 1
                        try:
                            st = entry.stat(follow_symlinks=False)
                            is_d = entry.is_dir(follow_symlinks=False)
                            dir_entries.append((float(st.st_mtime), Path(entry.path), is_d))
                        except OSError:
                            continue
            except OSError:
                return
            dir_entries.sort(key=lambda item: item[0], reverse=True)
            subdirs_taken = 0
            for mt_e, p_e, is_d in dir_entries:
                if is_d:
                    if depth > 1 and subdirs_taken < newest_subdirs:
                        subdirs_taken += 1
                        _walk(p_e, depth - 1)
                else:
                    collected.append((mt_e, p_e))

        _walk(root_p, max_depth)
        collected.sort(key=lambda item: item[0], reverse=True)
        return collected

    @classmethod
    def _default_shared_cli_roots(
        cls,
        family: str,
        env: Dict[str, str],
    ) -> List[Tuple[Path, int, int, str]]:
        home = Path.home()
        if family == "gemini":
            agy_home = Path(str(env.get("ANTIGRAVITY_HOME") or (home / ".gemini" / "antigravity-cli")))
            return [
                (agy_home / "log", 2, 32, "file"),
                (agy_home / "brain", 5, 64, "conv_dir"),
            ]
        if family == "codex":
            codex_home = Path(str(env.get("CODEX_HOME") or (home / ".codex")))
            return [(codex_home / "sessions", 4, 32, "file")]
        if family == "claude":
            return [(home / ".claude" / "projects", 3, 64, "file")]
        return []

    @classmethod
    def _probe_cli_activity_mtime(
        cls,
        family: str,
        cwd: str,
        env: Dict[str, str],
        *,
        extra_paths: Optional[Sequence[str]] = None,
        session_id: Optional[str] = None,
        swarm_id: str = "",
        member_name: str = "",
        prompt: str = "",
        child_pid: Optional[int] = None,
        cwd_is_dedicated_worktree: bool = False,
        pre_launch_mtimes: Optional[Dict[str, float]] = None,
        launch_wall_time: float = 0.0,
        affiliated_units: Optional[Set[str]] = None,
        affiliated_files: Optional[Set[str]] = None,
        checked_unmatched_sizes: Optional[Dict[str, int]] = None,
    ) -> float:
        """按本轮独有标识与固定跟踪已确认文件采样最近活动时间，杜绝同群兄弟会话日志误续命与多新兄弟目录挤占淘汰。"""
        if extra_paths is not None:
            max_explicit = 0.0
            for raw_ep in extra_paths:
                ep_s = str(raw_ep or "").strip()
                if not ep_s:
                    continue
                ep_path = Path(ep_s)
                if ep_path.is_dir():
                    try:
                        d_mt = float(ep_path.stat().st_mtime)
                        if d_mt > max_explicit:
                            max_explicit = d_mt
                    except OSError:
                        pass
                for mt_f, _fp in cls._scan_dir_files_sorted(ep_path, max_depth=4, newest_subdirs=16):
                    if mt_f > max_explicit:
                        max_explicit = mt_f
            return max_explicit

        max_mt = 0.0
        aff_set = affiliated_units if affiliated_units is not None else set()
        aff_files = affiliated_files if affiliated_files is not None else set()
        unmatched_sizes = checked_unmatched_sizes if checked_unmatched_sizes is not None else {}
        pre_map = pre_launch_mtimes or {}
        floor_wall = (launch_wall_time - 2.0) if launch_wall_time > 0 else 0.0

        sid_clean = str(session_id or "").strip()
        swm_clean = str(swarm_id or "").strip()
        mem_clean = str(member_name or "").strip()
        prompt_clean = str(prompt or "").strip()
        prompt_needle = prompt_clean[:64] if len(prompt_clean) >= 12 else ""
        pid_val = int(child_pid) if isinstance(child_pid, int) and child_pid > 0 else 0
        pid_token_re = re.compile(rf"(?<!\d){pid_val}(?!\d)") if pid_val > 0 else None

        # 严禁将裸 swarm_id 或可能命中前缀的子串 session_id 作为无边界匹配凭证！
        sid_text_re = (
            re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(sid_clean)}(?![A-Za-z0-9_-])")
            if sid_clean
            else None
        )
        exact_needles: List[str] = []
        if prompt_needle and prompt_needle != swm_clean:
            exact_needles.append(prompt_needle)
        if pid_val > 0:
            exact_needles.extend(
                [
                    f'"pid":{pid_val}',
                    f'"pid": {pid_val}',
                    f"pid={pid_val}",
                    f"[{pid_val}]",
                ]
            )
        if swm_clean and mem_clean:
            exact_needles.extend(
                [
                    f"[Matrix Swarm {swm_clean}] You are @{mem_clean}",
                    f"[Matrix Swarm {swm_clean}] Board wakeup for @{mem_clean}",
                ]
            )

        peer_header_re = re.compile(
            r"\[Matrix Swarm [^\]]+\]\s+(?:You are|Board wakeup for)\s+@([A-Za-z0-9_.-]+)"
        )
        peer_env_re = re.compile(r"MATRIX_SWARM_MEMBER=([A-Za-z0-9_.-]+)")
        structured_member_json_re = re.compile(
            r'"(?:member|member_name|author_member)"\s*:\s*"([A-Za-z0-9_.-]+)"'
        )
        structured_member_kv_re = re.compile(
            r"(?:^|[\s,;(\[{])(?:member|member_name)=([A-Za-z0-9_.-]+)"
        )
        structured_sid_json_re = re.compile(
            r'"(?:session_id|sessionId|conversation_id|conversationId|thread_id|threadId)"\s*:\s*"([A-Za-z0-9_.-]+)"'
        )

        def _inspect_file_owner_conflict(cand_path: Path) -> Tuple[bool, int, str]:
            """返回 `(has_conflict, file_size, text_sample)`：任何明示其他 member 或其他 session_id 的文件一律判冲突。"""
            try:
                f_sz = int(cand_path.stat().st_size)
            except OSError:
                return (True, -1, "")
            if f_sz <= 0:
                return (False, 0, "")
            txt_s = cls._read_head_tail_text(cand_path)
            if txt_s:
                if mem_clean:
                    for rx_mem in (peer_header_re, peer_env_re, structured_member_json_re, structured_member_kv_re):
                        for m_hit in rx_mem.finditer(txt_s):
                            if m_hit.group(1) != mem_clean:
                                return (True, f_sz, txt_s)
                if sid_clean:
                    for m_sid in structured_sid_json_re.finditer(txt_s):
                        if m_sid.group(1) != sid_clean:
                            return (True, f_sz, txt_s)
            return (False, f_sz, txt_s)

        # 1. 优先对已确认归属本轮的文件与会话子目录做固定直扫，绝不因后续新增 >8 个较新兄弟目录而丢失跟踪；
        #    但已固定目录内后续新增的未核验文件仍须先通过结构化属主冲突检查，杜绝共享目录下异成员/异会话新文件串入续命！
        for pinned_f in list(aff_files):
            try:
                mt_pf = float(Path(pinned_f).stat().st_mtime)
                if mt_pf > pre_map.get(pinned_f, 0.0) + 1e-6 and (floor_wall <= 0.0 or mt_pf >= floor_wall):
                    if mt_pf > max_mt:
                        max_mt = mt_pf
            except OSError:
                continue
        for pinned_u in list(aff_set):
            p_u_obj = Path(pinned_u)
            if p_u_obj.is_dir():
                for mt_pu, fp_pu in cls._scan_dir_files_sorted(p_u_obj, max_depth=4, newest_subdirs=16):
                    fp_pu_s = str(fp_pu)
                    if fp_pu_s not in aff_files:
                        try:
                            cur_pu_sz = int(fp_pu.stat().st_size)
                        except OSError:
                            continue
                        if cur_pu_sz == unmatched_sizes.get(fp_pu_s, -1):
                            continue
                        pu_conflict, pu_sz, pu_txt = _inspect_file_owner_conflict(fp_pu)
                        if pu_conflict:
                            if pu_sz > 0:
                                unmatched_sizes[fp_pu_s] = pu_sz
                            continue
                        if pu_sz <= 0 or not pu_txt.strip():
                            # 0 字节或并发 O_TRUNC 清空瞬间尚未写出可核验内容：不固定且不计入活跃续命，待写出内容后再核验属主！
                            continue
                        aff_files.add(fp_pu_s)
                        unmatched_sizes.pop(fp_pu_s, None)
                    if mt_pu > pre_map.get(fp_pu_s, 0.0) + 1e-6 and (floor_wall <= 0.0 or mt_pu >= floor_wall):
                        if mt_pu > max_mt:
                            max_mt = mt_pu

        def _name_has_full_sid(raw_name: str) -> bool:
            if not sid_clean or not raw_name:
                return False
            stem0 = raw_name.split(".", 1)[0]
            stem_last = Path(raw_name).stem
            for cand_st in (raw_name, stem0, stem_last):
                if (
                    cand_st == sid_clean
                    or cand_st.endswith(f"-{sid_clean}")
                    or cand_st.endswith(f"_{sid_clean}")
                ):
                    return True
            return False

        def _unit_key_for(root_p: Path, mode_tag: str, fpath: Path) -> str:
            if mode_tag == "conv_dir":
                try:
                    rel = fpath.relative_to(root_p)
                    if len(rel.parts) >= 2:
                        return str(root_p / rel.parts[0])
                except ValueError:
                    pass
            return str(fpath)

        def _matches_turn_affiliation(unit_key: str, fpath: Path) -> bool:
            f_key = str(fpath)
            if f_key in aff_files:
                return True
            unit_in_aff = unit_key in aff_set
            unit_name = Path(unit_key).name
            name_matched = bool(
                _name_has_full_sid(fpath.name)
                or _name_has_full_sid(unit_name)
                or (
                    pid_token_re is not None
                    and (pid_token_re.search(fpath.name) or pid_token_re.search(unit_name))
                )
            )
            has_compound_candidate = bool(len(swm_clean) >= 4 and len(mem_clean) >= 1)
            if not unit_in_aff and not name_matched and not exact_needles and sid_text_re is None and not has_compound_candidate:
                return False
            try:
                cur_sz = int(fpath.stat().st_size)
            except OSError:
                return False
            prev_checked_sz = unmatched_sizes.get(f_key, -1)
            if cur_sz == prev_checked_sz:
                return False
            # 1) 首次固定任何文件（含已固定目录下的新文件或文件名命中完整 ID/PID 的候选）前，一律先执行结构化属主与完整 session_id 冲突排除！
            has_conflict, checked_sz, txt = _inspect_file_owner_conflict(fpath)
            if has_conflict:
                if checked_sz > 0:
                    unmatched_sizes[f_key] = checked_sz
                return False
            if checked_sz <= 0 or not txt.strip():
                return False
            if unit_in_aff or name_matched:
                aff_set.add(unit_key)
                aff_files.add(f_key)
                unmatched_sizes.pop(f_key, None)
                return True
            # 2) 正向归属仅认完整边界凭证或结构化成员属主字段（严禁把正文点名 `@alpha` 或 ID 前缀当作日志属主！）
            matched_content = any(ndl in txt for ndl in exact_needles) or (
                sid_text_re is not None and bool(sid_text_re.search(txt))
            )
            if not matched_content and has_compound_candidate and swm_clean in txt:
                if (
                    f"MATRIX_SWARM_MEMBER={mem_clean}" in txt
                    or f'"member":"{mem_clean}"' in txt
                    or f'"member": "{mem_clean}"' in txt
                    or f'"member_name":"{mem_clean}"' in txt
                    or f'"member_name": "{mem_clean}"' in txt
                    or bool(re.search(rf"(?:^|[\s,;(\[{{])(?:member|member_name)={re.escape(mem_clean)}(?:$|[\s,;)\]}}])", txt))
                ):
                    matched_content = True
            if matched_content:
                aff_set.add(unit_key)
                aff_files.add(f_key)
                unmatched_sizes.pop(f_key, None)
                return True
            unmatched_sizes[f_key] = cur_sz
            return False

        for root_p, depth, n_sub, mode_tag in cls._default_shared_cli_roots(family, env):
            files_sorted = cls._scan_dir_files_sorted(root_p, max_depth=depth, newest_subdirs=n_sub)
            inspected_candidates = 0
            for mt_f, fp in files_sorted:
                f_str = str(fp)
                pre_mt = pre_map.get(f_str, 0.0)
                if mt_f <= pre_mt + 1e-6 or (floor_wall > 0.0 and mt_f < floor_wall):
                    continue
                if f_str in aff_files:
                    if mt_f > max_mt:
                        max_mt = mt_f
                    continue
                if inspected_candidates >= 32:
                    break
                inspected_candidates += 1
                u_key = _unit_key_for(root_p, mode_tag, fp)
                if _matches_turn_affiliation(u_key, fp) and mt_f > max_mt:
                    max_mt = mt_f

        # 仅当工作目录为本成员独占隔离 Worktree 时才纳入文件修改采样，防止共享 inherit 仓无关改动为静默进程误续命
        if cwd and cwd_is_dedicated_worktree:
            for mt_w, wp in cls._scan_dir_files_sorted(Path(cwd), max_depth=3, newest_subdirs=8):
                pre_w_mt = pre_map.get(str(wp), 0.0)
                if mt_w > pre_w_mt + 1e-6 and (floor_wall <= 0.0 or mt_w >= floor_wall):
                    if mt_w > max_mt:
                        max_mt = mt_w
                    break
        return max_mt

    @staticmethod
    def _buffered_popen_output_len(popen_proc: Any) -> int:
        total = 0
        f2o = getattr(popen_proc, "_fileobj2output", None)
        if isinstance(f2o, dict):
            for chunks in f2o.values():
                if isinstance(chunks, list):
                    total += sum(len(c) for c in chunks if c)
        for win_attr in ("_stdout_buff", "_stderr_buff"):
            w_buf = getattr(popen_proc, win_attr, None)
            if isinstance(w_buf, list):
                total += sum(len(c) for c in w_buf if c)
        return total

    @classmethod
    def run_turn(
        cls,
        *,
        swarm_id: str,
        member_name: str,
        provider_model: str,
        cwd: str,
        prompt: str,
        session_id: Optional[str] = None,
        role: str = "author",
        reasoning_effort: Optional[str] = None,
        timeout_sec: Optional[float] = None,
        idle_timeout_sec: Optional[float] = None,
        scratch_readonly: bool = False,
        ephemeral: Optional[bool] = None,
        launch_lock: Optional[Any] = None,
        pre_launch_check: Optional[Any] = None,
        on_popen: Optional[Any] = None,
        on_popen_exit: Optional[Any] = None,
        activity_watch_paths: Optional[Sequence[str]] = None,
        activity_poll_interval_sec: float = 5.0,
        cwd_is_dedicated_worktree: bool = False,
    ) -> Dict[str, Any]:
        if timeout_sec is None and idle_timeout_sec is None:
            eff_wall_timeout, eff_idle_timeout = resolve_worker_turn_timeouts(
                provider_model,
                reasoning_effort=reasoning_effort,
                base_env=os.environ,
            )
        elif timeout_sec is not None and idle_timeout_sec is None:
            eff_wall_timeout = float(timeout_sec)
            eff_idle_timeout = float(timeout_sec)
        elif timeout_sec is None and idle_timeout_sec is not None:
            auto_wall, _auto_idle = resolve_worker_turn_timeouts(
                provider_model,
                reasoning_effort=reasoning_effort,
                base_env=os.environ,
            )
            eff_idle_timeout = float(idle_timeout_sec)
            eff_wall_timeout = max(auto_wall, eff_idle_timeout)
        else:
            eff_wall_timeout = float(timeout_sec)  # type: ignore[arg-type]
            eff_idle_timeout = min(float(idle_timeout_sec), eff_wall_timeout)  # type: ignore[arg-type]

        eff_ephemeral = (
            bool(ephemeral)
            if ephemeral is not None
            else (
                not session_id
                and str(os.environ.get("MATRIX_SWARM_CODEX_EPHEMERAL") or "").strip().lower() in ("1", "true", "yes", "on")
            )
        )
        cmd, family = cls.build_cli_command(
            provider_model,
            prompt,
            session_id=session_id,
            role=role,
            reasoning_effort=reasoning_effort,
            scratch_readonly=scratch_readonly,
            ephemeral=eff_ephemeral,
        )
        env = discover_agy_cli_env(os.environ) if family == "gemini" else discover_local_proxy_env(os.environ)
        if family == "codex" and is_swarm_codex_home_isolation_enabled(env):
            try:
                iso_codex_home = ensure_swarm_codex_home(
                    base_env=env,
                    trusted_paths=[cwd, str(get_scratch_root())],
                )
                if iso_codex_home:
                    env["CODEX_HOME"] = iso_codex_home
            except Exception as exc_ch:
                logger.warning("Failed to prepare isolated CODEX_HOME for CLI turn: %s", exc_ch)
        env["MATRIX_SWARM_ID"] = swarm_id
        env["MATRIX_SWARM_MEMBER"] = member_name
        env["MATRIX_SWARM_ROLE"] = role
        env["MATRIX_SWARM_MANAGED_WORKER"] = "1"
        clean_cli_env = strip_internal_matrix_env(env)

        use_real_popen = (
            launch_lock is not None
            and getattr(subprocess.run, "__module__", "") == "subprocess"
        )
        try:
            if use_real_popen:
                pre_launch_mtimes: Dict[str, float] = {}
                if activity_watch_paths is None:
                    for root_p, depth, n_sub, _mtag in cls._default_shared_cli_roots(family, clean_cli_env):
                        for mt_0, fp_0 in cls._scan_dir_files_sorted(root_p, max_depth=depth, newest_subdirs=n_sub)[:128]:
                            pre_launch_mtimes[str(fp_0)] = mt_0
                    if cwd and cwd_is_dedicated_worktree:
                        for mt_w0, wp_0 in cls._scan_dir_files_sorted(Path(cwd), max_depth=3, newest_subdirs=8)[:128]:
                            pre_launch_mtimes[str(wp_0)] = mt_w0
                    baseline_mtime = 0.0
                else:
                    baseline_mtime = cls._probe_cli_activity_mtime(
                        family,
                        cwd,
                        clean_cli_env,
                        extra_paths=activity_watch_paths,
                    )
                launch_wall_ts = time.time()
                with launch_lock:
                    if callable(pre_launch_check):
                        pre_launch_check()
                    popen_proc = subprocess.Popen(
                        cmd,
                        cwd=cwd,
                        env=clean_cli_env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    if callable(on_popen):
                        on_popen(popen_proc)
                try:
                    is_stdlib_popen = getattr(type(popen_proc), "__module__", "") == "subprocess"
                    if not is_stdlib_popen:
                        p_out, p_err = popen_proc.communicate(timeout=eff_wall_timeout)
                    else:
                        start_mono = time.monotonic()
                        wall_deadline = start_mono + eff_wall_timeout
                        last_activity_mono = start_mono
                        prev_buf_len = 0
                        highest_mtime = baseline_mtime
                        affiliated_units: Set[str] = set()
                        affiliated_files: Set[str] = set()
                        checked_unmatched_sizes: Dict[str, int] = {}
                        child_pid_val = getattr(popen_proc, "pid", None)
                        poll_quantum = max(0.02, float(activity_poll_interval_sec))
                        while True:
                            now_mono = time.monotonic()
                            rem_wall = wall_deadline - now_mono
                            rem_idle = (last_activity_mono + eff_idle_timeout) - now_mono
                            if rem_wall <= 0.0:
                                raise subprocess.TimeoutExpired(cmd, eff_wall_timeout)
                            if rem_idle <= 0.0:
                                raise subprocess.TimeoutExpired(cmd, eff_idle_timeout)
                            slice_wait = min(rem_wall, rem_idle, poll_quantum)
                            try:
                                p_out, p_err = popen_proc.communicate(timeout=slice_wait)
                                break
                            except subprocess.TimeoutExpired:
                                cur_buf_len = cls._buffered_popen_output_len(popen_proc)
                                saw_progress = False
                                if cur_buf_len > prev_buf_len:
                                    prev_buf_len = cur_buf_len
                                    saw_progress = True
                                cur_mt = cls._probe_cli_activity_mtime(
                                    family,
                                    cwd,
                                    clean_cli_env,
                                    extra_paths=activity_watch_paths,
                                    session_id=session_id,
                                    swarm_id=swarm_id,
                                    member_name=member_name,
                                    prompt=prompt,
                                    child_pid=child_pid_val if isinstance(child_pid_val, int) else None,
                                    cwd_is_dedicated_worktree=cwd_is_dedicated_worktree,
                                    pre_launch_mtimes=pre_launch_mtimes,
                                    launch_wall_time=launch_wall_ts,
                                    affiliated_units=affiliated_units,
                                    affiliated_files=affiliated_files,
                                    checked_unmatched_sizes=checked_unmatched_sizes,
                                )
                                if cur_mt > highest_mtime + 1e-6:
                                    highest_mtime = cur_mt
                                    saw_progress = True
                                if saw_progress:
                                    last_activity_mono = time.monotonic()
                except subprocess.TimeoutExpired:
                    try:
                        popen_proc.terminate()
                    except Exception:
                        pass
                    try:
                        if popen_proc.poll() is None:
                            popen_proc.kill()
                        if popen_proc.poll() is None:
                            popen_proc.communicate(timeout=2.0)
                    except Exception:
                        pass
                    raise
                finally:
                    proc_confirmed_done = False
                    try:
                        proc_confirmed_done = popen_proc.poll() is not None
                    except Exception:
                        proc_confirmed_done = False
                    if proc_confirmed_done and callable(on_popen_exit):
                        try:
                            on_popen_exit(popen_proc)
                        except Exception:
                            pass
                proc_returncode = popen_proc.returncode
                stdout = (p_out or "").strip()
                stderr = (p_err or "").strip()
            else:
                if launch_lock is not None:
                    with launch_lock:
                        if callable(pre_launch_check):
                            pre_launch_check()
                elif callable(pre_launch_check):
                    pre_launch_check()
                proc = subprocess.run(
                    cmd,
                    cwd=cwd,
                    env=clean_cli_env,
                    capture_output=True,
                    text=True,
                    timeout=eff_wall_timeout,
                )
                proc_returncode = proc.returncode
                stdout = (proc.stdout or "").strip()
                stderr = (proc.stderr or "").strip()
        except subprocess.TimeoutExpired:
            _kind, safe_msg = classify_safe_worker_error(
                driver="CLI",
                family=family,
                timed_out=True,
            )
            raise SafeWorkerError(safe_msg, is_quota=False) from None
        combined = f"{stdout}\n{stderr}".strip()

        discovered_sid = session_id or ""
        summary_text = ""
        log_lines: List[str] = []

        # 兼容单段完整 JSON 输出（agy / claude --output-format json）与逐行 NDJSON 输出（codex exec --json）
        parsed_whole = False
        if stdout.startswith("{"):
            try:
                whole_obj = json.loads(stdout)
                if isinstance(whole_obj, dict):
                    parsed_whole = True
                    sid_cand, text_cand = cls._extract_json_event_fields(whole_obj)
                    if sid_cand:
                        discovered_sid = sid_cand
                    if text_cand:
                        summary_text = text_cand
                    log_lines.append(summary_text[:300] if summary_text else stdout[:300])
            except ValueError:
                parsed_whole = False

        if not parsed_whole:
            for line in stdout.splitlines():
                line_s = line.strip()
                if not line_s:
                    continue
                try:
                    obj = json.loads(line_s)
                    if isinstance(obj, dict):
                        sid_cand, text_cand = cls._extract_json_event_fields(obj)
                        if sid_cand:
                            discovered_sid = sid_cand
                        if text_cand:
                            summary_text = text_cand
                        log_lines.append(line_s[:300])
                        continue
                except ValueError:
                    pass
                log_lines.append(line_s[:300])

        if not summary_text and stdout:
            summary_text = stdout[-1200:]

        return {
            "returncode": proc_returncode,
            "family": family,
            "driver_session_id": discovered_sid or None,
            "summary": summary_text,
            "raw_output": combined,
            "quota_exhausted": detect_quota_exhaustion(combined),
            "log_tail": (log_lines + stderr.splitlines())[-MAX_LOG_LINES:],
        }


# ==================== 守护进程主调度器 ====================


def probe_paseo_daemon_ready(paseo_bin: str, paseo_env: Mapping[str, str], timeout_sec: float = 2.5) -> bool:
    """探测本机 Paseo 守护进程是否真实在线就绪（而非仅残留 CLI 二进制）。"""
    if not paseo_bin or not Path(paseo_bin).is_file():
        return False
    try:
        proc = subprocess.run(
            [paseo_bin, "ls", "--json"],
            env=strip_internal_matrix_env(dict(paseo_env)),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _parse_smi_float(raw: str) -> Optional[float]:
    cleaned = (raw or "").strip()
    if not cleaned or cleaned.lower() in ("n/a", "[n/a]", "[not supported]", "unknown"):
        return None
    try:
        return round(float(cleaned), 2)
    except ValueError:
        return None


def probe_nvidia_gpus(timeout_sec: float = 3.0) -> List[Dict[str, Any]]:
    """轻量采集本机 NVIDIA GPU 显存/利用率/温功耗，无 nvidia-smi 时静默返回空列表不报错。"""
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return []
    gpus: List[Dict[str, Any]] = []
    for raw_line in proc.stdout.splitlines():
        parts = [p.strip() for p in raw_line.split(",")]
        if len(parts) < 5:
            continue
        try:
            idx = int(parts[0])
        except ValueError:
            continue
        name = parts[1] or f"GPU {idx}"
        util = _parse_smi_float(parts[2])
        mem_used = _parse_smi_float(parts[3])
        mem_total = _parse_smi_float(parts[4])
        temp_c = _parse_smi_float(parts[5]) if len(parts) > 5 else None
        power_w = _parse_smi_float(parts[6]) if len(parts) > 6 else None
        gpus.append(
            {
                "index": idx,
                "vendor": "nvidia",
                "name": name,
                "util_pct": util if util is not None else 0.0,
                "mem_used_mb": mem_used if mem_used is not None else 0.0,
                "mem_total_mb": mem_total if mem_total is not None else 0.0,
                "temp_c": temp_c,
                "power_w": power_w,
            }
        )
    return gpus


def collect_lightweight_metrics_payload(agent_version: str = "0.1.0") -> Dict[str, Any]:
    """零第三方依赖采集本机基础 CPU/内存/GPU 心跳负载，供 /ingest/v1/metrics 上报与 matrix-lease 显存防撞使用。"""
    now = int(time.time())
    plat = sys.platform.lower()
    os_name = "macos" if plat == "darwin" else ("windows" if plat.startswith("win") else "linux")
    mach = (platform.machine() or "").lower()
    arch = "arm64" if ("arm" in mach or "aarch64" in mach) else "x86_64"
    cores = max(1, int(os.cpu_count() or 1))
    load_1 = load_5 = load_15 = 0.0
    if hasattr(os, "getloadavg"):
        try:
            load_1, load_5, load_15 = [round(float(x), 2) for x in os.getloadavg()]
        except OSError:
            pass
    cpu_pct = round(min(100.0, (load_1 / float(cores)) * 100.0), 1)
    mem_total = mem_used = mem_cached = 0
    if os_name == "linux" and Path("/proc/meminfo").is_file():
        try:
            info: Dict[str, int] = {}
            for ln in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                if ":" not in ln:
                    continue
                k, rest = ln.split(":", 1)
                toks = rest.strip().split()
                if toks and toks[0].isdigit():
                    info[k.strip()] = int(toks[0]) * 1024
            mem_total = info.get("MemTotal", 0)
            avail = info.get("MemAvailable", info.get("MemFree", 0))
            mem_used = max(0, mem_total - avail)
            mem_cached = info.get("Cached", 0)
        except OSError:
            pass
    mem_pct = round((mem_used / mem_total) * 100.0, 1) if mem_total > 0 else 0.0
    return {
        "agent_version": agent_version,
        "timestamp": now,
        "host": {
            "hostname": socket.gethostname() or "localhost",
            "os": os_name,
            "os_version": platform.release() or "",
            "arch": arch,
            "cpu_cores_logical": cores,
        },
        "cpu": {"usage_pct": cpu_pct, "load_1": load_1, "load_5": load_5, "load_15": load_15},
        "memory": {
            "total_bytes": mem_total,
            "used_bytes": mem_used,
            "cached_bytes": mem_cached,
            "usage_pct": mem_pct,
        },
        "gpus": probe_nvidia_gpus(),
    }


class MatrixSwarmDaemon:
    """长轮询消费 Hub swarm_tasks，管理本机活跃 Worker 心跳、GPU 显存上报、租约续期与产物同步。"""

    def __init__(self, client: MatrixSwarmClient) -> None:
        self.client = client
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        # key: (swarm_id, member_name) -> tracking metadata (including current task_id)
        self._active_workers: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._active_tasks_by_id: Dict[str, Dict[str, Any]] = {}
        self._last_catalog_sync = -1e9
        self._last_quota_sync = -1e9
        self._last_metrics_sync = -1e9
        self._metrics_interval_sec = 15.0
        self._quota_sync_busy = False
        self._paseo_ready_cache: Optional[Tuple[float, bool]] = None
        self._paseo_ready_override: Optional[bool] = None

        paseo_bin, paseo_env = discover_paseo_env()
        self.paseo_driver = PaseoWorkerDriver(paseo_bin, paseo_env) if paseo_bin else None

    def is_paseo_ready(self, *, force_probe: bool = False) -> bool:
        """检查本机 Paseo 守护是否在线就绪，供 driver='auto' 决策使用。"""
        if self.paseo_driver is None:
            return False
        if self._paseo_ready_override is not None:
            return bool(self._paseo_ready_override)
        if not isinstance(self.paseo_driver, PaseoWorkerDriver):
            return True
        now = time.monotonic()
        if not force_probe and self._paseo_ready_cache is not None:
            cached_ts, cached_val = self._paseo_ready_cache
            if (now - cached_ts) < 60.0:
                return cached_val
        ready = probe_paseo_daemon_ready(self.paseo_driver.paseo_bin, self.paseo_driver.paseo_env)
        self._paseo_ready_cache = (now, ready)
        return ready

    def resolve_effective_driver(
        self,
        requested_driver: Optional[str],
        *,
        force_probe: bool = True,
    ) -> Tuple[str, bool]:
        """将 requested_driver ('auto' | 'cli' | 'paseo' | ...) 解析为 (eff_driver_name, use_paseo)。

        执行 `driver="auto"` 时实时复核 `probe_paseo_daemon_ready()`，不可用时无缝回退 `DirectCliWorkerDriver`。
        """
        req = str(requested_driver or "auto").strip().lower() or "auto"
        if req == "cli":
            return ("cli", False)
        if req == "paseo":
            use_p = self.paseo_driver is not None
            return ("paseo" if use_p else "cli", use_p)
        if req == "auto":
            use_p = self.is_paseo_ready(force_probe=force_probe)
            return ("paseo" if use_p else "cli", use_p)
        return ("cli", False)

    def report_host_metrics_once(self) -> bool:
        """采集本机轻量主机与 NVIDIA GPU 显存心跳并上报 Hub `/ingest/v1/metrics`。"""
        try:
            payload = collect_lightweight_metrics_payload(agent_version="0.1.0")
            self.client.request("POST", "/ingest/v1/metrics", payload=payload, timeout=5.0)
            self._last_metrics_sync = time.monotonic()
            return True
        except Exception as exc:
            logger.debug("Lightweight metrics heartbeat skipped/failed: %s", exc)
            return False

    def _trigger_quota_sync_async(self, force_refresh_paseo: bool = False) -> None:
        with self._lock:
            if self._quota_sync_busy:
                return
            self._quota_sync_busy = True

        def _worker() -> None:
            try:
                q_items = probe_local_quotas(
                    self.client.node_id,
                    include_ai_hub=True,
                    force_refresh_paseo=force_refresh_paseo,
                )
                if q_items:
                    self.client.sync_quotas(
                        q_items,
                        source="daemon_refresh" if force_refresh_paseo else "daemon_periodic",
                    )
            except Exception as exc:
                logger.debug("Background quota sync skipped/failed: %s", exc)
            finally:
                with self._lock:
                    self._quota_sync_busy = False

        threading.Thread(target=_worker, name="swarmd-quota-sync", daemon=True).start()

    def _auto_relay_if_silent(
        self,
        swarm_id: str,
        member_name: str,
        pre_seq: int,
        summary_text: str,
        *,
        task_id: str = "",
        task_seq: int = 0,
    ) -> None:
        """兜底回板：若 Worker 本轮产出了最终答复但未调用 post_message，自动将其最终结论代发上黑板（发帖瞬间与控制任务串行验代并由 Hub 事务校验 task_id）。"""
        clean = (summary_text or "").strip()
        if not clean:
            return
        try:
            board = self.client.read_board(swarm_id, since=pre_seq, channel="*")
            recent_msgs = board.get("messages") or []
            if any(str(m.get("author")) == member_name for m in recent_msgs):
                return
            prefix = "" if clean.startswith(("[checkpoint]", "[done]", "@coordinator")) else "[checkpoint] @coordinator "
            with self._get_member_exec_lock(swarm_id, member_name):
                if task_id:
                    self._verify_exec_task_still_active(
                        task_id,
                        swarm_id,
                        member_name,
                        task_seq=task_seq,
                    )
                try:
                    self.client.post_message(
                        swarm_id,
                        text=f"{prefix}{clean[:4000]}",
                        author=member_name,
                        channel="main",
                        task_id=task_id or None,
                    )
                except TypeError:
                    self.client.post_message(
                        swarm_id,
                        text=f"{prefix}{clean[:4000]}",
                        author=member_name,
                        channel="main",
                    )
        except SafeWorkerError:
            raise
        except SwarmApiError as exc:
            if exc.status_code == 409:
                raise SafeWorkerError(f"Auto-relay rejected as superseded (task={task_id})", is_quota=False) from None
            logger.debug("Auto-relay summary skipped for @%s: %s", member_name, exc)
        except Exception as exc:
            logger.debug("Auto-relay summary skipped for @%s: %s", member_name, exc)

    def stop(self) -> None:
        self._stop_event.set()

    def _ensure_task_maps(self) -> Dict[str, Dict[str, Any]]:
        by_tid = getattr(self, "_active_tasks_by_id", None)
        if not isinstance(by_tid, dict):
            by_tid = {}
            self._active_tasks_by_id = by_tid
        return by_tid

    def _get_member_exec_lock(self, swarm_id: str, member_name: str) -> threading.RLock:
        with self._lock:
            locks = getattr(self, "_member_exec_locks", None)
            if not isinstance(locks, dict):
                locks = {}
                self._member_exec_locks = locks
            key = (swarm_id, member_name)
            lk = locks.get(key)
            if lk is None:
                lk = threading.RLock()
                locks[key] = lk
            return lk

    def _note_member_task_seq(self, swarm_id: str, member_name: str, task_seq: int) -> None:
        if task_seq <= 0:
            return
        with self._lock:
            seq_map = getattr(self, "_member_max_seq", None)
            if not isinstance(seq_map, dict):
                seq_map = {}
                self._member_max_seq = seq_map
            key = (swarm_id, member_name)
            if task_seq > int(seq_map.get(key) or 0):
                seq_map[key] = task_seq

    def _register_active(
        self,
        swarm_id: str,
        member_name: str,
        meta: Dict[str, Any],
        *,
        task_id: str = "",
        task_seq: int = 0,
    ) -> None:
        clean_tid = str(task_id or "").strip()
        entry = {
            **dict(meta),
            "swarm_id": swarm_id,
            "member_name": member_name,
            "task_seq": int(task_seq or 0),
        }
        if clean_tid:
            entry["task_id"] = clean_tid
        map_key = clean_tid or f"_legacy:{swarm_id}:{member_name}"
        with self._lock:
            by_tid = self._ensure_task_maps()
            reg_counter = int(getattr(self, "_active_reg_order", 0)) + 1
            self._active_reg_order = reg_counter
            entry["_reg_order"] = reg_counter
            by_tid[map_key] = entry
            # 维护 _active_workers 兼容视图：当存在多任务并存或倒序注册时，优先指向 task_seq 更高（相同时更新注册）的在途任务
            peers = [
                v for v in by_tid.values()
                if v.get("swarm_id") == swarm_id and v.get("member_name") == member_name
            ]
            if peers:
                best = max(peers, key=lambda item: (int(item.get("task_seq") or 0), int(item.get("_reg_order") or 0)))
                self._active_workers[(swarm_id, member_name)] = dict(best)

    def _unregister_active(
        self,
        swarm_id: str,
        member_name: str,
        *,
        task_id: Optional[str] = None,
    ) -> None:
        clean_tid = str(task_id or "").strip() if task_id is not None else None
        with self._lock:
            by_tid = self._ensure_task_maps()
            if clean_tid:
                by_tid.pop(clean_tid, None)
            elif task_id is None:
                by_tid.pop(f"_legacy:{swarm_id}:{member_name}", None)
            remaining = [
                v for v in by_tid.values()
                if v.get("swarm_id") == swarm_id and v.get("member_name") == member_name
            ]
            if remaining:
                best = max(remaining, key=lambda item: (int(item.get("task_seq") or 0), int(item.get("_reg_order") or 0)))
                self._active_workers[(swarm_id, member_name)] = dict(best)
            else:
                cur = self._active_workers.get((swarm_id, member_name))
                if cur is None:
                    return
                if clean_tid and cur.get("task_id") and str(cur.get("task_id")) != clean_tid:
                    return
                self._active_workers.pop((swarm_id, member_name), None)

    def _snapshot_active_members(self) -> List[Dict[str, str]]:
        with self._lock:
            by_tid = getattr(self, "_active_tasks_by_id", None)
            out: List[Dict[str, str]] = []
            covered_legacy: set[Tuple[str, str]] = set()
            if isinstance(by_tid, dict) and by_tid:
                for entry in by_tid.values():
                    if not isinstance(entry, dict):
                        continue
                    sid = str(entry.get("swarm_id") or "").strip()
                    mname = str(entry.get("member_name") or "").strip()
                    if not sid or not mname:
                        continue
                    item: Dict[str, str] = {"swarm_id": sid, "member_name": mname}
                    tid_v = str(entry.get("task_id") or "").strip()
                    if tid_v:
                        item["task_id"] = tid_v
                    out.append(item)
                    covered_legacy.add((sid, mname))
            for (sid, mname), meta in self._active_workers.items():
                if (sid, mname) in covered_legacy:
                    continue
                item2: Dict[str, str] = {"swarm_id": sid, "member_name": mname}
                tid_v2 = str((meta or {}).get("task_id") or "").strip() if isinstance(meta, dict) else ""
                if tid_v2:
                    item2["task_id"] = tid_v2
                out.append(item2)
            return out

    def _verify_control_task_ownership(
        self,
        task_id: str,
        swarm_id: str,
        member_name: str,
        *,
        action: str,
        task_seq: int = 0,
    ) -> bool:
        """在执行 stop/kill 驱动副作用与清理前，串行核验任务是否仍为当前席位有效代际。"""
        with self._lock:
            seq_map = getattr(self, "_member_max_seq", None)
            if isinstance(seq_map, dict) and task_seq > 0:
                if task_seq < int(seq_map.get((swarm_id, member_name)) or 0):
                    return False
            by_tid = getattr(self, "_active_tasks_by_id", None)
            if isinstance(by_tid, dict):
                for entry in by_tid.values():
                    if (
                        isinstance(entry, dict)
                        and entry.get("swarm_id") == swarm_id
                        and entry.get("member_name") == member_name
                        and str(entry.get("task_id") or "") not in ("", task_id)
                    ):
                        e_seq = int(entry.get("task_seq") or 0)
                        if task_seq > 0 and e_seq > task_seq:
                            return False
                        if task_seq == 0:
                            return False

        check_state = "stopping" if action == "stop_worker" else "killing"
        verified_by_progress = False
        if hasattr(self.client, "report_task_progress"):
            try:
                prog_res = self.client.report_task_progress(task_id, state=check_state)
                if isinstance(prog_res, dict) and prog_res.get("ok") is True:
                    verified_by_progress = True
            except SwarmApiError as exc:
                if exc.status_code in (409, 404, 403):
                    return False
                raise

        if not verified_by_progress and hasattr(self.client, "get_swarm"):
            try:
                sw = self.client.get_swarm(swarm_id, compact=True, member=member_name)
            except TypeError:
                try:
                    sw = self.client.get_swarm(swarm_id)
                except Exception:
                    sw = None
            except Exception:
                sw = None
            if isinstance(sw, dict) and isinstance(sw.get("members"), list):
                m_hit = next(
                    (m for m in sw["members"] if isinstance(m, dict) and str(m.get("name") or "") == member_name),
                    None,
                )
                if m_hit is not None:
                    act_tid = m_hit.get("active_task_id")
                    m_ep = int(m_hit.get("task_epoch") or 0)
                    m_st = str(m_hit.get("state") or "")
                    if act_tid is not None and str(act_tid) != task_id:
                        return False
                    if task_seq > 0 and m_ep > task_seq:
                        return False
                    if action == "stop_worker" and m_st in ("working", "spawning") and str(act_tid or "") != task_id:
                        return False
        return True

    def _mark_member_tasks_superseded(self, swarm_id: str, member_name: str, *, except_task_id: str = "") -> None:
        with self._lock:
            sup = getattr(self, "_superseded_task_ids", None)
            if not isinstance(sup, set):
                sup = set()
                self._superseded_task_ids = sup
            by_tid = self._ensure_task_maps()
            stale_keys = [
                k for k, v in by_tid.items()
                if isinstance(v, dict)
                and v.get("swarm_id") == swarm_id
                and v.get("member_name") == member_name
                and str(v.get("task_id") or "") != except_task_id
            ]
            for sk in stale_keys:
                ev = by_tid.pop(sk, None)
                if isinstance(ev, dict) and ev.get("task_id"):
                    sup.add(str(ev["task_id"]))
            cur = self._active_workers.get((swarm_id, member_name))
            if isinstance(cur, dict) and str(cur.get("task_id") or "") != except_task_id:
                if cur.get("task_id"):
                    sup.add(str(cur["task_id"]))
                self._active_workers.pop((swarm_id, member_name), None)

    def _ensure_spawn_handle_maps(
        self,
    ) -> Tuple[
        Dict[Tuple[str, str], Dict[str, Any]],
        Dict[Tuple[str, str], str],
        Dict[Tuple[str, str], List[Tuple[str, Any]]],
    ]:
        handles = getattr(self, "_member_spawned_handles", None)
        if not isinstance(handles, dict):
            handles = {}
            self._member_spawned_handles = handles
        ctrl_map = getattr(self, "_member_last_control_action", None)
        if not isinstance(ctrl_map, dict):
            ctrl_map = {}
            self._member_last_control_action = ctrl_map
        cli_procs = getattr(self, "_member_cli_procs", None)
        if not isinstance(cli_procs, dict):
            cli_procs = {}
            self._member_cli_procs = cli_procs
        if not isinstance(getattr(self, "_session_lifecycle", None), dict):
            self._session_lifecycle = {}
        if not isinstance(getattr(self, "_inflight_spawns", None), dict):
            self._inflight_spawns = {}
        if not isinstance(getattr(self, "_pending_cleanup_targets", None), dict):
            self._pending_cleanup_targets = {}
        if not isinstance(getattr(self, "_cleaned_worktrees", None), set):
            self._cleaned_worktrees = set()
        if not isinstance(getattr(self, "_task_failure_meta", None), dict):
            self._task_failure_meta = {}
        if not isinstance(getattr(self, "_member_min_resumable_seq", None), dict):
            self._member_min_resumable_seq = {}
        if not isinstance(getattr(self, "_member_expected_model", None), dict):
            self._member_expected_model = {}
        return handles, ctrl_map, cli_procs

    def _cleanup_ledger_path(self) -> Path:
        custom_p = getattr(self, "_cleanup_state_path", None)
        if custom_p:
            return Path(str(custom_p))
        node_tag = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(getattr(self.client, "node_id", "") or "local"))
        hub_tag = hashlib.sha1(str(getattr(self.client, "hub_url", "") or "local").encode("utf-8", errors="ignore")).hexdigest()[:10]
        base_dir = Path(tempfile.gettempdir()) / "matrix-swarmd-state"
        if not isinstance(getattr(self, "client", None), MatrixSwarmClient):
            return base_dir / f"pending-cleanups-mock-{os.getpid()}-{node_tag}-{hub_tag}.json"
        return base_dir / f"pending-cleanups-{node_tag}-{hub_tag}.json"

    @staticmethod
    def _pending_item_dedup_key(item: Dict[str, Any]) -> Optional[Tuple[str, ...]]:
        sid_v = str(item.get("driver_session_id") or "").strip()
        drv_v = str(item.get("driver") or "paseo")
        has_rp = ("repo_root" in item) and (item.get("repo_root") is not None)
        rp_s = str(item.get("repo_root") or "").strip()
        if item.get("cwd_invalid"):
            rp_slot = "__bad__"
        elif has_rp:
            rp_slot = os.path.normpath(rp_s) if rp_s else ""
        else:
            rp_slot = "__implicit__"
        if sid_v:
            return (drv_v, sid_v, rp_slot)
        wt_v = str(item.get("worktree_path") or "").strip()
        br_v = str(item.get("branch_name") or "").strip()
        if wt_v or br_v:
            return ("__wt__", rp_slot, wt_v, br_v)
        return None

    def _get_pending_ledger_lock(self, swarm_id: str, member_name: str) -> threading.RLock:
        """返回席位级可重入账本锁，确保 add/replace/remove/prune 的完整 `读-改-写` 原子串行，绝不因并发交错覆盖丢失待清目标。"""
        with self._lock:
            lmap = getattr(self, "_pending_ledger_locks", None)
            if not isinstance(lmap, dict):
                lmap = {}
                self._pending_ledger_locks = lmap
            key = (str(swarm_id or ""), str(member_name or ""))
            lck = lmap.get(key)
            if lck is None:
                lck = threading.RLock()
                lmap[key] = lck
            return lck

    def _get_persisted_pending_list(self, swarm_id: str, member_name: str) -> List[Dict[str, Any]]:
        """合并内存与本地持久化账本中的待清理句柄与独立无 ID 工作树列表，支持更换 daemon 实例后跨进程完整恢复。"""
        with self._get_pending_ledger_lock(swarm_id, member_name):
            with self._lock:
                self._ensure_spawn_handle_maps()
                mem_raw = self._pending_cleanup_targets.get((swarm_id, member_name))
                items: List[Dict[str, Any]] = []
                if isinstance(mem_raw, list):
                    items.extend(dict(x) for x in mem_raw if isinstance(x, dict))
                elif isinstance(mem_raw, dict) and mem_raw:
                    items.append(dict(mem_raw))
                ledger_p = self._cleanup_ledger_path()
                if ledger_p.is_file():
                    try:
                        data = json.loads(ledger_p.read_text(encoding="utf-8"))
                        if isinstance(data, dict):
                            disk_list = data.get(f"{swarm_id}:{member_name}")
                            if isinstance(disk_list, list):
                                seen_keys: set[Tuple[str, ...]] = {
                                    k_ex
                                    for x in items
                                    for k_ex in (self._pending_item_dedup_key(x),)
                                    if k_ex is not None
                                }
                                for dx in disk_list:
                                    if isinstance(dx, dict):
                                        k_dx = self._pending_item_dedup_key(dx)
                                        if k_dx is not None and k_dx not in seen_keys:
                                            seen_keys.add(k_dx)
                                            items.append(dict(dx))
                    except Exception:
                        pass
                pair_slots: Dict[Tuple[str, str], set[str]] = {}
                for it_c in items:
                    k_c = self._pending_item_dedup_key(it_c)
                    if k_c is not None and len(k_c) == 3 and k_c[0] != "__wt__" and k_c[2] != "__bad__":
                        pair_slots.setdefault((k_c[0], k_c[1]), set()).add(k_c[2])
                for it_c in items:
                    k_c = self._pending_item_dedup_key(it_c)
                    if k_c is not None and len(k_c) == 3 and len(pair_slots.get((k_c[0], k_c[1]), set())) > 1:
                        it_c["repo_conflict"] = True
                return items

    def _save_persisted_pending_list(self, swarm_id: str, member_name: str, items: List[Dict[str, Any]]) -> None:
        with self._get_pending_ledger_lock(swarm_id, member_name):
            clean_items: List[Dict[str, Any]] = []
            seen_keys: set[Tuple[str, ...]] = set()
            for it in items:
                if not isinstance(it, dict):
                    continue
                k_it = self._pending_item_dedup_key(it)
                if k_it is None:
                    continue
                if k_it in seen_keys:
                    continue
                seen_keys.add(k_it)
                clean_items.append(dict(it))
            pair_slots_s: Dict[Tuple[str, str], set[str]] = {}
            for it_s in clean_items:
                k_s = self._pending_item_dedup_key(it_s)
                if k_s is not None and len(k_s) == 3 and k_s[0] != "__wt__" and k_s[2] != "__bad__":
                    pair_slots_s.setdefault((k_s[0], k_s[1]), set()).add(k_s[2])
            for it_s in clean_items:
                k_s = self._pending_item_dedup_key(it_s)
                if k_s is not None and len(k_s) == 3 and len(pair_slots_s.get((k_s[0], k_s[1]), set())) > 1:
                    it_s["repo_conflict"] = True
            with self._lock:
                self._ensure_spawn_handle_maps()
                if clean_items:
                    self._pending_cleanup_targets[(swarm_id, member_name)] = clean_items
                else:
                    self._pending_cleanup_targets.pop((swarm_id, member_name), None)
                ledger_p = self._cleanup_ledger_path()
                try:
                    ledger_p.parent.mkdir(parents=True, exist_ok=True)
                    all_data: Dict[str, Any] = {}
                    if ledger_p.is_file():
                        try:
                            loaded = json.loads(ledger_p.read_text(encoding="utf-8"))
                            if isinstance(loaded, dict):
                                all_data = loaded
                        except Exception:
                            all_data = {}
                    k_str = f"{swarm_id}:{member_name}"
                    if clean_items:
                        all_data[k_str] = clean_items
                    else:
                        all_data.pop(k_str, None)
                    tmp_p = ledger_p.with_name(f".{ledger_p.name}.tmp.{os.getpid()}.{threading.get_ident()}")
                    tmp_p.write_text(json.dumps(all_data, ensure_ascii=False), encoding="utf-8")
                    os.replace(str(tmp_p), str(ledger_p))
                except Exception:
                    pass

    def _add_persisted_pending_target(self, swarm_id: str, member_name: str, target: Dict[str, Any]) -> None:
        k_target = self._pending_item_dedup_key(target)
        if k_target is None:
            return
        with self._get_pending_ledger_lock(swarm_id, member_name):
            cur = self._get_persisted_pending_list(swarm_id, member_name)
            replaced = False
            for idx, ex in enumerate(cur):
                # 严格按完整 _pending_item_dedup_key 匹配（显式仓、显式空根 ""、缺字段 "__implicit__" 与 "__bad__" 互不提前合并覆盖）！
                if self._pending_item_dedup_key(ex) == k_target:
                    merged = dict(ex)
                    is_bad_t = bool(target.get("cwd_invalid"))
                    for mk_k, mk_v in target.items():
                        if mk_k in ("worktree_path", "branch_name") and mk_v is None and not is_bad_t:
                            continue
                        merged[mk_k] = mk_v
                    if ex.get("repo_conflict") or target.get("repo_conflict"):
                        merged["repo_conflict"] = True
                    cur[idx] = merged
                    replaced = True
                    break
            if not replaced:
                cur.append(dict(target))
            self._save_persisted_pending_list(swarm_id, member_name, cur)

    def _replace_provisional_pending_target(
        self,
        swarm_id: str,
        member_name: str,
        *,
        origin_task_id: str,
        provisional_repo_root: str,
        target: Dict[str, Any],
    ) -> None:
        """在席位级账本锁内按 (driver, sid, origin_task_id, provisional_repo_root) 精确替换本任务的临时登记项并单次原子落盘。"""
        k_target = self._pending_item_dedup_key(target)
        if k_target is None:
            return
        t_drv = str(target.get("driver") or "paseo")
        t_sid = str(target.get("driver_session_id") or "").strip()
        t_wt = str(target.get("worktree_path") or "").strip()
        t_is_bad = bool(target.get("cwd_invalid"))
        prov_rp_norm = os.path.normpath(provisional_repo_root) if provisional_repo_root else ""

        with self._get_pending_ledger_lock(swarm_id, member_name):
            cur = self._get_persisted_pending_list(swarm_id, member_name)
            filtered: List[Dict[str, Any]] = []
            for ex in cur:
                ex_drv = str(ex.get("driver") or "paseo")
                ex_sid = str(ex.get("driver_session_id") or "").strip()
                ex_rp_s = str(ex.get("repo_root") or "").strip()
                ex_rp_norm = os.path.normpath(ex_rp_s) if ex_rp_s else ""
                is_this_provisional_sid = (
                    bool(t_sid)
                    and ex_drv == t_drv
                    and ex_sid == t_sid
                    and str(ex.get("origin_task_id") or "") == origin_task_id
                    and not bool(ex.get("cwd_invalid"))
                    and (ex_rp_norm == prov_rp_norm or _paths_refer_to_same_location(ex_rp_s, provisional_repo_root))
                    and not ex.get("worktree_path")
                    and not ex.get("branch_name")
                )
                is_this_provisional_wt = (
                    bool(t_sid)
                    and not t_is_bad
                    and bool(t_wt)
                    and not ex_sid
                    and str(ex.get("origin_task_id") or "") == origin_task_id
                    and not bool(ex.get("cwd_invalid"))
                    and (ex_rp_norm == prov_rp_norm or _paths_refer_to_same_location(ex_rp_s, provisional_repo_root))
                    and str(ex.get("worktree_path") or "").strip() == t_wt
                )
                if (is_this_provisional_sid or is_this_provisional_wt) and self._pending_item_dedup_key(ex) != k_target:
                    continue
                filtered.append(ex)

            replaced = False
            for idx, ex2 in enumerate(filtered):
                if self._pending_item_dedup_key(ex2) == k_target:
                    merged = dict(ex2)
                    is_bad_t = bool(target.get("cwd_invalid"))
                    for mk_k, mk_v in target.items():
                        if mk_k in ("worktree_path", "branch_name") and mk_v is None and not is_bad_t:
                            continue
                        merged[mk_k] = mk_v
                    if ex2.get("repo_conflict") or target.get("repo_conflict"):
                        merged["repo_conflict"] = True
                    filtered[idx] = merged
                    replaced = True
                    break
            if not replaced:
                filtered.append(dict(target))
            self._save_persisted_pending_list(swarm_id, member_name, filtered)

    def _remove_persisted_pending_sid(
        self,
        swarm_id: str,
        member_name: str,
        session_id: str,
        *,
        driver: Optional[str] = None,
        preserve_uncleaned_worktrees: bool = False,
    ) -> None:
        if not session_id:
            return
        with self._get_pending_ledger_lock(swarm_id, member_name):
            cur = self._get_persisted_pending_list(swarm_id, member_name)
            kept: List[Dict[str, Any]] = []
            for x in cur:
                matched_sid = (
                    str(x.get("driver_session_id") or "") == session_id
                    and (driver is None or str(x.get("driver") or "paseo") == driver)
                )
                if not matched_sid:
                    kept.append(x)
                    continue
                if not preserve_uncleaned_worktrees:
                    continue
                # 仅在仅删除会话本身（如 cwd_invalid 删除共享 ID）而未执行异仓工作树清理时，先按 samefile/realpath 隔离主仓/scratch 的无效分支，再降级保留未清工作树！
                x_wt = str(x.get("worktree_path") or "").strip()
                x_br = str(x.get("branch_name") or "").strip()
                x_ws = str(x.get("workspace_mode") or "").strip()
                has_x_rp = "repo_root" in x and x.get("repo_root") is not None
                x_rp = str(x.get("repo_root") or "").strip() if has_x_rp else ""
                x_is_main_repo = _paths_refer_to_same_location(x_wt, x_rp)
                x_is_scratch = bool(x_wt and (is_scratch_path(x_wt) or "matrix-swarm-scratch" in x_wt))
                if (x_ws and x_ws not in ("worktree", "branch")) or x_is_main_repo or x_is_scratch:
                    x_br = ""
                if x_is_main_repo:
                    x_wt = ""
                if not bool(x.get("cwd_invalid")) and (x_wt or x_br):
                    downgraded = dict(x)
                    downgraded["driver"] = "cli"
                    downgraded["driver_session_id"] = ""
                    downgraded["worktree_path"] = x_wt or None
                    downgraded["branch_name"] = x_br or None
                    downgraded.pop("stopped", None)
                    downgraded.pop("repo_conflict", None)
                    kept.append(downgraded)
            self._save_persisted_pending_list(swarm_id, member_name, kept)

    def _set_task_failure_meta(self, task_id: str, meta: Dict[str, Any]) -> None:
        with self._lock:
            self._ensure_spawn_handle_maps()
            self._task_failure_meta[task_id] = dict(meta)

    def _pop_task_failure_meta(self, task_id: str) -> Dict[str, Any]:
        with self._lock:
            self._ensure_spawn_handle_maps()
            return dict(self._task_failure_meta.pop(task_id, None) or {})

    def _get_session_lifecycle(self, session_id: str) -> Dict[str, bool]:
        self._ensure_spawn_handle_maps()
        s_map: Dict[str, Dict[str, bool]] = self._session_lifecycle
        rec = s_map.get(session_id)
        if not isinstance(rec, dict):
            rec = {"stopped": False, "deleted": False}
            s_map[session_id] = rec
        return rec

    def _register_cli_popen(self, swarm_id: str, member_name: str, popen_obj: Any, *, task_id: str = "") -> None:
        with self._lock:
            _h, _c, cli_procs = self._ensure_spawn_handle_maps()
            cli_procs.setdefault((swarm_id, member_name), []).append((task_id, popen_obj))

    def _has_unconfirmed_cli_popen(self, swarm_id: str, member_name: str, *, task_id: str = "") -> bool:
        """检查成员（或指定任务）是否仍有未确认退出的 CLI 子进程（poll() 为 None 或状态异常未知）。"""
        with self._lock:
            _h, _c, cli_procs = self._ensure_spawn_handle_maps()
            cur = list(cli_procs.get((swarm_id, member_name), []))
        for tid, p in cur:
            if task_id and tid and tid != task_id:
                continue
            try:
                if p.poll() is None:
                    return True
            except Exception:
                return True
        return False

    def _unregister_cli_popen(self, swarm_id: str, member_name: str, *, task_id: str = "", popen_obj: Any = None) -> None:
        """仅在确认子进程 poll() 非空（已真实退出）时允许注销登记，防止超时且 kill 失败的存活进程脱离后续控制核验！"""
        with self._lock:
            _h, _c, cli_procs = self._ensure_spawn_handle_maps()
            key = (swarm_id, member_name)
            cur = cli_procs.get(key)
            if not cur:
                return
            kept: List[Tuple[str, Any]] = []
            for tid, p in cur:
                matches_req = bool((task_id and tid == task_id) or (popen_obj is not None and p is popen_obj))
                if matches_req:
                    try:
                        exited_ok = p.poll() is not None
                    except Exception:
                        exited_ok = False
                    if exited_ok:
                        continue
                kept.append((tid, p))
            if kept:
                cli_procs[key] = kept
            else:
                cli_procs.pop(key, None)

    def _terminate_member_cli_popens(
        self,
        swarm_id: str,
        member_name: str,
        *,
        confirm_exit: bool = True,
        wait_timeout_sec: float = 1.5,
    ) -> None:
        """终止成员名下活跃 CLI 子进程并限时核验真实退出；未退出进程必须保留登记并抛错阻止提前清理工作树。"""
        with self._lock:
            _h, _c, cli_procs = self._ensure_spawn_handle_maps()
            entries = list(cli_procs.get((swarm_id, member_name), []))
        if not entries:
            return
        still_alive_count = 0
        last_err_desc = ""
        for _tid, p in entries:
            try:
                if p.poll() is not None:
                    continue
            except Exception as exc_p0:
                last_err_desc = type(exc_p0).__name__
                still_alive_count += 1
                continue
            try:
                p.terminate()
            except Exception as exc_term:
                last_err_desc = type(exc_term).__name__
            if not confirm_exit:
                continue
            try:
                if p.poll() is None and hasattr(p, "wait"):
                    p.wait(timeout=min(0.8, max(0.05, wait_timeout_sec * 0.6)))
            except Exception:
                pass
            try:
                if p.poll() is None and hasattr(p, "kill"):
                    p.kill()
                    if p.poll() is None and hasattr(p, "wait"):
                        p.wait(timeout=min(0.5, max(0.05, wait_timeout_sec * 0.4)))
            except Exception as exc_kill:
                if not last_err_desc:
                    last_err_desc = type(exc_kill).__name__
            try:
                if p.poll() is None:
                    still_alive_count += 1
            except Exception:
                still_alive_count += 1

        with self._lock:
            _h2, _c2, cli_procs2 = self._ensure_spawn_handle_maps()
            cur_entries = cli_procs2.get((swarm_id, member_name), [])
            kept_live: List[Tuple[str, Any]] = []
            for tid_c, p_c in cur_entries:
                try:
                    is_live = p_c.poll() is None
                except Exception:
                    is_live = True
                if is_live:
                    kept_live.append((tid_c, p_c))
            if kept_live:
                cli_procs2[(swarm_id, member_name)] = kept_live
            else:
                cli_procs2.pop((swarm_id, member_name), None)

        if confirm_exit and still_alive_count > 0:
            suffix = f" ({last_err_desc})" if last_err_desc else ""
            raise SafeWorkerError(
                f"CLI worker process for @{member_name} still running after terminate/kill{suffix}",
                is_quota=False,
            )

    def _verify_exec_task_still_active(
        self,
        task_id: str,
        swarm_id: str,
        member_name: str,
        *,
        task_seq: int = 0,
        driver_session_id: Optional[str] = None,
        worktree_path: Optional[str] = None,
        strict_hub_seat: bool = False,
    ) -> None:
        """在真正发起驱动 spawn/wake/CLI、登记新句柄、代发回板与远端推送前复核本任务仍持有席位归属。"""
        with self._lock:
            sup = getattr(self, "_superseded_task_ids", None)
            if isinstance(sup, set) and task_id in sup:
                raise _HubOwnershipVerificationError(
                    f"Swarm task {task_id} was superseded by control action before driver launch",
                    is_quota=False,
                )
            seq_map = getattr(self, "_member_max_seq", None)
            if isinstance(seq_map, dict) and task_seq > 0:
                if task_seq < int(seq_map.get((swarm_id, member_name)) or 0):
                    raise _HubOwnershipVerificationError(
                        f"Swarm task {task_id} superseded by newer generation before driver launch",
                        is_quota=False,
                    )

        # 向 Hub 复核当前执行代际所有权（若期间已完成 stop/kill/model 切换，此处直接收到 409 并阻断副作用）
        try:
            self._report_progress(
                task_id,
                swarm_id,
                member_name,
                state="working",
                driver_session_id=driver_session_id,
                worktree_path=worktree_path,
            )
        except Exception as exc_prog:
            if strict_hub_seat:
                raise _HubOwnershipVerificationError(
                    f"Hub progress verification failed for task {task_id}: {redact_sensitive_text(str(exc_prog))[:200]}",
                    is_quota=False,
                ) from exc_prog
            raise
        if hasattr(self.client, "get_swarm"):
            try:
                if strict_hub_seat:
                    try:
                        sw = self.client.get_swarm(swarm_id, compact=True, verbose=True, member=member_name)
                    except TypeError:
                        try:
                            sw = self.client.get_swarm(swarm_id, compact=True, member=member_name)
                        except TypeError:
                            sw = self.client.get_swarm(swarm_id)
                else:
                    try:
                        sw = self.client.get_swarm(swarm_id, compact=True, member=member_name)
                    except TypeError:
                        sw = self.client.get_swarm(swarm_id)
            except Exception as exc_gs:
                if strict_hub_seat:
                    raise _HubOwnershipVerificationError(
                        f"Hub get_swarm ownership check failed for task {task_id}: {redact_sensitive_text(str(exc_gs))[:200]}",
                        is_quota=False,
                    ) from exc_gs
                sw = None
            if strict_hub_seat:
                if not isinstance(sw, dict) or not isinstance(sw.get("members"), list):
                    raise _HubOwnershipVerificationError(
                        f"Hub get_swarm returned incomplete roster for task {task_id}",
                        is_quota=False,
                    )
                m_hit_s = next(
                    (m for m in sw["members"] if isinstance(m, dict) and str(m.get("name") or "") == member_name),
                    None,
                )
                if m_hit_s is None:
                    raise _HubOwnershipVerificationError(
                        f"Member @{member_name} missing from Hub roster before launch (task={task_id})",
                        is_quota=False,
                    )
                act_tid_s = m_hit_s.get("active_task_id")
                m_st_s = str(m_hit_s.get("state") or "")
                ep_s = int(m_hit_s.get("task_epoch") or 0)
                if (
                    m_st_s in ("stopped", "killed")
                    or str(act_tid_s or "").strip() != task_id
                    or (task_seq > 0 and ep_s > task_seq)
                ):
                    raise _HubOwnershipVerificationError(
                        f"Swarm task {task_id} no longer owns member @{member_name} (state={m_st_s}, active_task_id={act_tid_s!r})",
                        is_quota=False,
                    )
            elif isinstance(sw, dict) and isinstance(sw.get("members"), list):
                m_hit = next(
                    (m for m in sw["members"] if isinstance(m, dict) and str(m.get("name") or "") == member_name),
                    None,
                )
                if m_hit is not None:
                    act_tid = m_hit.get("active_task_id")
                    m_st = str(m_hit.get("state") or "")
                    if m_st in ("stopped", "killed") or (act_tid is not None and str(act_tid) != task_id):
                        raise _HubOwnershipVerificationError(
                            f"Swarm task {task_id} no longer owns member @{member_name} (state={m_st})",
                            is_quota=False,
                        )

    def _query_hub_member_state(self, swarm_id: str, member_name: str) -> str:
        if not hasattr(self.client, "get_swarm"):
            return ""
        try:
            sw = self.client.get_swarm(swarm_id, compact=True, member=member_name)
        except TypeError:
            try:
                sw = self.client.get_swarm(swarm_id)
            except Exception:
                sw = None
        except Exception:
            sw = None
        if isinstance(sw, dict) and isinstance(sw.get("members"), list):
            m_hit = next(
                (m for m in sw["members"] if isinstance(m, dict) and str(m.get("name") or "") == member_name),
                None,
            )
            if m_hit is not None:
                return str(m_hit.get("state") or "")
        return ""

    def execute_task(self, task: Dict[str, Any]) -> None:
        task_id = str(task["task_id"])
        swarm_id = str(task["swarm_id"])
        member_name = str(task["member_name"])
        action = str(task["action"])
        task_seq = int(task.get("task_seq") or 0)
        params = dict(task.get("params")) if isinstance(task.get("params"), dict) else {}
        if task_seq > 0:
            params.setdefault("_task_seq", task_seq)
            self._note_member_task_seq(swarm_id, member_name, task_seq)
        if action in ("spawn_worker", "wake_worker", "switch_model"):
            with self._lock:
                self._ensure_spawn_handle_maps()
                if action == "switch_model" and not params.get("driver_session_id") and task_seq > 0:
                    prev_ms = int(self._member_min_resumable_seq.get((swarm_id, member_name)) or 0)
                    if task_seq > prev_ms:
                        self._member_min_resumable_seq[(swarm_id, member_name)] = task_seq
                p_pm = str(params.get("provider_model") or "").strip()
                p_fam = str(params.get("model_family") or "").strip()
                if p_pm:
                    prev_em = self._member_expected_model.get((swarm_id, member_name))
                    prev_em_seq = int(prev_em[0]) if isinstance(prev_em, tuple) and len(prev_em) == 3 else 0
                    if task_seq == 0 or task_seq >= prev_em_seq:
                        self._member_expected_model[(swarm_id, member_name)] = (task_seq, p_pm, p_fam)

        logger.info("Executing swarm task %s: action=%s swarm=%s member=@%s", task_id, action, swarm_id, member_name)
        try:
            if action == "spawn_worker":
                self._handle_spawn_or_wake(task_id, swarm_id, member_name, params, is_spawn=True)
            elif action == "wake_worker":
                self._handle_spawn_or_wake(task_id, swarm_id, member_name, params, is_spawn=False)
            elif action in ("stop_worker", "kill_worker"):
                is_kill_act = action == "kill_worker"
                inflight_wait_pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
                accepted_inflight_targets: List[Dict[str, Any]] = []
                deleted_now_sids: List[str] = []
                cleaned_cli_now_sids: List[str] = []
                cleaned_wt_keys_now: List[str] = []
                cleaned_repo_branches_now: List[str] = []
                stopped_now_sids: List[str] = []
                stopped_targets: List[Dict[str, Any]] = []
                inflight_wait_sec = float(params.get("_inflight_wait_timeout_sec") or 65.0)
                with self._lock:
                    self._ensure_spawn_handle_maps()
                    local_min_res_seq = int(self._member_min_resumable_seq.get((swarm_id, member_name)) or 0)
                    local_em = self._member_expected_model.get((swarm_id, member_name))
                min_resumable_seq = max(int(params.get("min_resumable_seq") or 0), local_min_res_seq)
                cur_req_pm = str(params.get("current_provider_model") or (local_em[1] if isinstance(local_em, tuple) else "") or "").strip()
                cur_req_fam = str(params.get("current_model_family") or (local_em[2] if isinstance(local_em, tuple) else "") or "").strip()

                def _build_inflight_target(inf_item: Dict[str, Any]) -> Dict[str, Any]:
                    is_bad = bool(inf_item.get("cwd_invalid"))
                    has_inf_rp = "repo_root" in inf_item and inf_item.get("repo_root") is not None
                    eff_inf_rp = str(inf_item.get("repo_root") or "").strip() if has_inf_rp else str(params.get("repo_root") or "")
                    return {
                        "driver": "paseo",
                        "driver_session_id": str(inf_item["session_id"]),
                        "worktree_path": None if is_bad else inf_item.get("worktree_path"),
                        "branch_name": None if is_bad else inf_item.get("branch_name"),
                        "repo_root": None if is_bad else eff_inf_rp,
                        "cwd_invalid": is_bad,
                        "task_seq": int(inf_item.get("task_seq") or 0),
                        "provider_model": str(inf_item.get("provider_model") or ""),
                        "model_family": str(inf_item.get("model_family") or ""),
                    }

                conflicted_drv_sids_local: set[Tuple[str, str]] = set()

                def _is_resumable_for_current_member(cand: Dict[str, Any]) -> bool:
                    if cand.get("cwd_invalid") or cand.get("repo_conflict") or not str(cand.get("driver_session_id") or "").strip():
                        return False
                    c_drv_chk = str(cand.get("driver") or params.get("driver") or "paseo")
                    c_sid_chk = str(cand.get("driver_session_id") or "").strip()
                    if (c_drv_chk, c_sid_chk) in conflicted_drv_sids_local:
                        return False
                    has_req_repo = "repo_root" in params and params.get("repo_root") is not None
                    if has_req_repo:
                        req_repo = str(params.get("repo_root") or "").strip()
                        req_repo_norm = os.path.normpath(req_repo) if req_repo else ""
                        has_c_repo = "repo_root" in cand and cand.get("repo_root") is not None
                        c_repo = str(cand.get("repo_root") or "").strip() if has_c_repo else req_repo
                        c_repo_norm = os.path.normpath(c_repo) if c_repo else ""
                        # 异仓旧句柄（含群无根 researcher 遇到带仓旧句柄，或 R1 遇到 R2 旧句柄）严禁选为当前成员可恢复会话，仅参与停用和清理！
                        if c_repo_norm != req_repo_norm:
                            return False
                    c_drv = str(cand.get("driver") or "")
                    req_drv = str(params.get("driver") or "paseo")
                    if c_drv and req_drv and c_drv != req_drv:
                        return False
                    c_seq = int(cand.get("task_seq") or 0)
                    if min_resumable_seq > 0 and (c_seq <= 0 or c_seq < min_resumable_seq):
                        return False
                    if task_seq > 0 and c_seq > task_seq:
                        return False
                    c_pm = str(cand.get("provider_model") or "").strip()
                    if cur_req_pm and c_pm:
                        eff_d = c_drv or req_drv
                        if eff_d == "paseo" and c_pm != cur_req_pm:
                            return False
                        if eff_d in ("cli", "agy_ls"):
                            c_fam = str(cand.get("model_family") or "").strip()
                            if cur_req_fam and c_fam and c_fam != cur_req_fam:
                                return False
                            elif (not cur_req_fam or not c_fam) and c_pm != cur_req_pm:
                                return False
                    return True

                def _filtered_pending_for_ctrl() -> List[Dict[str, Any]]:
                    return [
                        x
                        for x in self._get_persisted_pending_list(swarm_id, member_name)
                        if task_seq <= 0 or int(x.get("task_seq") or 0) <= task_seq
                    ]

                def _stash_ctrl_failure_snapshot(
                    failed_list: Optional[List[Dict[str, Any]]] = None,
                ) -> None:
                    rem_p_now = _filtered_pending_for_ctrl()
                    if not rem_p_now and accepted_inflight_targets:
                        for acc_fb in accepted_inflight_targets:
                            self._add_persisted_pending_target(swarm_id, member_name, acc_fb)
                        rem_p_now = _filtered_pending_for_ctrl()
                    if not rem_p_now and params.get("driver_session_id"):
                        p_fb = {
                            "driver": str(params.get("driver") or "paseo"),
                            "driver_session_id": str(params["driver_session_id"]),
                            "worktree_path": params.get("worktree_path"),
                            "branch_name": params.get("branch_name"),
                            "repo_root": str(params.get("repo_root") or ""),
                            "task_seq": task_seq,
                        }
                        self._add_persisted_pending_target(swarm_id, member_name, p_fb)
                        rem_p_now = _filtered_pending_for_ctrl()
                    default_ctrl_repo = str(params.get("repo_root") or "").strip()
                    default_ctrl_repo_norm = os.path.normpath(default_ctrl_repo) if default_ctrl_repo else ""
                    primary_f = (
                        failed_list[-1]
                        if failed_list
                        else (rem_p_now[-1] if rem_p_now else {})
                    )
                    is_bad_p = bool(primary_f.get("cwd_invalid"))
                    primary_drv = str(primary_f.get("driver") or "").strip() or None
                    has_pf_repo = "repo_root" in primary_f and primary_f.get("repo_root") is not None
                    pf_repo = str(primary_f.get("repo_root") or "").strip()
                    pf_repo_norm = os.path.normpath(pf_repo) if pf_repo else ""
                    pf_same_repo = (not has_pf_repo) or (pf_repo_norm == default_ctrl_repo_norm)
                    # 异仓失败目标（含显式空根 "" vs 非空默认仓）严禁放在无 repo_root 语义的回执顶层，仅通过带 repo_root 的 pending_cleanup_targets 传递！
                    top_fail_wt = None if (is_bad_p or not pf_same_repo) else primary_f.get("worktree_path")
                    top_fail_br = None if (is_bad_p or not pf_same_repo) else primary_f.get("branch_name")
                    top_fail_sid = (primary_f.get("driver_session_id") or None) if (is_bad_p or pf_same_repo) else None
                    self._set_task_failure_meta(
                        task_id,
                        {
                            "driver": primary_drv,
                            "driver_session_id": top_fail_sid,
                            "worktree_path": top_fail_wt,
                            "branch_name": top_fail_br,
                            "data": {
                                "primary_target_driver": primary_drv,
                                "primary_target_repo_root": pf_repo if has_pf_repo else None,
                                "cwd_invalid": is_bad_p,
                                "pending_cleanup_targets": rem_p_now,
                                "deleted_session_ids": list(deleted_now_sids),
                                "cleaned_cli_session_ids": list(cleaned_cli_now_sids),
                                "cleaned_worktree_keys": list(cleaned_wt_keys_now),
                                "cleaned_repo_branches": list(cleaned_repo_branches_now),
                                "stopped_session_ids": list(stopped_now_sids),
                                "cleaned_session_ids": list(deleted_now_sids),
                            },
                        },
                    )

                try:
                    with self._get_member_exec_lock(swarm_id, member_name):
                        if not self._verify_control_task_ownership(
                            task_id,
                            swarm_id,
                            member_name,
                            action=action,
                            task_seq=task_seq,
                        ):
                            logger.info("Skipping superseded %s task %s for @%s", action, task_id, member_name)
                            self._report_result(task_id, status="succeeded", message=f"Superseded {action} skipped")
                            return
                        self._mark_member_tasks_superseded(swarm_id, member_name, except_task_id=task_id)
                        # 首把短锁内先发送非阻塞终止信号唤醒阻塞中的 communicate，真正退出核验在第二把锁内完成！
                        self._terminate_member_cli_popens(swarm_id, member_name, confirm_exit=False)
                        pre_accepted_in_lock: List[Dict[str, Any]] = []
                        with self._lock:
                            _handles, ctrl_map, _cp = self._ensure_spawn_handle_maps()
                            ctrl_map[(swarm_id, member_name)] = action
                            for (_s_id, _m_nm, _sp_tid), inf_rec in list(self._inflight_spawns.items()):
                                if _s_id == swarm_id and _m_nm == member_name:
                                    sp_seq = int(inf_rec.get("task_seq") or 0)
                                    if task_seq <= 0 or sp_seq <= 0 or sp_seq < task_seq:
                                        ev_cur = inf_rec.get("event")
                                        already_done = isinstance(ev_cur, threading.Event) and ev_cur.is_set()
                                        w_slot: Dict[str, Any] = {
                                            "ctrl_task_id": task_id,
                                            "ctrl_action": action,
                                            "ctrl_seq": task_seq,
                                            "waiting": not already_done,
                                            "timed_out": False,
                                            "accepted": False,
                                        }
                                        inf_rec["requested_ctrl"] = action
                                        if already_done:
                                            if inf_rec.get("session_id"):
                                                w_slot["accepted"] = True
                                                if inf_rec.get("accepted_by_ctrl") != "kill_worker":
                                                    inf_rec["accepted_by_ctrl"] = action
                                                pre_accepted_in_lock.append(_build_inflight_target(inf_rec))
                                        else:
                                            inf_rec.setdefault("waiters", []).append(w_slot)
                                            inflight_wait_pairs.append((inf_rec, w_slot))
                        for pre_t in pre_accepted_in_lock:
                            accepted_inflight_targets.append(pre_t)
                            self._add_persisted_pending_target(swarm_id, member_name, pre_t)
                        if accepted_inflight_targets:
                            _stash_ctrl_failure_snapshot()

                    # 在锁外等待本代之前所有在途首启返回；一旦拿到句柄立即持久化待清账本，防止二次 progress 503 等异常丢失句柄！
                    any_wait_timed_out = False
                    for inf_w, w_slot in inflight_wait_pairs:
                        ev_w = inf_w.get("event")
                        if isinstance(ev_w, threading.Event):
                            ev_w.wait(timeout=inflight_wait_sec)
                        newly_acc_target: Optional[Dict[str, Any]] = None
                        with self._lock:
                            w_slot["waiting"] = False
                            ev_done = (not isinstance(ev_w, threading.Event)) or ev_w.is_set()
                            if w_slot.get("accepted") or ev_done:
                                if inf_w.get("session_id"):
                                    w_slot["accepted"] = True
                                    if inf_w.get("accepted_by_ctrl") != "kill_worker":
                                        inf_w["accepted_by_ctrl"] = action
                                    newly_acc_target = _build_inflight_target(inf_w)
                            else:
                                w_slot["timed_out"] = True
                                any_wait_timed_out = True
                        if newly_acc_target is not None:
                            accepted_inflight_targets.append(newly_acc_target)
                            self._add_persisted_pending_target(swarm_id, member_name, newly_acc_target)
                            _stash_ctrl_failure_snapshot()

                    # 重取席位锁后二次复核代际：禁止已被更高代取代的旧控制任务回退读取更高代会话句柄！
                    with self._get_member_exec_lock(swarm_id, member_name):
                        still_current_ctrl = self._verify_control_task_ownership(
                            task_id,
                            swarm_id,
                            member_name,
                            action=action,
                            task_seq=task_seq,
                        )
                        if not still_current_ctrl:
                            # 已被更高代（如第 3 代新 wake B）取代：仅清理本控制任务已明确接收的低代孤儿首启句柄，绝不触碰更高代会话 B！
                            for orphan_t in accepted_inflight_targets:
                                o_sid = str(orphan_t.get("driver_session_id") or "")
                                if not o_sid:
                                    continue
                                if not self.paseo_driver:
                                    self._add_persisted_pending_target(swarm_id, member_name, orphan_t)
                                    continue
                                try:
                                    if is_kill_act or bool(orphan_t.get("cwd_invalid")):
                                        self.paseo_driver.delete(o_sid)
                                        with self._lock:
                                            s_o = self._get_session_lifecycle(o_sid)
                                            s_o["deleted"] = True
                                            s_o["stopped"] = True
                                        self._remove_persisted_pending_sid(swarm_id, member_name, o_sid, driver="paseo")
                                    else:
                                        self.paseo_driver.stop(o_sid)
                                        with self._lock:
                                            self._get_session_lifecycle(o_sid)["stopped"] = True
                                        self._add_persisted_pending_target(
                                            swarm_id,
                                            member_name,
                                            {**orphan_t, "stopped": True},
                                        )
                                except Exception:
                                    self._add_persisted_pending_target(swarm_id, member_name, orphan_t)
                            self._report_result(task_id, status="succeeded", message=f"Superseded {action} skipped after wait")
                            return

                        # 组装所有 <= 本控制代际的目标句柄（全程统一沿用 _pending_item_dedup_key 去重，绝不跨驱动或跨不同 repo_slot 拼接）
                        target_list: List[Dict[str, Any]] = []
                        seen_target_keys: set[Tuple[str, ...]] = set()
                        seen_resolved_repos_per_pair: Dict[Tuple[str, str], set[str]] = {}
                        has_def_ctrl_rp = "repo_root" in params and params.get("repo_root") is not None
                        def_ctrl_rp_s = str(params.get("repo_root") or "").strip()
                        def_ctrl_rp_slot = (os.path.normpath(def_ctrl_rp_s) if def_ctrl_rp_s else "") if has_def_ctrl_rp else "__implicit__"

                        hub_param_pts = [pt_p for pt_p in (params.get("pending_cleanup_targets") or []) if isinstance(pt_p, dict)]
                        hub_conflicted_pairs: set[Tuple[str, str]] = {
                            (str(pt_p.get("driver") or params.get("driver") or "paseo"), str(pt_p.get("driver_session_id") or "").strip())
                            for pt_p in hub_param_pts
                            if pt_p.get("repo_conflict") and str(pt_p.get("driver_session_id") or "").strip()
                        }
                        hub_repo_brs: Dict[str, set[str]] = {}
                        hub_repo_wts: Dict[str, set[str]] = {}
                        for pt_p in hub_param_pts:
                            hp_has_rp = "repo_root" in pt_p and pt_p.get("repo_root") is not None
                            hp_rp_s = str(pt_p.get("repo_root") or "").strip() if hp_has_rp else def_ctrl_rp_s
                            hp_rp_n = os.path.normpath(hp_rp_s) if hp_rp_s else ""
                            if pt_p.get("branch_name"):
                                hub_repo_brs.setdefault(hp_rp_n, set()).add(str(pt_p["branch_name"]).strip())
                            if pt_p.get("worktree_path"):
                                hub_repo_wts.setdefault(hp_rp_n, set()).add(str(pt_p["worktree_path"]).strip())

                        ctrl_ws_mode = str(params.get("workspace_mode") or "").strip()
                        def_ctrl_rp_norm = os.path.normpath(def_ctrl_rp_s) if def_ctrl_rp_s else ""
                        verified_main_alias_wts: set[str] = set()
                        verified_main_alias_rbs: set[str] = set()

                        def _sanitize_legacy_inherit_item(item_d: Dict[str, Any], *, from_local_disk: bool = False) -> Dict[str, Any]:
                            if item_d.get("cwd_invalid"):
                                return item_d
                            d_has_rp = "repo_root" in item_d and item_d.get("repo_root") is not None
                            d_rp_s = str(item_d.get("repo_root") or "").strip() if d_has_rp else def_ctrl_rp_s
                            d_rp_n = os.path.normpath(d_rp_s) if d_rp_s else ""
                            d_wt = str(item_d.get("worktree_path") or "").strip()
                            d_br = str(item_d.get("branch_name") or "").strip()
                            it_ws = str(item_d.get("workspace_mode") or "").strip()
                            wt_is_main_repo = _paths_refer_to_same_location(d_wt, d_rp_s)
                            if wt_is_main_repo:
                                if d_wt:
                                    verified_main_alias_wts.add(d_wt)
                                if d_br:
                                    verified_main_alias_rbs.add(f"{d_rp_s}|{d_br}")
                            wt_is_scratch = bool(d_wt and (is_scratch_path(d_wt) or "matrix-swarm-scratch" in d_wt))
                            is_foreign_to_ctrl = bool(
                                d_rp_n
                                and d_rp_n != def_ctrl_rp_norm
                                and not _paths_refer_to_same_location(d_rp_s, def_ctrl_rp_s)
                            )
                            is_inherit_item = (
                                (it_ws != "" and it_ws not in ("worktree", "branch"))
                                or wt_is_main_repo
                                or wt_is_scratch
                                or (
                                    not it_ws
                                    and not is_foreign_to_ctrl
                                    and ctrl_ws_mode not in ("", "worktree", "branch")
                                    and (not d_br or d_br not in hub_repo_brs.get(d_rp_n, set()))
                                )
                            )
                            if not is_inherit_item and not wt_is_main_repo:
                                return item_d
                            out_d = dict(item_d)
                            if is_inherit_item:
                                out_d["branch_name"] = None
                            if wt_is_main_repo:
                                out_d["worktree_path"] = None
                            return out_d

                        def _push_cand_target(cand: Dict[str, Any], *, from_local_disk: bool = False) -> None:
                            c_seq = int(cand.get("task_seq") or 0)
                            if task_seq > 0 and c_seq > task_seq:
                                return
                            c_drv = str(cand.get("driver") or params.get("driver") or "paseo")
                            c_sid = str(cand.get("driver_session_id") or "").strip()
                            item_c = _sanitize_legacy_inherit_item(dict(cand), from_local_disk=from_local_disk)
                            item_c["driver"] = c_drv
                            # 若本地旧账本存在升级前旧版 stop 落盘的无 repo_conflict 标记拼接项，且 Hub 已下发该冲突二元组的核实归属，剥离本地旧账本错拼的异仓分支/路径！
                            if from_local_disk and c_sid and (c_drv, c_sid) in hub_conflicted_pairs and not item_c.get("repo_conflict"):
                                d_has_rp = "repo_root" in item_c and item_c.get("repo_root") is not None
                                d_rp_s = str(item_c.get("repo_root") or "").strip() if d_has_rp else def_ctrl_rp_s
                                d_rp_n = os.path.normpath(d_rp_s) if d_rp_s else ""
                                d_br = str(item_c.get("branch_name") or "").strip()
                                d_wt = str(item_c.get("worktree_path") or "").strip()
                                if d_br and d_br not in hub_repo_brs.get(d_rp_n, set()) and any(
                                    d_br in bset for rn, bset in hub_repo_brs.items() if rn != d_rp_n
                                ):
                                    item_c["branch_name"] = None
                                if d_wt and d_wt not in hub_repo_wts.get(d_rp_n, set()) and (
                                    any(d_wt in wset for rn, wset in hub_repo_wts.items() if rn != d_rp_n)
                                    or (bool(d_rp_n) and is_scratch_path(d_wt))
                                ):
                                    item_c["worktree_path"] = None
                            k_cand = self._pending_item_dedup_key(item_c)
                            if k_cand is None:
                                return
                            if c_sid:
                                if item_c.get("repo_conflict"):
                                    conflicted_drv_sids_local.add((c_drv, c_sid))
                                eff_slot = def_ctrl_rp_slot if k_cand[2] == "__implicit__" else k_cand[2]
                                if eff_slot != "__bad__":
                                    rp_set = seen_resolved_repos_per_pair.setdefault((c_drv, c_sid), set())
                                    rp_set.add(eff_slot)
                                    if len(rp_set) > 1:
                                        conflicted_drv_sids_local.add((c_drv, c_sid))
                            if k_cand in seen_target_keys:
                                return
                            seen_target_keys.add(k_cand)
                            target_list.append(item_c)

                        for acc_t in accepted_inflight_targets:
                            _push_cand_target(acc_t)
                        for pt_param in hub_param_pts:
                            _push_cand_target(pt_param)
                        for disk_t in self._get_persisted_pending_list(swarm_id, member_name):
                            _push_cand_target(disk_t, from_local_disk=True)
                        with self._lock:
                            handles, _ctrl_map, _cp = self._ensure_spawn_handle_maps()
                            h_rec = dict(handles.get((swarm_id, member_name)) or {})
                        if h_rec.get("driver_session_id"):
                            _push_cand_target(h_rec)
                        if params.get("driver_session_id"):
                            p_drv_str = str(params.get("driver") or "paseo")
                            p_sid_str = str(params["driver_session_id"]).strip()
                            top_p_cand: Dict[str, Any] = {
                                "driver": p_drv_str,
                                "driver_session_id": p_sid_str,
                                "worktree_path": None if params.get("cwd_invalid") else params.get("worktree_path"),
                                "branch_name": None if params.get("cwd_invalid") else params.get("branch_name"),
                                "cwd_invalid": bool(params.get("cwd_invalid")),
                                "task_seq": max(task_seq, min_resumable_seq),
                                "provider_model": cur_req_pm,
                                "model_family": cur_req_fam,
                            }
                            if not params.get("cwd_invalid") and has_def_ctrl_rp:
                                top_p_cand["repo_root"] = def_ctrl_rp_s
                            already_have_same_slot = self._pending_item_dedup_key(top_p_cand) in seen_target_keys or (
                                not top_p_cand.get("worktree_path")
                                and not top_p_cand.get("branch_name")
                                and any(
                                    len(sk) == 3 and sk[0] == p_drv_str and sk[1] == p_sid_str
                                    for sk in seen_target_keys
                                )
                            )
                            if not already_have_same_slot:
                                _push_cand_target(top_p_cand)

                        failed_targets: List[Dict[str, Any]] = []
                        first_err: Optional[BaseException] = None
                        pending_cli_sids_to_finalize: List[Tuple[str, str]] = []
                        cli_wait_sec = float(params.get("_cli_exit_wait_timeout_sec") or 1.5)
                        try:
                            self._terminate_member_cli_popens(
                                swarm_id,
                                member_name,
                                confirm_exit=True,
                                wait_timeout_sec=cli_wait_sec,
                            )
                        except BaseException as exc_cli_term:
                            first_err = exc_cli_term
                            for tgt_cli_p in target_list:
                                if str(tgt_cli_p.get("driver") or "") in ("cli", "agy_ls"):
                                    failed_targets.append(tgt_cli_p)
                                    self._add_persisted_pending_target(swarm_id, member_name, tgt_cli_p)
                            if not failed_targets and (params.get("worktree_path") or params.get("branch_name") or params.get("driver_session_id")):
                                fb_cli_t = {
                                    "driver": str(params.get("driver") or "cli"),
                                    "driver_session_id": str(params.get("driver_session_id") or ""),
                                    "worktree_path": params.get("worktree_path"),
                                    "branch_name": params.get("branch_name"),
                                    "repo_root": str(params.get("repo_root") or ""),
                                    "task_seq": 0,
                                }
                                failed_targets.append(fb_cli_t)
                                self._add_persisted_pending_target(swarm_id, member_name, fb_cli_t)

                        for tgt in target_list:
                            t_sid = str(tgt.get("driver_session_id") or "").strip()
                            t_drv = str(tgt.get("driver") or params.get("driver") or "paseo")
                            tgt_bad_cwd = bool(tgt.get("cwd_invalid"))
                            eff_delete = is_kill_act or tgt_bad_cwd
                            if t_sid and t_drv in ("cli", "agy_ls"):
                                if is_kill_act:
                                    if (t_drv, t_sid) not in pending_cli_sids_to_finalize:
                                        pending_cli_sids_to_finalize.append((t_drv, t_sid))
                                else:
                                    stopped_targets.append(tgt)
                                continue
                            if t_sid and t_drv == "paseo":
                                with self._lock:
                                    s_life_t = dict(self._get_session_lifecycle(t_sid))
                                if self.paseo_driver is None:
                                    need_drv = (
                                        (eff_delete and not s_life_t.get("deleted"))
                                        or ((not eff_delete) and not s_life_t.get("stopped") and not s_life_t.get("deleted"))
                                    )
                                    if need_drv:
                                        exc_missing = SafeWorkerError(
                                            f"Paseo driver unavailable on node for {action} (session={t_sid})",
                                            is_quota=False,
                                        )
                                        if first_err is None:
                                            first_err = exc_missing
                                        failed_targets.append(tgt)
                                        self._add_persisted_pending_target(swarm_id, member_name, tgt)
                                    continue
                                try:
                                    if eff_delete:
                                        if not s_life_t.get("deleted"):
                                            self.paseo_driver.delete(t_sid)
                                        with self._lock:
                                            handles_cur, _cm_cur, _cp_cur = self._ensure_spawn_handle_maps()
                                            s_ref_t = self._get_session_lifecycle(t_sid)
                                            s_ref_t["deleted"] = True
                                            s_ref_t["stopped"] = True
                                            cur_h = handles_cur.get((swarm_id, member_name))
                                            if isinstance(cur_h, dict) and str(cur_h.get("driver_session_id") or "") == t_sid:
                                                handles_cur.pop((swarm_id, member_name), None)
                                        if t_sid not in deleted_now_sids:
                                            deleted_now_sids.append(t_sid)
                                        self._remove_persisted_pending_sid(swarm_id, member_name, t_sid, driver="paseo")
                                    else:
                                        if not s_life_t.get("stopped") and not s_life_t.get("deleted"):
                                            self.paseo_driver.stop(t_sid)
                                        with self._lock:
                                            self._get_session_lifecycle(t_sid)["stopped"] = True
                                        if t_sid not in stopped_now_sids:
                                            stopped_now_sids.append(t_sid)
                                        stopped_targets.append(tgt)
                                        # 严格区分已停止与已删除：所有已 stop 的 Paseo 会话均保留在待清账本供后续 kill 销毁；
                                        # 本地与 Hub 的活跃恢复句柄将在下方单独按当前模型与代际严格筛选！
                                        self._add_persisted_pending_target(
                                            swarm_id,
                                            member_name,
                                            {**tgt, "stopped": True},
                                        )
                                except BaseException as exc_t:
                                    if first_err is None:
                                        first_err = exc_t
                                    failed_targets.append(tgt)
                                    self._add_persisted_pending_target(swarm_id, member_name, tgt)

                        already_cleaned_wt_keys = {str(k) for k in (params.get("cleaned_worktree_keys") or []) if k}
                        already_cleaned_repo_branches = {str(k) for k in (params.get("cleaned_repo_branches") or []) if k}
                        has_param_repo_branches = "cleaned_repo_branches" in params
                        preserve_worktree = bool(params.get("preserve_worktree"))
                        if is_kill_act and not any_wait_timed_out and first_err is None:
                            bad_sids = {str(t.get("driver_session_id") or "") for t in target_list if t.get("cwd_invalid")}
                            top_sid_is_bad = bool(params.get("cwd_invalid")) or (
                                bool(params.get("driver_session_id")) and str(params.get("driver_session_id")) in bad_sids
                            )
                            wt_candidates: List[Tuple[str, Any, Any]] = []
                            if not top_sid_is_bad and (params.get("worktree_path") or params.get("branch_name")):
                                top_san_d = _sanitize_legacy_inherit_item(
                                    {
                                        "repo_root": str(params.get("repo_root") or ""),
                                        "worktree_path": params.get("worktree_path"),
                                        "branch_name": params.get("branch_name"),
                                        "workspace_mode": ctrl_ws_mode,
                                    }
                                )
                                wt_p_str = str(top_san_d.get("worktree_path") or "").strip()
                                br_p_val = top_san_d.get("branch_name")
                                if preserve_worktree and not (wt_p_str and is_scratch_path(wt_p_str)):
                                    pass
                                elif (wt_p_str or br_p_val) and (not wt_p_str or not is_foreign_os_path(wt_p_str)):
                                    wt_candidates.append(
                                        (
                                            str(params.get("repo_root") or ""),
                                            top_san_d.get("worktree_path"),
                                            None if preserve_worktree else br_p_val,
                                        )
                                    )
                            for tgt in target_list:
                                if not tgt.get("cwd_invalid") and (tgt.get("worktree_path") or tgt.get("branch_name")):
                                    t_wt_s = str(tgt.get("worktree_path") or "").strip()
                                    if preserve_worktree and not (t_wt_s and is_scratch_path(t_wt_s)):
                                        continue
                                    has_tgt_repo = "repo_root" in tgt and tgt.get("repo_root") is not None
                                    t_orig_repo = str(tgt.get("repo_root") or "").strip() if has_tgt_repo else str(params.get("repo_root") or "").strip()
                                    wt_candidates.append(
                                        (
                                            t_orig_repo,
                                            tgt.get("worktree_path"),
                                            None if preserve_worktree else tgt.get("branch_name"),
                                        )
                                    )

                            def _is_dir_key_done(d_path: str) -> bool:
                                if not d_path:
                                    return True
                                return any(
                                    bool(k.split("|", 1)[0]) and k.split("|", 1)[0] == d_path
                                    for k in already_cleaned_wt_keys
                                )

                            def _is_repo_br_done(r_path: str, d_path: str, b_name: str) -> bool:
                                if not b_name:
                                    return True
                                if f"{r_path}|{b_name}" in already_cleaned_repo_branches:
                                    return True
                                if has_param_repo_branches or already_cleaned_repo_branches:
                                    return False
                                # 仅在无按仓集合参数且同属默认仓且带非空路径全等命中时兼容旧键，严禁跨仓后缀推定！
                                def_r = str(params.get("repo_root") or "").strip()
                                return bool(d_path and r_path == def_r and f"{d_path}|{b_name}" in already_cleaned_wt_keys)

                            # 全程保留每个候选原始 (repo_root, worktree_path) 与 (repo_root, branch_name)：
                            # - 目录若关联多个候选仓库（归属冲突），先核实实际 worktree list / .git 登记属主；
                            # - 目录仅可与【同一实际归属 repo_root】的首个待清分支合并为 1 次调用；
                            # - 所有异仓分支或同路径其余分支一律按原始 (repo_root, branch_name) 独立建计划执行 branch -D！
                            dir_candidate_repos: Dict[str, List[str]] = {}
                            ordered_dirs: List[str] = []
                            ordered_repo_branches: List[Tuple[str, str, str]] = []
                            seen_rb_pairs: set[Tuple[str, str]] = set()
                            for c_repo, c_wt, c_br in wt_candidates:
                                s_wt = str(c_wt or "").strip()
                                s_br = str(c_br or "").strip()
                                s_repo = str(c_repo or "").strip()
                                if s_wt:
                                    if s_wt not in dir_candidate_repos:
                                        dir_candidate_repos[s_wt] = []
                                        ordered_dirs.append(s_wt)
                                    if s_repo not in dir_candidate_repos[s_wt]:
                                        dir_candidate_repos[s_wt].append(s_repo)
                                if s_br and (s_repo, s_br) not in seen_rb_pairs:
                                    seen_rb_pairs.add((s_repo, s_br))
                                    ordered_repo_branches.append((s_repo, s_wt, s_br))

                            dir_owner_repo: Dict[str, str] = {
                                d_wt: GitWorktreeManager.resolve_actual_worktree_owner_repo(
                                    d_wt, dir_candidate_repos[d_wt]
                                )
                                for d_wt in ordered_dirs
                            }

                            paired_rb: set[Tuple[str, str]] = set()
                            cleanup_steps: List[Tuple[str, Optional[str], Optional[str]]] = []
                            for d_wt in ordered_dirs:
                                d_rp = dir_owner_repo[d_wt]
                                d_already = _is_dir_key_done(d_wt)
                                if d_already:
                                    continue
                                companion_br: Optional[str] = None
                                for b_rp, b_wt_hint, b_nm in ordered_repo_branches:
                                    if (b_rp, b_nm) not in paired_rb and b_rp == d_rp and b_wt_hint == d_wt and not _is_repo_br_done(b_rp, d_wt, b_nm):
                                        companion_br = b_nm
                                        paired_rb.add((b_rp, b_nm))
                                        break
                                cleanup_steps.append((d_rp, d_wt, companion_br))

                            for b_rp, b_wt_hint, b_nm in ordered_repo_branches:
                                if (b_rp, b_nm) in paired_rb:
                                    continue
                                if _is_repo_br_done(b_rp, b_wt_hint, b_nm):
                                    cleaned_repo_branches_now.append(f"{b_rp}|{b_nm}")
                                    continue
                                cleanup_steps.append((b_rp, None, b_nm))

                            for c_repo, req_wt_arg, req_br_arg in cleanup_steps:
                                step_mem_key = f"{swarm_id}:{member_name}:{req_wt_arg or ''}:{c_repo}:{req_br_arg or ''}"
                                should_clean_step = True
                                with self._lock:
                                    self._ensure_spawn_handle_maps()
                                    if step_mem_key in self._cleaned_worktrees:
                                        should_clean_step = False
                                step_prog: Dict[str, bool] = {"dir_cleaned": False, "branch_cleaned": False}
                                try:
                                    if should_clean_step:
                                        GitWorktreeManager.cleanup_worktree(
                                            c_repo,
                                            worktree_path=req_wt_arg,
                                            branch_name=req_br_arg,
                                            swarm_id=swarm_id,
                                            member_name=member_name,
                                            strict=True,
                                            progress_out=step_prog,
                                        )
                                        with self._lock:
                                            self._cleaned_worktrees.add(step_mem_key)
                                    # 严格分离目录成功证据（统一写入纯路径键，读取端兼容历史 path|branch）与按仓分支成功证据！
                                    if req_wt_arg:
                                        already_cleaned_wt_keys.add(req_wt_arg)
                                        cleaned_wt_keys_now.append(req_wt_arg)
                                    if req_br_arg:
                                        rb_k = f"{c_repo}|{req_br_arg}"
                                        already_cleaned_repo_branches.add(rb_k)
                                        cleaned_repo_branches_now.append(rb_k)
                                except BaseException as exc_wt:
                                    if first_err is None:
                                        first_err = exc_wt
                                    part_dir_ok = bool(
                                        req_wt_arg
                                        and (step_prog.get("dir_cleaned") or getattr(exc_wt, "dir_cleaned", False))
                                    )
                                    part_br_ok = bool(
                                        req_br_arg
                                        and (step_prog.get("branch_cleaned") or getattr(exc_wt, "branch_cleaned", False))
                                    )
                                    if part_dir_ok and req_wt_arg:
                                        already_cleaned_wt_keys.add(req_wt_arg)
                                        cleaned_wt_keys_now.append(req_wt_arg)
                                    if part_br_ok and req_br_arg:
                                        rb_ok_k = f"{c_repo}|{req_br_arg}"
                                        already_cleaned_repo_branches.add(rb_ok_k)
                                        cleaned_repo_branches_now.append(rb_ok_k)
                                    rem_fail_wt = None if part_dir_ok else req_wt_arg
                                    rem_fail_br = None if part_br_ok else req_br_arg
                                    if rem_fail_wt or rem_fail_br:
                                        orig_conflict_repos = [
                                            r for r in (dir_candidate_repos.get(req_wt_arg or "") or []) if r
                                        ] if (not c_repo and rem_fail_wt) else []
                                        if len(orig_conflict_repos) > 1:
                                            # 多仓目录归属尚未确认（如两仓 worktree list 均超时或均未登记）：完整保留所有原始候选仓库，严禁改写为空根！
                                            for orig_c_rp in orig_conflict_repos:
                                                wt_fail_rec = {
                                                    "driver": "cli",
                                                    "driver_session_id": "",
                                                    "worktree_path": rem_fail_wt,
                                                    "branch_name": None,
                                                    "repo_root": orig_c_rp,
                                                    "task_seq": 0,
                                                }
                                                failed_targets.append(wt_fail_rec)
                                                self._add_persisted_pending_target(swarm_id, member_name, wt_fail_rec)
                                        else:
                                            wt_fail_rec = {
                                                "driver": "cli",
                                                "driver_session_id": "",
                                                "worktree_path": rem_fail_wt,
                                                "branch_name": rem_fail_br,
                                                "repo_root": c_repo,
                                                "task_seq": 0,
                                            }
                                            failed_targets.append(wt_fail_rec)
                                            self._add_persisted_pending_target(swarm_id, member_name, wt_fail_rec)

                            if (
                                cleaned_wt_keys_now
                                or cleaned_repo_branches_now
                                or already_cleaned_wt_keys
                                or already_cleaned_repo_branches
                                or deleted_now_sids
                            ):
                                # 仅当条目的目录（按路径）与分支（按原始 repo_root + branch_name）分别确认完成时才置空或移除！
                                with self._get_pending_ledger_lock(swarm_id, member_name):
                                    kept_after_wt: List[Dict[str, Any]] = []
                                    for x in self._get_persisted_pending_list(swarm_id, member_name):
                                        x_san = _sanitize_legacy_inherit_item(dict(x), from_local_disk=True)
                                        x_sid = str(x_san.get("driver_session_id") or "").strip()
                                        x_wt = str(x_san.get("worktree_path") or "").strip()
                                        x_br = str(x_san.get("branch_name") or "").strip()
                                        has_x_rp = "repo_root" in x_san and x_san.get("repo_root") is not None
                                        x_rp = str(x_san.get("repo_root") or "").strip() if has_x_rp else str(params.get("repo_root") or "").strip()
                                        x_dir_ok = _is_dir_key_done(x_wt)
                                        x_br_ok = (not x_br) or _is_repo_br_done(x_rp, x_wt, x_br)
                                        if x_sid or not (x_dir_ok and x_br_ok):
                                            rem_x = dict(x_san)
                                            rem_x["repo_root"] = x_rp
                                            if x_dir_ok:
                                                rem_x["worktree_path"] = None
                                            if x_br_ok:
                                                rem_x["branch_name"] = None
                                            kept_after_wt.append(rem_x)
                                    self._save_persisted_pending_list(swarm_id, member_name, kept_after_wt)

                            if first_err is None:
                                for cli_drv, cli_sid in pending_cli_sids_to_finalize:
                                    if cli_drv == "cli":
                                        try:
                                            cleanup_swarm_codex_session(cli_sid)
                                        except Exception:
                                            pass
                                    cleaned_cli_now_sids.append(cli_sid)
                                    self._remove_persisted_pending_sid(swarm_id, member_name, cli_sid, driver=cli_drv)
                                    with self._lock:
                                        handles_cur, _cm_cur, _cp_cur = self._ensure_spawn_handle_maps()
                                        cur_h = handles_cur.get((swarm_id, member_name))
                                        if isinstance(cur_h, dict) and str(cur_h.get("driver_session_id") or "") == cli_sid:
                                            handles_cur.pop((swarm_id, member_name), None)

                        if first_err is not None or any_wait_timed_out:
                            _stash_ctrl_failure_snapshot(failed_targets)
                            if first_err is not None:
                                raise first_err
                            raise SafeWorkerError(
                                f"{action} timed out waiting for in-flight spawn to yield session handle",
                                is_quota=False,
                            )

                    if is_kill_act:
                        self._report_result(
                            task_id,
                            status="succeeded",
                            message="Killed & cleaned up worker",
                            member_state="killed",
                            data={
                                "deleted_session_ids": deleted_now_sids,
                                "cleaned_cli_session_ids": cleaned_cli_now_sids,
                                "cleaned_worktree_keys": sorted(already_cleaned_wt_keys | set(cleaned_wt_keys_now) | verified_main_alias_wts),
                                "cleaned_repo_branches": sorted(already_cleaned_repo_branches | set(cleaned_repo_branches_now) | verified_main_alias_rbs),
                                "cleaned_session_ids": deleted_now_sids,
                                "pending_cleanup_targets": [],
                            },
                        )
                    else:
                        resumable_candidates = [
                            (int(c.get("task_seq") or 0), idx, c)
                            for idx, c in enumerate(stopped_targets or target_list)
                            if _is_resumable_for_current_member(c)
                        ]
                        resumable_st: Dict[str, Any] = max(resumable_candidates, key=lambda item: (item[0], item[1]))[2] if resumable_candidates else {}
                        with self._lock:
                            handles_cur, _cm_cur, _cp_cur = self._ensure_spawn_handle_maps()
                            if resumable_st.get("driver_session_id"):
                                handles_cur[(swarm_id, member_name)] = {
                                    "driver": str(resumable_st.get("driver") or params.get("driver") or "paseo"),
                                    "driver_session_id": str(resumable_st["driver_session_id"]),
                                    "worktree_path": resumable_st.get("worktree_path"),
                                    "branch_name": resumable_st.get("branch_name"),
                                    "repo_root": str(resumable_st.get("repo_root") or params.get("repo_root") or ""),
                                    "task_seq": int(resumable_st.get("task_seq") or 0),
                                    "provider_model": str(resumable_st.get("provider_model") or cur_req_pm),
                                    "model_family": str(resumable_st.get("model_family") or cur_req_fam),
                                }
                            else:
                                cur_h = handles_cur.get((swarm_id, member_name))
                                if isinstance(cur_h, dict) and not _is_resumable_for_current_member(cur_h):
                                    handles_cur.pop((swarm_id, member_name), None)
                        rem_after_stop = _filtered_pending_for_ctrl()
                        res_has_repo = "repo_root" in resumable_st and resumable_st.get("repo_root") is not None
                        res_repo_val = (
                            str(resumable_st.get("repo_root") or "")
                            if res_has_repo
                            else str(params.get("repo_root") or "")
                        ) if resumable_st.get("driver_session_id") else ""
                        self._report_result(
                            task_id,
                            status="succeeded",
                            message="Stopped worker",
                            member_state="stopped",
                            driver_session_id=resumable_st.get("driver_session_id"),
                            worktree_path=resumable_st.get("worktree_path"),
                            branch_name=resumable_st.get("branch_name"),
                            data={
                                "stopped_session_ids": stopped_now_sids,
                                "deleted_session_ids": deleted_now_sids,
                                "resumable_driver": resumable_st.get("driver"),
                                "resumable_repo_root": res_repo_val,
                                "resumable_task_seq": int(resumable_st.get("task_seq") or 0) if resumable_st else 0,
                                "resumable_provider_model": str(resumable_st.get("provider_model") or "") if resumable_st else "",
                                "pending_cleanup_targets": rem_after_stop,
                            },
                        )
                except BaseException:
                    _stash_ctrl_failure_snapshot()
                    raise
                finally:
                    self._unregister_active(swarm_id, member_name, task_id=task_id)
            elif action == "switch_model":
                # 更新模型后自动触发一轮唤醒让新模型接手未竟工作
                self._handle_spawn_or_wake(task_id, swarm_id, member_name, params, is_spawn=False)
            elif action == "refresh_diff":
                rd_params = self._hydrate_member_params(swarm_id, member_name, params)
                work_dir = str(rd_params.get("worktree_path") or rd_params.get("repo_root") or "")
                rd_role = str(rd_params.get("role") or "")
                rd_mode = str(rd_params.get("workspace_mode") or "inherit")
                rd_shared_ro = rd_role in ("verifier", "visual-verifier", "researcher") and rd_mode == "inherit"
                if not work_dir or is_foreign_os_path(work_dir) or is_scratch_path_or_root(work_dir) or rd_shared_ro:
                    art = {"head_commit": None, "changed_files": [], "diff_stat": {}, "diff_patch": ""}
                else:
                    art = GitWorktreeManager.collect_artifact(
                        work_dir,
                        base_commit=str(rd_params.get("base_commit") or ""),
                    )
                logs: List[str] = []
                if self.paseo_driver and params.get("driver_session_id") and params.get("driver") == "paseo":
                    logs = self.paseo_driver.fetch_log_tail(str(params["driver_session_id"]))
                self.client.push_artifact(
                    swarm_id,
                    member_name,
                    task_id=task_id,
                    head_commit=art["head_commit"],
                    changed_files=art["changed_files"],
                    diff_stat=art["diff_stat"],
                    diff_patch=art["diff_patch"],
                    log_tail=logs,
                )
                self._report_result(
                    task_id,
                    status="succeeded",
                    message=f"Refreshed diff ({len(art['changed_files'])} changed files)",
                    head_commit=art["head_commit"],
                )
            elif action == "merge_slice":
                merged_sha, msg = GitWorktreeManager.merge_slice(swarm_id, params)
                self._report_result(
                    task_id,
                    status="succeeded",
                    message=msg,
                    merged_commit=merged_sha,
                    member_state="waiting",
                )
            else:
                self._report_result(task_id, status="failed", message=f"Unknown task action: {action}")
        except SafeWorkerError as exc:
            is_ctrl_act = action in ("stop_worker", "kill_worker")
            extra_f = self._pop_task_failure_meta(task_id)
            logger.warning("Task %s (%s @%s) failed: %s", task_id, action, member_name, exc.safe_message)
            self._report_result(
                task_id,
                status="failed",
                message=exc.safe_message[:900],
                member_state=None if is_ctrl_act else "blocked",
                block_reason=None if is_ctrl_act else ("quota" if exc.is_quota else "error"),
                **extra_f,
            )
        except subprocess.TimeoutExpired:
            is_ctrl_act = action in ("stop_worker", "kill_worker")
            extra_f = self._pop_task_failure_meta(task_id)
            safe_msg = f"Task timed out (action={action})"
            logger.warning("Task %s (%s @%s) failed: %s", task_id, action, member_name, safe_msg)
            self._report_result(
                task_id,
                status="failed",
                message=safe_msg,
                member_state=None if is_ctrl_act else "blocked",
                block_reason=None if is_ctrl_act else "error",
                **extra_f,
            )
        except Exception as exc:
            is_ctrl_act = action in ("stop_worker", "kill_worker")
            extra_f = self._pop_task_failure_meta(task_id)
            err_str = redact_sensitive_text(str(exc))
            is_quota = detect_quota_exhaustion(err_str)
            if isinstance(exc, RuntimeError) and detect_auth_error(err_str):
                safe_msg = "worker authentication required; check token storage config"
            elif is_quota:
                safe_msg = "worker quota exhausted"
            else:
                safe_msg = f"worker failed ({type(exc).__name__})"
            logger.warning("Task %s (%s @%s) failed: %s", task_id, action, member_name, err_str[:300])
            self._report_result(
                task_id,
                status="failed",
                message=safe_msg,
                member_state=None if is_ctrl_act else "blocked",
                block_reason=None if is_ctrl_act else ("quota" if is_quota else "error"),
                **extra_f,
            )

    def _hydrate_member_params(self, swarm_id: str, member_name: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """补齐并严格校验 Hub wake/switch_model 缺失的工作区元数据；使用 verbose 完整字段避免 compact 裁切丢失路径或句柄。"""
        merged = dict(params)
        required_keys = ("role", "workspace_mode", "owned_paths")
        needs_fetch = (
            any(k not in merged or merged.get(k) is None for k in required_keys)
            or ("repo_root" not in merged)
            or bool(merged.get("owned_paths_more"))
        )
        if needs_fetch:
            try:
                try:
                    detail = self.client.get_swarm(
                        swarm_id,
                        include_patches=False,
                        compact=True,
                        verbose=True,
                        include_retired=True,
                        member=member_name,
                    )
                except TypeError:
                    detail = self.client.get_swarm(swarm_id, include_patches=False)
            except Exception:
                raise SafeWorkerError(
                    "CROSS_NODE_REPO_NOT_FOUND: unable to verify member workspace metadata",
                    is_quota=False,
                )
            if not isinstance(detail, dict):
                raise SafeWorkerError(
                    "CROSS_NODE_REPO_NOT_FOUND: unable to verify member workspace metadata",
                    is_quota=False,
                )
            sw = detail.get("swarm") if isinstance(detail.get("swarm"), dict) else {}
            members = detail.get("members") if isinstance(detail.get("members"), list) else []
            mem = next((m for m in members if isinstance(m, dict) and str(m.get("name") or "") == member_name), None)
            if isinstance(mem, dict) and mem.get("owned_paths_more"):
                try:
                    full_detail = self.client.get_swarm(swarm_id, include_patches=False)
                    if isinstance(full_detail, dict):
                        f_mems = full_detail.get("members") if isinstance(full_detail.get("members"), list) else []
                        f_mem = next((m for m in f_mems if isinstance(m, dict) and str(m.get("name") or "") == member_name), None)
                        if f_mem is not None:
                            mem = f_mem
                            if isinstance(full_detail.get("swarm"), dict):
                                sw = full_detail["swarm"]
                except Exception:
                    pass
            if mem is None:
                raise SafeWorkerError(
                    "CROSS_NODE_REPO_NOT_FOUND: unable to verify member workspace metadata",
                    is_quota=False,
                )
            for key in ("role", "workspace_mode", "owned_paths"):
                if key in mem and mem.get(key) is not None:
                    merged[key] = mem[key]
            # 对句柄类可空字段按 key 存在性覆盖（包括权威 None），确保跨家族切换模型清空旧会话时不会被陈旧参数残留污染
            for nullable_key in ("branch_name", "worktree_path", "driver_session_id"):
                if nullable_key in mem:
                    merged[nullable_key] = mem[nullable_key]
            merged.pop("owned_paths_more", None)
            for key in ("driver", "provider_model"):
                if key not in merged or merged.get(key) is None:
                    if key in mem:
                        merged[key] = mem[key]
            if "repo_root" not in merged and "repo_root" in sw:
                merged["repo_root"] = sw["repo_root"]
            if "base_commit" not in merged and "base_commit" in sw:
                merged["base_commit"] = sw["base_commit"]
            if "base_branch" not in merged and "base_branch" in sw:
                merged["base_branch"] = sw["base_branch"]
            if "home_node" not in merged and "home_node" in sw:
                merged["home_node"] = sw["home_node"]

        # 补查后仍须保证核心权限与目标路径元数据齐全且类型合法
        role_ok = isinstance(merged.get("role"), str) and bool(str(merged.get("role")).strip())
        mode_ok = merged.get("workspace_mode") in ("inherit", "worktree", "branch")
        owned_ok = isinstance(merged.get("owned_paths"), list)
        repo_ok = "repo_root" in merged and isinstance(merged.get("repo_root"), str)
        if not (role_ok and mode_ok and owned_ok and repo_ok):
            raise SafeWorkerError(
                "CROSS_NODE_REPO_NOT_FOUND: incomplete member workspace metadata",
                is_quota=False,
            )
        return merged

    def _report_progress(
        self,
        task_id: str,
        swarm_id: str,
        member_name: str,
        *,
        state: str = "working",
        driver: Optional[str] = None,
        driver_session_id: Optional[str] = None,
        worktree_path: Optional[str] = None,
    ) -> None:
        """向 Hub 专用守护进程进度接口上报 Worker 运行态与会话句柄（独立于总控代际，兼容旧 Hub 回退）。"""
        payload: Dict[str, Any] = {"state": state}
        if driver is not None:
            payload["driver"] = driver
        if driver_session_id is not None:
            payload["driver_session_id"] = driver_session_id
        if worktree_path is not None:
            payload["worktree_path"] = worktree_path
        if hasattr(self.client, "report_task_progress"):
            try:
                self.client.report_task_progress(task_id, **payload)
                return
            except SwarmApiError as exc:
                if exc.status_code not in (404, 405):
                    raise
        self.client.update_member(
            swarm_id,
            member_name,
            task_id=task_id,
            state=state,
            driver_session_id=driver_session_id,
            worktree_path=worktree_path,
        )

    def _active_scratch_paths(self) -> List[str]:
        with self._lock:
            paths = {
                str(v.get("scratch_path"))
                for v in self._active_workers.values()
                if isinstance(v, dict) and v.get("scratch_path")
            }
            by_tid = getattr(self, "_active_tasks_by_id", None)
            if isinstance(by_tid, dict):
                paths.update(
                    str(v.get("scratch_path"))
                    for v in by_tid.values()
                    if isinstance(v, dict) and v.get("scratch_path")
                )
            return list(paths)

    def _handle_spawn_or_wake(
        self,
        task_id: str,
        swarm_id: str,
        member_name: str,
        params: Dict[str, Any],
        *,
        is_spawn: bool,
    ) -> None:
        init_persisted_pts = self._get_persisted_pending_list(swarm_id, member_name)
        if init_persisted_pts:
            self._set_task_failure_meta(
                task_id,
                {"data": {"pending_cleanup_targets": init_persisted_pts}},
            )
        eff_params = self._hydrate_member_params(swarm_id, member_name, params)
        recorded_driver = str(eff_params.get("driver") or "")
        requested_driver = str(
            params.get("requested_driver")
            or eff_params.get("requested_driver")
            or recorded_driver
            or "auto"
        )
        eff_driver_name, use_paseo = self.resolve_effective_driver(requested_driver, force_probe=True)
        if recorded_driver in ("paseo", "cli", "agy_ls") and recorded_driver != eff_driver_name:
            # 实际执行驱动发生切换（如 auto 下 Paseo 停机降级 CLI 或恢复升级 Paseo）：隔离旧驱动会话句柄，防止跨驱动误传 resume/wake！
            cross_prev_sid = str(eff_params.get("driver_session_id") or "").strip()
            if cross_prev_sid:
                self._add_persisted_pending_target(
                    swarm_id,
                    member_name,
                    {
                        "driver": recorded_driver,
                        "driver_session_id": cross_prev_sid,
                        "worktree_path": str(eff_params.get("worktree_path") or "") or None,
                        "branch_name": str(eff_params.get("branch_name") or "") or None,
                        "repo_root": str(eff_params.get("repo_root") or ""),
                    },
                )
            eff_params["driver_session_id"] = None
        repo_root = str(eff_params.get("repo_root") or "")
        base_commit = str(eff_params.get("base_commit") or "")
        base_branch = str(eff_params.get("base_branch") or "").strip()
        home_node = str(eff_params.get("home_node") or self.client.node_id)
        role_val = str(eff_params.get("role") or "")
        ws_mode_val = str(eff_params.get("workspace_mode") or "inherit")
        owned_val = list(eff_params.get("owned_paths") or [])
        requested_branch_name = eff_params.get("branch_name")
        had_existing_wt = bool(str(eff_params.get("worktree_path") or "").strip())

        resolved_cwd, is_scratch, _cwd_note = resolve_worker_cwd(
            repo_root,
            worktree_path=str(eff_params.get("worktree_path") or ""),
            workspace_mode=ws_mode_val,
            role=role_val,
            owned_paths=owned_val,
            branch_name=str(requested_branch_name or ""),
            swarm_id=swarm_id,
            member_name=member_name,
            driver=eff_driver_name,
            provider_model=str(eff_params.get("provider_model") or ""),
            active_paths=self._active_scratch_paths(),
        )
        owns_isolated_ws = (ws_mode_val in ("worktree", "branch")) and (not is_scratch)
        branch_name = requested_branch_name if owns_isolated_ws else None
        created_new_scratch = is_scratch and not had_existing_wt
        session_established = False
        empty_art: Dict[str, Any] = {"head_commit": None, "changed_files": [], "diff_stat": {}, "diff_patch": ""}
        is_shared_readonly = is_scratch or (
            role_val in ("verifier", "visual-verifier", "researcher") and ws_mode_val == "inherit"
        )

        # 将 active 注册、read_board 与 prompt 构造全部纳入 try/finally，杜绝首读失败泄漏 active 与 scratch
        adv_last_seen_seq = 0
        try:
            with self._get_member_exec_lock(swarm_id, member_name):
                self._register_active(
                    swarm_id,
                    member_name,
                    {"started_at": time.time(), "scratch_path": resolved_cwd if is_scratch else ""},
                    task_id=task_id,
                    task_seq=int(params.get("_task_seq") or 0),
                )
                self._report_progress(task_id, swarm_id, member_name, state="working", driver=eff_driver_name)

            def _fetch_single_seq(target_seq: int) -> List[Dict[str, Any]]:
                try:
                    one = self.client.read_board(
                        swarm_id,
                        seq=target_seq,
                        member_name=member_name,
                        full=True,
                        advance_cursor=False,
                    )
                except TypeError:
                    one = self.client.read_board(swarm_id, seq=target_seq, member_name=member_name, full=True)
                except Exception:
                    return []
                return [m for m in (one.get("messages") or []) if isinstance(m, dict)]

            if is_spawn:
                try:
                    pre_board = self.client.read_board(
                        swarm_id,
                        since=0,
                        limit=10,
                        max_bytes=8192,
                        member_name=member_name,
                        advance_cursor=False,
                        mode="cold",
                    )
                except TypeError:
                    try:
                        pre_board = self.client.read_board(
                            swarm_id,
                            since=0,
                            limit=10,
                            max_bytes=8192,
                            member_name=member_name,
                            advance_cursor=False,
                        )
                    except TypeError:
                        pre_board = self.client.read_board(
                            swarm_id,
                            since=0,
                            limit=10,
                            max_bytes=8192,
                            member_name=member_name,
                        )
                pre_head_seq = int(pre_board.get("head") or 0)
                pre_compact_seq = int(pre_board.get("compact_seq") or 0)
                b_msgs: List[Dict[str, Any]] = [m for m in (pre_board.get("messages") or []) if isinstance(m, dict)]
                b_by_seq: Dict[int, Dict[str, Any]] = {int(m.get("seq") or 0): m for m in b_msgs if int(m.get("seq") or 0) > 0}
                for req_base_seq in (1, pre_compact_seq):
                    if req_base_seq > 0 and req_base_seq <= pre_head_seq and req_base_seq not in b_by_seq:
                        for fetched_m in _fetch_single_seq(req_base_seq):
                            fs_no = int(fetched_m.get("seq") or 0)
                            if fs_no > 0:
                                b_by_seq[fs_no] = fetched_m
                b_msgs = [b_by_seq[k] for k in sorted(b_by_seq.keys())]
                prompt = build_worker_bootstrap_prompt(
                    eff_params,
                    swarm_id,
                    is_scratch=is_scratch,
                    board_messages=b_msgs,
                    head_seq=pre_head_seq,
                    compact_seq=pre_compact_seq,
                    omitted_count=int(pre_board.get("omitted_count") or 0),
                    truncated_count=int(pre_board.get("budget_truncated_count") or 0),
                )
                adv_last_seen_seq = _compute_delivered_cursor_seq(
                    member_name,
                    since_seq=0,
                    pre_head_seq=pre_head_seq,
                    fetched_msgs=b_msgs,
                    rendered_prompt=prompt,
                    inline_brief=str(eff_params.get("brief") or ""),
                    brief_seq=int(eff_params.get("brief_seq") or 0),
                )
            else:
                since_seq = int(eff_params.get("since_seq") or 0)
                trigger_seq = int(eff_params.get("trigger_seq") or 0)
                try:
                    board_delta = self.client.read_board(
                        swarm_id,
                        since=since_seq,
                        pin_seq=trigger_seq if trigger_seq > 0 else None,
                        member_name=member_name,
                        advance_cursor=False,
                        mode="delta",
                    )
                except TypeError:
                    try:
                        board_delta = self.client.read_board(
                            swarm_id,
                            since=since_seq,
                            pin_seq=trigger_seq if trigger_seq > 0 else None,
                            member_name=member_name,
                            advance_cursor=False,
                        )
                    except TypeError:
                        try:
                            board_delta = self.client.read_board(
                                swarm_id,
                                since=since_seq,
                                member_name=member_name,
                                advance_cursor=False,
                            )
                        except TypeError:
                            board_delta = self.client.read_board(swarm_id, since=since_seq, member_name=member_name)
                pre_head_seq = int(board_delta.get("head") or 0)
                msgs = [m for m in (board_delta.get("messages") or []) if isinstance(m, dict)]
                msg_by_seq: Dict[int, Dict[str, Any]] = {int(m.get("seq") or 0): m for m in msgs if int(m.get("seq") or 0) > 0}
                if trigger_seq > 0 and trigger_seq not in msg_by_seq:
                    for fetched_trig in _fetch_single_seq(trigger_seq):
                        ft_no = int(fetched_trig.get("seq") or 0)
                        if ft_no > 0:
                            msg_by_seq[ft_no] = fetched_trig
                    if trigger_seq not in msg_by_seq:
                        raise SafeWorkerError("unable to load trigger message for wakeup", is_quota=False)
                msgs = [msg_by_seq[k] for k in sorted(msg_by_seq.keys())]
                prompt = build_worker_wakeup_prompt(
                    swarm_id,
                    member_name,
                    msgs,
                    is_scratch=is_scratch,
                    since_seq=since_seq,
                    head_seq=pre_head_seq,
                    trigger_seq=trigger_seq,
                    omitted_count=int(board_delta.get("omitted_count") or 0),
                    truncated_count=int(board_delta.get("budget_truncated_count") or 0),
                )
                adv_last_seen_seq = _compute_delivered_cursor_seq(
                    member_name,
                    since_seq=since_seq,
                    pre_head_seq=pre_head_seq,
                    fetched_msgs=msgs,
                    rendered_prompt=prompt,
                )

            class _PaseoSpawnFallbackToCli(Exception):
                pass

            if use_paseo:
              try:
                assert self.paseo_driver is not None
                session_id = str(eff_params.get("driver_session_id") or "")
                wt_path = resolved_cwd if is_scratch else (eff_params.get("worktree_path") or None)
                wake_receipt: Dict[str, Any] = {}
                pre_paseo_status = ""
                pre_updated_at = ""
                pre_last_usage: Any = None
                pre_art_before_wake: Dict[str, Any] = dict(empty_art)
                pre_art_before_wake_valid = False
                exec_task_seq = int(params.get("_task_seq") or 0)
                cur_exec_pm = str(eff_params.get("provider_model") or "")
                cur_exec_fam = str(eff_params.get("model_family") or "")
                spawned_reconciled_failed = False
                if is_spawn or not session_id:
                    inflight_ev = threading.Event()
                    inflight_rec: Dict[str, Any] = {
                        "task_id": task_id,
                        "task_seq": exec_task_seq,
                        "event": inflight_ev,
                        "requested_ctrl": "",
                        "accepted_by_ctrl": "",
                        "waiters": [],
                        "session_id": "",
                        "worktree_path": None,
                        "branch_name": None if is_scratch else branch_name,
                        "repo_root": repo_root,
                        "provider_model": cur_exec_pm,
                        "model_family": cur_exec_fam,
                    }
                    is_real_paseo_spawn = isinstance(self.paseo_driver, PaseoWorkerDriver) and (
                        getattr(self.paseo_driver.spawn, "__func__", None) is PaseoWorkerDriver.spawn
                    )
                    with self._get_member_exec_lock(swarm_id, member_name):
                        if not is_real_paseo_spawn:
                            self._verify_exec_task_still_active(
                                task_id,
                                swarm_id,
                                member_name,
                                task_seq=exec_task_seq,
                            )
                        else:
                            with self._lock:
                                sup_init = getattr(self, "_superseded_task_ids", None)
                                if isinstance(sup_init, set) and task_id in sup_init:
                                    raise SafeWorkerError(
                                        f"Swarm task {task_id} was superseded by control action before driver launch",
                                        is_quota=False,
                                    )
                                seq_init = getattr(self, "_member_max_seq", None)
                                if isinstance(seq_init, dict) and exec_task_seq > 0:
                                    if exec_task_seq < int(seq_init.get((swarm_id, member_name)) or 0):
                                        raise SafeWorkerError(
                                            f"Swarm task {task_id} superseded by newer generation before driver launch",
                                            is_quota=False,
                                        )
                        with self._lock:
                            _hs, ctrl_map_pre, _cp = self._ensure_spawn_handle_maps()
                            ctrl_map_pre.pop((swarm_id, member_name), None)
                            self._inflight_spawns[(swarm_id, member_name, task_id)] = inflight_rec
                    spawn_got_handle = False
                    cwd_invalid = False
                    valid_wt: Optional[str] = None
                    valid_br: Optional[str] = None
                    base_target_rec: Dict[str, Any] = {}
                    paseo_spawn_exc: Optional[BaseException] = None
                    provisioned_wt_on_fail: Optional[str] = None
                    provisioned_br_on_fail: Optional[str] = None
                    exp_spawn_br = str(branch_name or f"swarm/{swarm_id}/{member_name}")

                    # 首轮前快照既有工作树登记、本地分支与本席位历史待清账本，严格防止误领/误删他人既有人工工作树与分支
                    seat_pending_before = self._get_persisted_pending_list(swarm_id, member_name)
                    seat_owned_wts: Set[str] = set()
                    seat_owned_brs: Set[str] = set()
                    known_paseo_sids: Set[str] = set()
                    if session_id:
                        known_paseo_sids.add(session_id)
                    if had_existing_wt and not is_scratch:
                        raw_ewt = str(eff_params.get("worktree_path") or "").strip()
                        if raw_ewt and not is_foreign_os_path(raw_ewt):
                            seat_owned_wts.add(os.path.realpath(raw_ewt))
                        if exp_spawn_br:
                            seat_owned_brs.add(exp_spawn_br)
                    for pt_b in seat_pending_before:
                        if not isinstance(pt_b, dict):
                            continue
                        pt_sid = str(pt_b.get("driver_session_id") or "").strip()
                        if pt_sid and str(pt_b.get("driver") or "") == "paseo":
                            known_paseo_sids.add(pt_sid)
                        pt_repo = str(pt_b.get("repo_root") or "").strip()
                        if pt_repo and repo_root and not is_foreign_os_path(pt_repo) and not is_foreign_os_path(repo_root):
                            if os.path.realpath(pt_repo) != os.path.realpath(repo_root):
                                continue
                        pt_wt = str(pt_b.get("worktree_path") or "").strip()
                        if pt_wt and not is_foreign_os_path(pt_wt):
                            seat_owned_wts.add(os.path.realpath(pt_wt))
                        pt_br = str(pt_b.get("branch_name") or "").strip()
                        if pt_br:
                            seat_owned_brs.add(pt_br)
                    with self._lock:
                        h_map_pre, _c_pre, _cp_pre = self._ensure_spawn_handle_maps()
                        cur_h_pre = h_map_pre.get((swarm_id, member_name))
                        if isinstance(cur_h_pre, dict) and str(cur_h_pre.get("driver") or "") == "paseo":
                            h_sid_pre = str(cur_h_pre.get("driver_session_id") or "").strip()
                            if h_sid_pre:
                                known_paseo_sids.add(h_sid_pre)

                    pre_spawn_reg_wt: Optional[str] = None
                    pre_spawn_absence_confirmed = False
                    pre_expected_base_sha = ""
                    if ws_mode_val in ("worktree", "branch") and not is_scratch and repo_root:
                        wt_p_ok, pre_spawn_reg_wt = GitWorktreeManager.probe_registered_branch_worktree(repo_root, exp_spawn_br)
                        br_p_ok, pre_spawn_br_exists = GitWorktreeManager.probe_local_branch_exists(repo_root, exp_spawn_br)
                        pre_spawn_absence_confirmed = bool(
                            wt_p_ok and br_p_ok and pre_spawn_reg_wt is None and not pre_spawn_br_exists
                        )
                        pre_expected_base_sha = GitWorktreeManager.resolve_expected_spawn_base_sha(
                            repo_root,
                            base_branch=base_branch,
                            base_commit=base_commit,
                        )
                    seat_already_owns_spawn_target = bool(
                        had_existing_wt
                        or (exp_spawn_br in seat_owned_brs)
                        or (pre_spawn_reg_wt and os.path.realpath(pre_spawn_reg_wt) in seat_owned_wts)
                    )
                    # 仅当首轮前两个 Git 探测均成功确认无旧工作树/无旧分支，或该分支/目录明确归属本席位时，才允许认领新建目录或降级创建分支（探测超时一律按未证实不存在处理！）
                    can_claim_or_create_branch_wt = bool(
                        not (ws_mode_val in ("worktree", "branch") and not is_scratch)
                        or seat_already_owns_spawn_target
                        or pre_spawn_absence_confirmed
                    )

                    def _can_retry_paseo_spawn() -> bool:
                        with self._lock:
                            _h_r, ctrl_r, _cp_r = self._ensure_spawn_handle_maps()
                            if (
                                inflight_rec.get("requested_ctrl")
                                or inflight_rec.get("accepted_by_ctrl")
                                or ctrl_r.get((swarm_id, member_name))
                            ):
                                return False
                            sup_r = getattr(self, "_superseded_task_ids", None)
                            if isinstance(sup_r, set) and task_id in sup_r:
                                return False
                            act_r = (getattr(self, "_active_tasks_by_id", None) or {}).get(task_id)
                            if not isinstance(act_r, dict) or bool(act_r.get("superseded")):
                                return False
                        return True

                    def _pre_attempt_verify_in_seat_lock(_attempt_no: int) -> None:
                        with self._get_member_exec_lock(swarm_id, member_name):
                            with self._lock:
                                _h_pa, ctrl_pa, _cp_pa = self._ensure_spawn_handle_maps()
                                if (
                                    inflight_rec.get("requested_ctrl")
                                    or inflight_rec.get("accepted_by_ctrl")
                                    or ctrl_pa.get((swarm_id, member_name))
                                ):
                                    raise _HubOwnershipVerificationError(
                                        "Task superseded by pending control before Paseo spawn attempt",
                                        is_quota=False,
                                    )
                                sup_pa = getattr(self, "_superseded_task_ids", None)
                                if isinstance(sup_pa, set) and task_id in sup_pa:
                                    raise _HubOwnershipVerificationError(
                                        "Task superseded locally before Paseo spawn attempt",
                                        is_quota=False,
                                    )
                                seq_map_pa = getattr(self, "_member_max_seq", None)
                                if isinstance(seq_map_pa, dict) and exec_task_seq > 0:
                                    if exec_task_seq < int(seq_map_pa.get((swarm_id, member_name)) or 0):
                                        raise _HubOwnershipVerificationError(
                                            "Task superseded by newer generation before Paseo spawn attempt",
                                            is_quota=False,
                                        )
                                act_pa = (getattr(self, "_active_tasks_by_id", None) or {}).get(task_id)
                                if not isinstance(act_pa, dict) or bool(act_pa.get("superseded")):
                                    raise _HubOwnershipVerificationError(
                                        "Task superseded locally before Paseo spawn attempt",
                                        is_quota=False,
                                    )
                            # 首轮与重试轮统一在启动锁内调用严格进度+席位代际核验（Hub 超时/503/空席位/active_task_id 不匹配均抛出 _HubOwnershipVerificationError，禁止触发重试或 CLI 降级）！
                            self._verify_exec_task_still_active(
                                task_id,
                                swarm_id,
                                member_name,
                                task_seq=exec_task_seq,
                                strict_hub_seat=True,
                            )

                    def _on_paseo_session_created_early(early_sid: str, _early_wt: str) -> None:
                        clean_esid = str(early_sid or "").strip()
                        if not clean_esid:
                            return
                        # 必须使用当前任务的真实 repo_root 临时登记，避免与随后核实后的同 ID 记录产生 "" vs repo_root 的假性 repo_conflict！
                        early_rec = {
                            "driver": "paseo",
                            "driver_session_id": clean_esid,
                            "worktree_path": None,
                            "branch_name": None,
                            "repo_root": repo_root,
                            "cwd_invalid": False,
                            "task_seq": exec_task_seq,
                            "provider_model": cur_exec_pm,
                            "model_family": cur_exec_fam,
                            "origin_task_id": task_id,
                        }
                        self._add_persisted_pending_target(swarm_id, member_name, early_rec)
                        self._set_task_failure_meta(
                            task_id,
                            {
                                "driver": "paseo",
                                "driver_session_id": clean_esid,
                                "data": {
                                    "executed_driver": "paseo",
                                    "pending_cleanup_targets": self._get_persisted_pending_list(swarm_id, member_name),
                                },
                            },
                        )
                        with self._lock:
                            s_life_e = self._get_session_lifecycle(clean_esid)
                            s_life_e["stopped"] = False
                            s_life_e["deleted"] = False
                            if not inflight_rec.get("session_id"):
                                inflight_rec["session_id"] = clean_esid

                    def _on_paseo_worktree_provisioned_verified(prov_wt: str, prov_br: str) -> None:
                        nonlocal provisioned_wt_on_fail, provisioned_br_on_fail
                        clean_pwt = str(prov_wt or "").strip()
                        clean_pbr = str(prov_br or "").strip()
                        if not clean_pwt and not clean_pbr:
                            return
                        provisioned_wt_on_fail = clean_pwt or None
                        provisioned_br_on_fail = clean_pbr or None
                        prov_early_rec = {
                            "driver": "cli",
                            "driver_session_id": "",
                            "worktree_path": provisioned_wt_on_fail,
                            "branch_name": provisioned_br_on_fail,
                            "repo_root": repo_root,
                            "workspace_mode": ws_mode_val,
                            "task_seq": exec_task_seq,
                            "origin_task_id": task_id,
                        }
                        self._add_persisted_pending_target(swarm_id, member_name, prov_early_rec)
                        self._set_task_failure_meta(
                            task_id,
                            {
                                "worktree_path": provisioned_wt_on_fail,
                                "branch_name": provisioned_br_on_fail,
                                "data": {
                                    "executed_driver": "paseo",
                                    "pending_cleanup_targets": self._get_persisted_pending_list(swarm_id, member_name),
                                },
                            },
                        )
                        with self._lock:
                            if not inflight_rec.get("worktree_path") and provisioned_wt_on_fail:
                                inflight_rec["worktree_path"] = provisioned_wt_on_fail
                            if provisioned_br_on_fail:
                                inflight_rec["branch_name"] = provisioned_br_on_fail

                    ws_probe_state: Dict[str, Any] = {
                        "driver_checked": False,
                        "pre_absence_confirmed": pre_spawn_absence_confirmed,
                        "pre_reg_wt": pre_spawn_reg_wt,
                        "ws_receipt_wt": "",
                        "ws_receipt_conflict": False,
                    }
                    try:
                        spawn_kwargs = _filter_supported_kwargs(
                            self.paseo_driver.spawn,
                            {
                                "resolved_cwd": resolved_cwd,
                                "is_scratch": is_scratch,
                                "can_retry": _can_retry_paseo_spawn,
                                "pre_attempt_check": _pre_attempt_verify_in_seat_lock,
                                "on_session_created": _on_paseo_session_created_early,
                                "on_worktree_provisioned": _on_paseo_worktree_provisioned_verified,
                                "known_session_ids": sorted(known_paseo_sids),
                                "seat_owned_worktrees": sorted(seat_owned_wts),
                                "seat_owned_branches": sorted(seat_owned_brs),
                                "launch_lock": self._get_member_exec_lock(swarm_id, member_name),
                                "workspace_state": ws_probe_state,
                            },
                        )
                        spawned = self.paseo_driver.spawn(
                            swarm_id,
                            eff_params,
                            prompt,
                            **spawn_kwargs,
                        )
                        spawned_reconciled_failed = bool(spawned.get("reconciled_failed"))
                        if bool(ws_probe_state.get("driver_checked")):
                            pre_spawn_absence_confirmed = bool(ws_probe_state.get("pre_absence_confirmed"))
                            can_claim_or_create_branch_wt = bool(
                                not (ws_mode_val in ("worktree", "branch") and not is_scratch)
                                or seat_already_owns_spawn_target
                                or pre_spawn_absence_confirmed
                            )
                        session_id = str(spawned.get("driver_session_id") or "").strip()
                        if not session_id:
                            raise SafeWorkerError(
                                "CROSS_NODE_REPO_NOT_FOUND: spawned session missing id",
                                is_quota=False,
                            )
                        spawn_got_handle = True
                        paseo_cli_home_sp = _resolve_paseo_cli_home(getattr(self.paseo_driver, "paseo_env", None))
                        sp_ws_receipt_wt = str(
                            spawned.get("ws_receipt_wt") or ws_probe_state.get("ws_receipt_wt") or ""
                        ).strip()
                        sp_ws_receipt_conflict = bool(
                            spawned.get("ws_receipt_conflict") or ws_probe_state.get("ws_receipt_conflict")
                        )
                        actual_cwd = _expand_paseo_tilde_path(
                            str(spawned.get("worktree_path") or "").strip(),
                            home_dir=paseo_cli_home_sp,
                        )
                        if not actual_cwd and not sp_ws_receipt_conflict:
                            try:
                                insp_sp = self.paseo_driver.inspect(session_id)
                                insp_sp_cwd, insp_sp_conf = _extract_paseo_cwd_and_conflict(
                                    insp_sp,
                                    home_dir=paseo_cli_home_sp,
                                )
                                if insp_sp_conf:
                                    sp_ws_receipt_conflict = True
                                    actual_cwd = ""
                                else:
                                    actual_cwd = insp_sp_cwd
                            except Exception:
                                actual_cwd = ""
                        if is_scratch or ws_mode_val == "inherit":
                            actual_real_inh = (
                                os.path.realpath(actual_cwd)
                                if (actual_cwd and not is_foreign_os_path(actual_cwd))
                                else ""
                            )
                            inh_matches_receipt = (not sp_ws_receipt_conflict) and (
                                not sp_ws_receipt_wt
                                or (
                                    not is_foreign_os_path(sp_ws_receipt_wt)
                                    and bool(actual_real_inh)
                                    and actual_real_inh == _norm_local_ws_hint_path(sp_ws_receipt_wt)
                                )
                            )
                            cwd_invalid = (
                                (not actual_cwd)
                                or (not inh_matches_receipt)
                                or is_foreign_os_path(actual_cwd)
                                or (actual_real_inh != os.path.realpath(resolved_cwd))
                            )
                        else:
                            exp_br = str(branch_name or f"swarm/{swarm_id}/{member_name}")
                            actual_real_wt = ""
                            if actual_cwd and not is_foreign_os_path(actual_cwd):
                                try:
                                    actual_real_wt = os.path.realpath(actual_cwd)
                                except OSError:
                                    actual_real_wt = ""
                            exact_repo_seat_wt_real = ""
                            if repo_root and not is_foreign_os_path(repo_root):
                                try:
                                    exact_repo_seat_wt_real = os.path.realpath(
                                        str(Path(repo_root) / ".swarm" / "worktrees" / swarm_id / member_name)
                                    )
                                except OSError:
                                    exact_repo_seat_wt_real = ""
                            exact_paseo_slug = compute_paseo_worktree_slug(swarm_id, member_name)
                            matches_new_seat_path_or_slug = bool(
                                actual_real_wt
                                and (
                                    actual_real_wt == exact_repo_seat_wt_real
                                    or Path(actual_real_wt).name == exact_paseo_slug
                                    or Path(os.path.normpath(actual_cwd)).name == exact_paseo_slug
                                )
                            )
                            matches_ws_receipt_if_any = (not sp_ws_receipt_conflict) and (
                                not sp_ws_receipt_wt
                                or (
                                    not is_foreign_os_path(sp_ws_receipt_wt)
                                    and bool(actual_real_wt)
                                    and actual_real_wt == _norm_local_ws_hint_path(sp_ws_receipt_wt)
                                )
                            )
                            owns_actual_wt = bool(
                                matches_ws_receipt_if_any
                                and (
                                    (
                                        seat_already_owns_spawn_target
                                        and actual_real_wt
                                        and (
                                            (had_existing_wt and actual_real_wt == os.path.realpath(resolved_cwd))
                                            or (actual_real_wt in seat_owned_wts)
                                        )
                                    )
                                    or (
                                        provisioned_wt_on_fail
                                        and actual_real_wt
                                        and actual_real_wt == os.path.realpath(provisioned_wt_on_fail)
                                    )
                                    or (
                                        pre_spawn_absence_confirmed
                                        and pre_spawn_reg_wt is None
                                        and ws_probe_state.get("pre_reg_wt") is None
                                        and matches_new_seat_path_or_slug
                                    )
                                    or (
                                        not bool(ws_probe_state.get("driver_checked"))
                                        and bool(actual_real_wt)
                                        and actual_real_wt == exact_repo_seat_wt_real
                                    )
                                )
                            )
                            cwd_invalid = (
                                (not actual_cwd)
                                or (not actual_real_wt)
                                or (not owns_actual_wt)
                                or is_foreign_os_path(actual_cwd)
                                or is_scratch_path_or_root(actual_cwd)
                                or (actual_real_wt == os.path.realpath(repo_root))
                                or (not _is_worktree_registered(repo_root, actual_cwd, expected_branch=exp_br))
                            )
                        # 一旦拿到有效 session_id 立即登记待清账本（按本任务与本任务仓精确替换临时登记并单次落盘；inherit 模式绝不登记主仓路径或分支，完整保留任意根下的 scratch 路径）！
                        actual_is_main_repo = bool(
                            actual_cwd
                            and repo_root
                            and not is_foreign_os_path(actual_cwd)
                            and not is_foreign_os_path(repo_root)
                            and os.path.realpath(actual_cwd) == os.path.realpath(repo_root)
                        )
                        valid_wt = (
                            None
                            if (cwd_invalid or (not owns_isolated_ws and actual_is_main_repo))
                            else (str(actual_cwd) if actual_cwd else None)
                        )
                        valid_br = None if (cwd_invalid or not owns_isolated_ws) else branch_name
                        wt_path = None if cwd_invalid else (str(actual_cwd) if actual_cwd else None)
                        base_target_rec = {
                            "driver": "paseo",
                            "driver_session_id": session_id,
                            "worktree_path": valid_wt,
                            "branch_name": valid_br,
                            "repo_root": "" if cwd_invalid else repo_root,
                            "workspace_mode": ws_mode_val,
                            "cwd_invalid": bool(cwd_invalid),
                            "task_seq": exec_task_seq,
                            "provider_model": cur_exec_pm,
                            "model_family": cur_exec_fam,
                            "origin_task_id": task_id,
                        }
                        self._replace_provisional_pending_target(
                            swarm_id,
                            member_name,
                            origin_task_id=task_id,
                            provisional_repo_root=repo_root,
                            target=base_target_rec,
                        )
                        self._set_task_failure_meta(
                            task_id,
                            {
                                "driver": "paseo",
                                "driver_session_id": session_id,
                                "worktree_path": valid_wt,
                                "branch_name": valid_br,
                                "data": {
                                    "executed_driver": "paseo",
                                    "cwd_invalid": bool(cwd_invalid),
                                    "pending_cleanup_targets": self._get_persisted_pending_list(swarm_id, member_name),
                                },
                            },
                        )
                        with self._lock:
                            s_life_new = self._get_session_lifecycle(session_id)
                            s_life_new["stopped"] = False
                            s_life_new["deleted"] = False
                            inflight_rec["session_id"] = session_id
                            inflight_rec["worktree_path"] = valid_wt
                            inflight_rec["branch_name"] = valid_br
                            inflight_rec["repo_root"] = "" if cwd_invalid else repo_root
                            inflight_rec["cwd_invalid"] = bool(cwd_invalid)
                            for w_it in (inflight_rec.get("waiters") or []):
                                if isinstance(w_it, dict) and w_it.get("waiting") and not w_it.get("timed_out"):
                                    w_it["accepted"] = True
                                    w_act = str(w_it.get("ctrl_action") or "control")
                                    if inflight_rec.get("accepted_by_ctrl") != "kill_worker":
                                        inflight_rec["accepted_by_ctrl"] = w_act
                    except Exception as exc_sp_outer:
                        if spawn_got_handle:
                            raise
                        paseo_spawn_exc = exc_sp_outer
                        pre_spawn_absence_confirmed = bool(ws_probe_state.get("pre_absence_confirmed"))
                        can_claim_or_create_branch_wt = bool(
                            not (ws_mode_val in ("worktree", "branch") and not is_scratch)
                            or seat_already_owns_spawn_target
                            or pre_spawn_absence_confirmed
                        )
                        # 真实 PaseoWorkerDriver 已在驱动内部统一完成首轮前二次探测与失败后核实交接（on_worktree_provisioned）：
                        # 外层严禁使用较早快照越过驱动复探结果重新认领！仅在测试替身（MagicMock 未执行 driver_checked）场景保留完整席位分支兜底核验。
                        if (
                            not bool(ws_probe_state.get("driver_checked"))
                            and owns_isolated_ws
                            and not had_existing_wt
                            and repo_root
                            and can_claim_or_create_branch_wt
                        ):
                            has_ws_create_ev, ws_receipt_wt = _extract_paseo_workspace_creation_evidence(
                                paseo_spawn_exc,
                                home_dir=_resolve_paseo_cli_home(getattr(self.paseo_driver, "paseo_env", None)),
                            )
                            if has_ws_create_ev:
                                wt_after_ok, cand_wt_after = GitWorktreeManager.probe_registered_branch_worktree(repo_root, exp_spawn_br)
                                if wt_after_ok and cand_wt_after and (
                                    os.path.realpath(cand_wt_after) in seat_owned_wts
                                    or (
                                        pre_spawn_absence_confirmed
                                        and pre_spawn_reg_wt is None
                                        and GitWorktreeManager.is_pristine_provisioned_worktree(
                                            cand_wt_after,
                                            swarm_id,
                                            member_name,
                                            expected_base_commit=pre_expected_base_sha,
                                            require_base_match=True,
                                            explicit_receipt_wt=ws_receipt_wt,
                                            repo_root=repo_root,
                                            expected_branch=exp_spawn_br,
                                        )
                                    )
                                ):
                                    provisioned_wt_on_fail = cand_wt_after
                                if provisioned_wt_on_fail or (exp_spawn_br in seat_owned_brs):
                                    br_after_ok, br_after_exists = GitWorktreeManager.probe_local_branch_exists(repo_root, exp_spawn_br)
                                    if provisioned_wt_on_fail or (br_after_ok and br_after_exists):
                                        provisioned_br_on_fail = exp_spawn_br
                                if provisioned_wt_on_fail or provisioned_br_on_fail:
                                    prov_fail_rec = {
                                        "driver": "cli",
                                        "driver_session_id": "",
                                        "worktree_path": provisioned_wt_on_fail,
                                        "branch_name": provisioned_br_on_fail,
                                        "repo_root": repo_root,
                                        "workspace_mode": ws_mode_val,
                                        "task_seq": exec_task_seq,
                                        "origin_task_id": task_id,
                                    }
                                    self._add_persisted_pending_target(swarm_id, member_name, prov_fail_rec)
                                    self._set_task_failure_meta(
                                        task_id,
                                        {
                                            "worktree_path": provisioned_wt_on_fail,
                                            "branch_name": provisioned_br_on_fail,
                                            "data": {
                                                "executed_driver": "paseo",
                                                "pending_cleanup_targets": self._get_persisted_pending_list(swarm_id, member_name),
                                            },
                                        },
                                    )
                    finally:
                        inflight_ev.set()
                        if not spawn_got_handle:
                            with self._lock:
                                self._inflight_spawns.pop((swarm_id, member_name, task_id), None)

                    if paseo_spawn_exc is not None:
                        with self._get_member_exec_lock(swarm_id, member_name):
                            with self._lock:
                                _h_fb, ctrl_fb, _cp_fb = self._ensure_spawn_handle_maps()
                                fb_req_ctrl = str(inflight_rec.get("requested_ctrl") or "")
                                fb_acc_ctrl = str(inflight_rec.get("accepted_by_ctrl") or "")
                                fb_pending_ctrl = fb_req_ctrl or str(ctrl_fb.get((swarm_id, member_name)) or "")
                                already_created_sid = str(inflight_rec.get("session_id") or "").strip()
                            post_fail_branch_safe = True
                            if owns_isolated_ws and not seat_already_owns_spawn_target and not provisioned_wt_on_fail:
                                if not repo_root:
                                    post_fail_branch_safe = False
                                else:
                                    fb_wt_ok, fb_reg_wt = GitWorktreeManager.probe_registered_branch_worktree(repo_root, exp_spawn_br)
                                    fb_br_ok, fb_br_exists = GitWorktreeManager.probe_local_branch_exists(repo_root, exp_spawn_br)
                                    post_fail_branch_safe = bool(
                                        fb_wt_ok and fb_br_ok and fb_reg_wt is None and not fb_br_exists
                                    )
                            can_try_cli_fb = (
                                not bool(eff_params.get("_disable_paseo_cli_fallback"))
                                and not isinstance(paseo_spawn_exc, (SafeWorkerError, SwarmApiError))
                                and not already_created_sid
                                and can_claim_or_create_branch_wt
                                and post_fail_branch_safe
                                and not fb_acc_ctrl
                                and not fb_pending_ctrl
                                and is_retryable_paseo_create_error(paseo_spawn_exc)
                            )
                            if can_try_cli_fb:
                                try:
                                    self._verify_exec_task_still_active(
                                        task_id,
                                        swarm_id,
                                        member_name,
                                        task_seq=exec_task_seq,
                                        strict_hub_seat=True,
                                    )
                                    _pm_fb, _mp_fb, cli_fam_fb, _ef_fb = split_provider_model_and_effort(
                                        cur_exec_pm or "codex/gpt-6.3-astra@max",
                                        explicit_effort=eff_params.get("reasoning_effort"),
                                    )
                                    cli_bin_fb = "agy" if cli_fam_fb == "gemini" else ("claude" if cli_fam_fb == "claude" else "codex")
                                    if find_cli_binary(cli_bin_fb):
                                        cand_wt_fb = (
                                            resolved_cwd
                                            if is_scratch
                                            else str(provisioned_wt_on_fail or eff_params.get("worktree_path") or "")
                                        )
                                        _fb_cwd, fb_is_scratch, _fb_note = resolve_worker_cwd(
                                            repo_root,
                                            worktree_path=cand_wt_fb,
                                            workspace_mode=ws_mode_val,
                                            role=role_val,
                                            owned_paths=owned_val,
                                            branch_name=str(
                                                exp_spawn_br
                                                if (ws_mode_val in ("worktree", "branch") and not is_scratch)
                                                else (branch_name or "")
                                            ),
                                            swarm_id=swarm_id,
                                            member_name=member_name,
                                            driver="cli",
                                            provider_model=cur_exec_pm,
                                            active_paths=self._active_scratch_paths(),
                                        )
                                        if provisioned_wt_on_fail:
                                            eff_params["worktree_path"] = provisioned_wt_on_fail
                                        if ws_mode_val in ("worktree", "branch") and not fb_is_scratch:
                                            branch_name = exp_spawn_br
                                            eff_params["branch_name"] = exp_spawn_br
                                        logger.warning(
                                            "Paseo spawn failed for [%s] @%s (%s); degrading cleanly to DirectCliWorkerDriver (%s)",
                                            swarm_id,
                                            member_name,
                                            redact_sensitive_text(str(paseo_spawn_exc))[:180],
                                            cli_bin_fb,
                                        )
                                        self._report_progress(
                                            task_id,
                                            swarm_id,
                                            member_name,
                                            state="working",
                                            driver="cli",
                                            worktree_path=provisioned_wt_on_fail if provisioned_wt_on_fail else None,
                                        )
                                        raise _PaseoSpawnFallbackToCli()
                                except _PaseoSpawnFallbackToCli:
                                    raise
                                except Exception:
                                    pass
                        raise paseo_spawn_exc

                    # 必须在席位锁内原子移交/登记后再移除 _inflight_spawns，彻底消除控制端首次 progress 期间的交接空窗！
                    with self._get_member_exec_lock(swarm_id, member_name):
                        try:
                            with self._lock:
                                handles_reg, ctrl_map_cur, _cp = self._ensure_spawn_handle_maps()
                                accepted_ctrl = str(inflight_rec.get("accepted_by_ctrl") or "")
                                requested_ctrl = str(inflight_rec.get("requested_ctrl") or "")
                                pending_ctrl = requested_ctrl or str(ctrl_map_cur.get((swarm_id, member_name)) or "")
                                self._inflight_spawns.pop((swarm_id, member_name, task_id), None)

                            if cwd_invalid:
                                if not accepted_ctrl:
                                    try:
                                        self.paseo_driver.delete(session_id)
                                        with self._lock:
                                            s_bad = self._get_session_lifecycle(session_id)
                                            s_bad["deleted"] = True
                                            s_bad["stopped"] = True
                                        self._remove_persisted_pending_sid(
                                            swarm_id,
                                            member_name,
                                            session_id,
                                            driver="paseo",
                                            preserve_uncleaned_worktrees=True,
                                        )
                                        rem_after_bad_del = self._get_persisted_pending_list(swarm_id, member_name)
                                        self._set_task_failure_meta(
                                            task_id,
                                            {
                                                "driver": "paseo",
                                                "data": {
                                                    "executed_driver": "paseo",
                                                    "cwd_invalid": True,
                                                    "deleted_session_ids": [session_id],
                                                    "cleaned_session_ids": [session_id],
                                                    "pending_cleanup_targets": rem_after_bad_del,
                                                },
                                            },
                                        )
                                    except Exception:
                                        rem_bad = self._get_persisted_pending_list(swarm_id, member_name)
                                        self._set_task_failure_meta(
                                            task_id,
                                            {
                                                "driver": "paseo",
                                                "driver_session_id": session_id,
                                                "worktree_path": None,
                                                "branch_name": None,
                                                "data": {
                                                    "executed_driver": "paseo",
                                                    "cwd_invalid": True,
                                                    "pending_cleanup_targets": rem_bad,
                                                },
                                            },
                                        )
                                raise SafeWorkerError(
                                    "CROSS_NODE_REPO_NOT_FOUND: spawned worktree invalid or branch mismatch",
                                    is_quota=False,
                                )

                            if accepted_ctrl:
                                raise SafeWorkerError(
                                    f"Spawned session {session_id} handed off to active {accepted_ctrl}",
                                    is_quota=False,
                                )
                            try:
                                self._verify_exec_task_still_active(
                                    task_id,
                                    swarm_id,
                                    member_name,
                                    task_seq=exec_task_seq,
                                    driver_session_id=session_id,
                                    worktree_path=valid_wt,
                                )
                                with self._lock:
                                    prev_h = handles_reg.get((swarm_id, member_name))
                                    prev_h_seq = int((prev_h or {}).get("task_seq") or 0) if isinstance(prev_h, dict) else 0
                                    if exec_task_seq == 0 or exec_task_seq >= prev_h_seq:
                                        handles_reg[(swarm_id, member_name)] = {
                                            "driver": "paseo",
                                            "driver_session_id": session_id,
                                            "worktree_path": valid_wt,
                                            "branch_name": valid_br,
                                            "repo_root": repo_root,
                                            "task_id": task_id,
                                            "task_seq": exec_task_seq,
                                            "provider_model": cur_exec_pm,
                                            "model_family": cur_exec_fam,
                                        }
                            except Exception:
                                hub_st_now = self._query_hub_member_state(swarm_id, member_name)
                                if pending_ctrl == "kill_worker" or hub_st_now == "killed":
                                    self._add_persisted_pending_target(swarm_id, member_name, base_target_rec)
                                    late_session_deleted = False
                                    try:
                                        self.paseo_driver.delete(session_id)
                                        with self._lock:
                                            s_ref_d = self._get_session_lifecycle(session_id)
                                            s_ref_d["deleted"] = True
                                            s_ref_d["stopped"] = True
                                        self._remove_persisted_pending_sid(swarm_id, member_name, session_id, driver="paseo")
                                        late_session_deleted = True
                                    except Exception:
                                        rem_p = self._get_persisted_pending_list(swarm_id, member_name)
                                        self._set_task_failure_meta(
                                            task_id,
                                            {
                                                "driver": "paseo",
                                                "driver_session_id": session_id,
                                                "worktree_path": valid_wt,
                                                "branch_name": valid_br,
                                                "data": {"executed_driver": "paseo", "pending_cleanup_targets": rem_p},
                                            },
                                        )
                                    if late_session_deleted:
                                        late_cleaned_wt_keys: List[str] = []
                                        late_cleaned_repo_brs: List[str] = []
                                        if (valid_wt or valid_br):
                                            wt_key_sp = f"{swarm_id}:{member_name}:{valid_wt or ''}:{repo_root}:{valid_br or ''}"
                                            late_step_prog: Dict[str, bool] = {"dir_cleaned": False, "branch_cleaned": False}
                                            try:
                                                GitWorktreeManager.cleanup_worktree(
                                                    repo_root,
                                                    worktree_path=valid_wt,
                                                    branch_name=valid_br,
                                                    swarm_id=swarm_id,
                                                    member_name=member_name,
                                                    strict=True,
                                                    progress_out=late_step_prog,
                                                )
                                                with self._lock:
                                                    self._cleaned_worktrees.add(wt_key_sp)
                                                if valid_wt:
                                                    late_cleaned_wt_keys.append(valid_wt)
                                                if valid_br:
                                                    late_cleaned_repo_brs.append(f"{repo_root}|{valid_br}")
                                                self._set_task_failure_meta(
                                                    task_id,
                                                    {
                                                        "driver": "paseo",
                                                        "data": {
                                                            "executed_driver": "paseo",
                                                            "deleted_session_ids": [session_id],
                                                            "cleaned_session_ids": [session_id],
                                                            "cleaned_worktree_keys": late_cleaned_wt_keys,
                                                            "cleaned_repo_branches": late_cleaned_repo_brs,
                                                            "pending_cleanup_targets": [],
                                                        },
                                                    },
                                                )
                                            except Exception as exc_late_wt:
                                                # 会话已删但工作树/分支部分或全部清理失败（含分支抛 TimeoutExpired / OSError）：严格按实际完成证据分离记录，未完项持久化无 ID 目标！
                                                l_dir_ok = bool(
                                                    valid_wt
                                                    and (late_step_prog.get("dir_cleaned") or getattr(exc_late_wt, "dir_cleaned", False))
                                                )
                                                l_br_ok = bool(
                                                    valid_br
                                                    and (late_step_prog.get("branch_cleaned") or getattr(exc_late_wt, "branch_cleaned", False))
                                                )
                                                if l_dir_ok and valid_wt:
                                                    late_cleaned_wt_keys.append(valid_wt)
                                                if l_br_ok and valid_br:
                                                    late_cleaned_repo_brs.append(f"{repo_root}|{valid_br}")
                                                rem_l_wt = None if l_dir_ok else valid_wt
                                                rem_l_br = None if l_br_ok else valid_br
                                                if rem_l_wt or rem_l_br:
                                                    late_wt_only = {
                                                        "driver": "cli",
                                                        "driver_session_id": "",
                                                        "worktree_path": rem_l_wt,
                                                        "branch_name": rem_l_br,
                                                        "repo_root": repo_root,
                                                        "task_seq": 0,
                                                        "origin_task_id": task_id,
                                                    }
                                                    self._add_persisted_pending_target(swarm_id, member_name, late_wt_only)
                                                rem_late_wt = self._get_persisted_pending_list(swarm_id, member_name)
                                                self._set_task_failure_meta(
                                                    task_id,
                                                    {
                                                        "worktree_path": rem_l_wt,
                                                        "branch_name": rem_l_br,
                                                        "data": {
                                                            "executed_driver": "paseo",
                                                            "deleted_session_ids": [session_id],
                                                            "cleaned_session_ids": [session_id],
                                                            "cleaned_worktree_keys": late_cleaned_wt_keys,
                                                            "cleaned_repo_branches": late_cleaned_repo_brs,
                                                            "pending_cleanup_targets": rem_late_wt,
                                                        },
                                                    },
                                                )
                                        else:
                                            self._set_task_failure_meta(
                                                task_id,
                                                {
                                                    "driver": "paseo",
                                                    "data": {
                                                        "executed_driver": "paseo",
                                                        "deleted_session_ids": [session_id],
                                                        "cleaned_session_ids": [session_id],
                                                        "cleaned_worktree_keys": [],
                                                        "cleaned_repo_branches": [],
                                                        "pending_cleanup_targets": [],
                                                    },
                                                },
                                            )
                                elif pending_ctrl == "stop_worker" or hub_st_now == "stopped":
                                    stopped_late_rec = {**base_target_rec, "stopped": True}
                                    self._add_persisted_pending_target(swarm_id, member_name, stopped_late_rec)
                                    with self._lock:
                                        prev_h_s = handles_reg.get((swarm_id, member_name))
                                        prev_s_seq = int((prev_h_s or {}).get("task_seq") or 0) if isinstance(prev_h_s, dict) else 0
                                        if exec_task_seq == 0 or exec_task_seq >= prev_s_seq:
                                            handles_reg[(swarm_id, member_name)] = {
                                                "driver": "paseo",
                                                "driver_session_id": session_id,
                                                "worktree_path": valid_wt,
                                                "branch_name": valid_br,
                                                "repo_root": repo_root,
                                                "task_id": task_id,
                                                "task_seq": exec_task_seq,
                                                "provider_model": cur_exec_pm,
                                                "model_family": cur_exec_fam,
                                            }
                                    try:
                                        self.paseo_driver.stop(session_id)
                                        with self._lock:
                                            self._get_session_lifecycle(session_id)["stopped"] = True
                                        rem_ps_ok = self._get_persisted_pending_list(swarm_id, member_name)
                                        self._set_task_failure_meta(
                                            task_id,
                                            {
                                                "driver": "paseo",
                                                "driver_session_id": session_id,
                                                "worktree_path": valid_wt,
                                                "branch_name": valid_br,
                                                "data": {
                                                    "executed_driver": "paseo",
                                                    "stopped_session_ids": [session_id],
                                                    "pending_cleanup_targets": rem_ps_ok,
                                                },
                                            },
                                        )
                                    except Exception:
                                        rem_ps = self._get_persisted_pending_list(swarm_id, member_name)
                                        self._set_task_failure_meta(
                                            task_id,
                                            {
                                                "driver": "paseo",
                                                "driver_session_id": session_id,
                                                "worktree_path": valid_wt,
                                                "branch_name": valid_br,
                                                "data": {"executed_driver": "paseo", "pending_cleanup_targets": rem_ps},
                                            },
                                        )
                                else:
                                    # 被新模型 B 等新执行代际取代：仅针对孤儿会话 session_id 单独 delete，绝不覆写 handles_reg 里的 B！
                                    try:
                                        self.paseo_driver.delete(session_id)
                                        with self._lock:
                                            s_ref_o = self._get_session_lifecycle(session_id)
                                            s_ref_o["deleted"] = True
                                            s_ref_o["stopped"] = True
                                        self._remove_persisted_pending_sid(swarm_id, member_name, session_id, driver="paseo")
                                        self._set_task_failure_meta(
                                            task_id,
                                            {"data": {"deleted_session_ids": [session_id], "cleaned_session_ids": [session_id]}},
                                        )
                                    except Exception:
                                        self._add_persisted_pending_target(swarm_id, member_name, base_target_rec)
                                        rem_o = self._get_persisted_pending_list(swarm_id, member_name)
                                        self._set_task_failure_meta(
                                            task_id,
                                            {"data": {"pending_cleanup_targets": rem_o}},
                                        )
                                raise
                        finally:
                            with self._lock:
                                self._inflight_spawns.pop((swarm_id, member_name, task_id), None)
                    session_established = True
                else:
                    # 唤醒前强制核验旧会话实际 cwd 与记录内多路径冲突（统一兼容 Paseo 0.22.3 PascalCase Cwd、小写 cwd、~ 展开及嵌套 workspace 路径）
                    insp = self.paseo_driver.inspect(session_id)
                    paseo_cli_home_wk = _resolve_paseo_cli_home(getattr(self.paseo_driver, "paseo_env", None))
                    old_cwd, old_cwd_conflict = _extract_paseo_cwd_and_conflict(insp, home_dir=paseo_cli_home_wk)
                    if (
                        old_cwd_conflict
                        or not old_cwd
                        or is_foreign_os_path(old_cwd)
                        or not os.path.isdir(old_cwd)
                        or os.path.realpath(old_cwd) != os.path.realpath(resolved_cwd)
                    ):
                        raise SafeWorkerError(
                            "CROSS_NODE_REPO_NOT_FOUND: existing session workspace unavailable or mismatch",
                            is_quota=False,
                        )
                    pre_paseo_status = str(insp.get("Status") or insp.get("status") or "").strip().lower()
                    pre_updated_at = str(insp.get("UpdatedAt") or insp.get("updatedAt") or "")
                    pre_last_usage = insp.get("LastUsage") if "LastUsage" in insp else insp.get("lastUsage")
                    if not is_shared_readonly:
                        for _pre_wt_try in range(2):
                            try:
                                pre_art_before_wake = GitWorktreeManager.collect_artifact(
                                    str(wt_path or resolved_cwd),
                                    base_commit=base_commit,
                                    strict=True,
                                )
                                pre_art_before_wake_valid = True
                                break
                            except Exception:
                                pre_art_before_wake_valid = False
                    session_established = True
                    # 真正调用驱动 wake 前在席位短锁内二次复核代际，并重置该会话的 stopped 标记以保证后续再次 stop 正常下发驱动！
                    with self._get_member_exec_lock(swarm_id, member_name):
                        self._verify_exec_task_still_active(
                            task_id,
                            swarm_id,
                            member_name,
                            task_seq=exec_task_seq,
                        )
                        w_res = self.paseo_driver.wake(session_id, prompt)
                        with self._lock:
                            handles_w, ctrl_w, _cp = self._ensure_spawn_handle_maps()
                            ctrl_w.pop((swarm_id, member_name), None)
                            s_life_w = self._get_session_lifecycle(session_id)
                            s_life_w["stopped"] = False
                            s_life_w["deleted"] = False
                            prev_hw = handles_w.get((swarm_id, member_name))
                            prev_hw_seq = int((prev_hw or {}).get("task_seq") or 0) if isinstance(prev_hw, dict) else 0
                            if exec_task_seq == 0 or exec_task_seq >= prev_hw_seq:
                                handles_w[(swarm_id, member_name)] = {
                                    "driver": "paseo",
                                    "driver_session_id": session_id,
                                    "worktree_path": str(wt_path or resolved_cwd),
                                    "branch_name": None if is_scratch else branch_name,
                                    "repo_root": repo_root,
                                    "task_id": task_id,
                                    "task_seq": exec_task_seq,
                                }
                    if isinstance(w_res, dict):
                        wake_receipt = w_res
                    w_status = str(wake_receipt.get("status") or "").strip().lower()
                    if w_status not in ("sent", "queued"):
                        raise SafeWorkerError(
                            f"Paseo send receipt rejected (status={w_status or 'missing'})",
                            is_quota=False,
                        )

                # 先更新会话句柄，随后等待该 Turn 完成并流式推送 Diff 与日志快照
                self._report_progress(
                    task_id,
                    swarm_id,
                    member_name,
                    state="working",
                    driver_session_id=session_id,
                    worktree_path=str(wt_path) if wt_path else None,
                )
                eff_dir = str(wt_path or resolved_cwd)
                pre_ts_num = _parse_paseo_ts(pre_updated_at)
                pre_usage_sig = json.dumps(pre_last_usage, sort_keys=True, default=str)
                pre_full_sig = f"{pre_updated_at}|{pre_usage_sig}"
                pre_was_running = pre_paseo_status in ("running", "starting", "busy", "pending")
                max_observed_ts_num: Optional[float] = pre_ts_num
                saw_ts_regression = False
                latched_failure_status: Optional[str] = "failed" if spawned_reconciled_failed else None
                old_turn_end: Optional[Tuple[Optional[float], str]] = None if pre_was_running else (pre_ts_num, pre_full_sig)
                new_turn_baseline_head_seq = pre_head_seq
                new_turn_baseline_art: Dict[str, Any] = dict(pre_art_before_wake)
                board_baseline_valid = not pre_was_running
                worktree_baseline_valid = (not pre_was_running) and pre_art_before_wake_valid
                current_turn_completions: List[Tuple[Optional[float], str]] = []

                def _record_insp_marker(insp_obj: Dict[str, Any]) -> None:
                    nonlocal max_observed_ts_num, saw_ts_regression, latched_failure_status, old_turn_end
                    nonlocal new_turn_baseline_head_seq, new_turn_baseline_art, board_baseline_valid, worktree_baseline_valid
                    if not isinstance(insp_obj, dict) or not insp_obj:
                        return
                    _insp_m_cwd, insp_m_conf = _extract_paseo_cwd_and_conflict(
                        insp_obj,
                        home_dir=_resolve_paseo_cli_home(getattr(self.paseo_driver, "paseo_env", None)),
                    )
                    if insp_m_conf:
                        if latched_failure_status is None:
                            latched_failure_status = "failed"
                        return
                    st_cur = str(insp_obj.get("Status") or insp_obj.get("status") or "").strip().lower()
                    is_arch_cur = bool(insp_obj.get("Archived") or insp_obj.get("archived"))
                    u_ts = str(insp_obj.get("UpdatedAt") or insp_obj.get("updatedAt") or "")
                    u_ts_num = _parse_paseo_ts(u_ts)
                    u_usg = insp_obj.get("LastUsage") if "LastUsage" in insp_obj else insp_obj.get("lastUsage")
                    u_usg_sig = json.dumps(u_usg, sort_keys=True, default=str)
                    sig = f"{u_ts}|{u_usg_sig}"

                    if u_ts_num is not None:
                        if max_observed_ts_num is not None and u_ts_num < max_observed_ts_num:
                            saw_ts_regression = True
                        else:
                            max_observed_ts_num = u_ts_num

                    if st_cur in ("failed", "error", "timeout"):
                        if latched_failure_status is None:
                            latched_failure_status = st_cur
                        return
                    if is_arch_cur or st_cur in ("stopped", "archived"):
                        return
                    if st_cur in ("running", "starting", "busy", "pending"):
                        return
                    if st_cur not in ("idle", "completed"):
                        return
                    if not u_ts and u_usg is None:
                        return

                    if old_turn_end is None:
                        # 发送前旧轮尚在 running：首次观测到的 idle/completed 是旧轮收尾基线，带重试刷新黑板与工作树基线；
                        # 若边界采集失败则将对应证据标记为不可信（绝不回退沿用发送前旧基线）
                        old_turn_end = (u_ts_num, sig)
                        for _rb_try in range(2):
                            try:
                                try:
                                    rb_boundary = self.client.read_board(
                                        swarm_id,
                                        since=new_turn_baseline_head_seq,
                                        limit=1,
                                        advance_cursor=False,
                                    )
                                except TypeError:
                                    rb_boundary = self.client.read_board(
                                        swarm_id,
                                        since=new_turn_baseline_head_seq,
                                        limit=1,
                                    )
                                new_turn_baseline_head_seq = max(
                                    new_turn_baseline_head_seq,
                                    int(rb_boundary.get("head") or 0),
                                )
                                board_baseline_valid = True
                                break
                            except Exception:
                                board_baseline_valid = False
                        if not is_shared_readonly:
                            for _wt_try in range(2):
                                try:
                                    new_turn_baseline_art = GitWorktreeManager.collect_artifact(
                                        eff_dir,
                                        base_commit=base_commit,
                                        strict=True,
                                    )
                                    worktree_baseline_valid = True
                                    break
                                except Exception:
                                    worktree_baseline_valid = False
                        return

                    base_ts_num, base_sig = old_turn_end
                    if sig == base_sig or sig == pre_full_sig:
                        return
                    if base_ts_num is not None and u_ts_num is not None:
                        if u_ts_num < base_ts_num:
                            saw_ts_regression = True
                            return
                        if u_ts_num == base_ts_num and u_usg_sig == base_sig.split("|", 1)[-1]:
                            return
                    if max_observed_ts_num is not None and u_ts_num is not None and u_ts_num < max_observed_ts_num:
                        saw_ts_regression = True
                        return
                    if any(prev_sig == sig for _pts, prev_sig in current_turn_completions):
                        return
                    current_turn_completions.append((u_ts_num, sig))

                prev_stream_logs_sig: Optional[Tuple[str, ...]] = None
                prev_stream_art_sig: Optional[Tuple[Any, ...]] = None

                def _stream_progress(rem_budget: Optional[float] = None) -> bool:
                    nonlocal prev_stream_logs_sig, prev_stream_art_sig
                    prog_t0 = time.monotonic()

                    def _rem_io(cap: float) -> Optional[float]:
                        if rem_budget is None:
                            return cap
                        left = float(rem_budget) - (time.monotonic() - prog_t0)
                        if left <= 0.0:
                            return None
                        return min(cap, max(0.05, left))

                    if self.paseo_driver and session_id:
                        insp_to = _rem_io(10.0)
                        if insp_to is None:
                            return False
                        try:
                            _record_insp_marker(self.paseo_driver.inspect(session_id, timeout=insp_to))
                        except Exception:
                            pass
                    cur_logs: List[str] = []
                    if self.paseo_driver and session_id:
                        log_to = _rem_io(15.0)
                        if log_to is None:
                            return False
                        try:
                            cur_logs = self.paseo_driver.fetch_log_tail(session_id, timeout=log_to)
                        except subprocess.TimeoutExpired:
                            return False
                    if rem_budget is not None and (time.monotonic() - prog_t0) >= float(rem_budget):
                        return False
                    cur_art = empty_art if is_shared_readonly else GitWorktreeManager.collect_artifact(eff_dir, base_commit=base_commit)
                    logs_sig = tuple(cur_logs)
                    art_sig = (
                        cur_art.get("head_commit"),
                        tuple(cur_art.get("changed_files") or ()),
                        cur_art.get("diff_patch"),
                    )
                    progressed = False
                    if prev_stream_logs_sig is None:
                        prev_stream_logs_sig = logs_sig
                    elif logs_sig != prev_stream_logs_sig:
                        prev_stream_logs_sig = logs_sig
                        progressed = True
                    if prev_stream_art_sig is None:
                        prev_stream_art_sig = art_sig
                    elif art_sig != prev_stream_art_sig:
                        prev_stream_art_sig = art_sig
                        progressed = True
                    self.client.push_artifact(
                        swarm_id,
                        member_name,
                        task_id=task_id,
                        head_commit=cur_art["head_commit"],
                        branch_name=None if is_scratch else branch_name,
                        worktree_path=eff_dir,
                        changed_files=cur_art["changed_files"],
                        diff_stat=cur_art["diff_stat"],
                        diff_patch=cur_art["diff_patch"],
                        log_tail=cur_logs,
                        state="working",
                    )
                    return progressed

                paseo_status = "idle"
                post_insp_after: Dict[str, Any] = {}
                is_queued_wake = (not is_spawn) and str(wake_receipt.get("status") or "").lower() == "queued"
                paseo_wall_timeout_sec, paseo_idle_sec = resolve_worker_turn_timeouts(
                    cur_exec_pm or str(eff_params.get("provider_model") or "codex/gpt-6.3-astra@max"),
                    reasoning_effort=eff_params.get("reasoning_effort"),
                    params=eff_params,
                )
                turn_wait_deadline = time.monotonic() + paseo_wall_timeout_sec
                if session_id and spawned_reconciled_failed:
                    paseo_status = "failed"
                elif session_id:
                    wait_kw = _filter_supported_kwargs(
                        self.paseo_driver.wait_until_idle,
                        {
                            "timeout_sec": paseo_wall_timeout_sec,
                            "idle_timeout_sec": paseo_idle_sec,
                            "on_progress": _stream_progress,
                            "readonly": is_shared_readonly,
                            "scratch_readonly": is_scratch,
                            "expect_queued_turn": (is_queued_wake and pre_was_running),
                            "on_inspect": _record_insp_marker,
                        },
                    )
                    paseo_status = self.paseo_driver.wait_until_idle(session_id, **wait_kw) or "idle"
                    if time.monotonic() >= turn_wait_deadline:
                        paseo_status = "timeout"
                    if paseo_status in ("failed", "error", "timeout") and latched_failure_status is None:
                        latched_failure_status = paseo_status

                    # 终态复核：若已捕获失败/超时则锁定失败不被后续无关 idle 抹掉；若最新 inspect 仍 running 则继续等到真实终态
                    if not is_spawn or paseo_status in ("stopped", "archived", "failed", "error", "timeout"):
                        while True:
                            try:
                                post_insp_after = self.paseo_driver.inspect(session_id)
                            except Exception:
                                post_insp_after = {}
                            _record_insp_marker(post_insp_after)
                            if latched_failure_status is not None:
                                paseo_status = latched_failure_status
                                break
                            latest_st = str(post_insp_after.get("Status") or post_insp_after.get("status") or "").strip().lower()
                            if latest_st in ("running", "starting", "busy", "pending"):
                                rem_wait = turn_wait_deadline - time.monotonic()
                                if paseo_status == "timeout" or rem_wait <= 0.05:
                                    paseo_status = "timeout"
                                    latched_failure_status = "timeout"
                                    break
                                re_wait_kw = _filter_supported_kwargs(
                                    self.paseo_driver.wait_until_idle,
                                    {
                                        "timeout_sec": rem_wait,
                                        "idle_timeout_sec": min(paseo_idle_sec, rem_wait),
                                        "on_progress": _stream_progress,
                                        "readonly": is_shared_readonly,
                                        "scratch_readonly": is_scratch,
                                        "on_inspect": _record_insp_marker,
                                    },
                                )
                                re_wait = self.paseo_driver.wait_until_idle(session_id, **re_wait_kw)
                                if re_wait in ("failed", "error", "timeout") and latched_failure_status is None:
                                    latched_failure_status = re_wait
                                if re_wait == "timeout":
                                    paseo_status = "timeout"
                                    break
                                paseo_status = latched_failure_status or re_wait or latest_st
                                continue
                            if latest_st:
                                paseo_status = latched_failure_status or latest_st
                            break
                    if latched_failure_status is not None:
                        paseo_status = latched_failure_status

                logs = self.paseo_driver.fetch_log_tail(session_id) if session_id else []
                # 仅检查非 Shell/User 命令行中的真实错误尾行，避免审查配额代码时 grep 命中自身关键字误判配额耗尽
                err_candidate_lines = [
                    ln for ln in logs[-6:]
                    if not ln.lstrip().startswith(("[Shell]", "[Terminal]", "[User]", "[matrix", "  #"))
                ]
                err_lines_text = "\n".join(
                    ln for ln in err_candidate_lines
                    if ln.lstrip().startswith(("[Error]", "Error:", "API Error"))
                )
                if err_lines_text and detect_quota_exhaustion(err_lines_text):
                    raise SafeWorkerError("Paseo worker hit quota limit", is_quota=True)
                if paseo_status in ("timeout", "running", "starting", "busy", "pending"):
                    raise SafeWorkerError(f"Paseo worker turn timed out (status={paseo_status})", is_quota=False)
                if paseo_status in ("failed", "error"):
                    bkind, smsg = classify_safe_worker_error(
                        driver="Paseo",
                        family=str(eff_params.get("model_family") or "unknown"),
                        raw_text=err_lines_text or "\n".join(err_candidate_lines),
                    )
                    if bkind == "quota":
                        raise SafeWorkerError(smsg, is_quota=True)
                    raise SafeWorkerError(f"{smsg} (status={paseo_status})", is_quota=False)
                if err_lines_text and detect_auth_error(err_lines_text):
                    raise SafeWorkerError("Paseo authentication required", is_quota=False)

                art: Dict[str, Any] = dict(empty_art)
                final_worktree_valid = False
                if not is_shared_readonly:
                    for _fin_wt_try in range(2):
                        try:
                            art = GitWorktreeManager.collect_artifact(
                                eff_dir,
                                base_commit=base_commit,
                                strict=True,
                            )
                            final_worktree_valid = True
                            break
                        except Exception:
                            final_worktree_valid = False
                    if not final_worktree_valid:
                        raise SafeWorkerError(
                            "Failed to collect final worktree artifact after Paseo turn completion",
                            is_quota=False,
                        )

                def _has_member_post_after_baseline(floor_seq: int = pre_head_seq) -> bool:
                    for _chk_try in range(2):
                        try:
                            try:
                                post_chk = self.client.read_board(swarm_id, since=floor_seq, advance_cursor=False)
                            except TypeError:
                                post_chk = self.client.read_board(swarm_id, since=floor_seq)
                            return any(
                                str(m.get("author")) == member_name and int(m.get("seq") or 0) > floor_seq
                                for m in (post_chk.get("messages") or [])
                            )
                        except Exception:
                            continue
                    return False

                is_archived_after = bool(post_insp_after.get("Archived") or post_insp_after.get("archived"))

                if saw_ts_regression:
                    raise SafeWorkerError(
                        "Paseo session timestamp regressed during turn verification",
                        is_quota=False,
                    )

                if (paseo_status in ("stopped", "archived") or is_archived_after) and (
                    not is_spawn or wake_receipt.get("status") == "queued"
                ):
                    chk_floor = new_turn_baseline_head_seq if is_queued_wake else pre_head_seq
                    can_trust_board = (not is_queued_wake) or board_baseline_valid
                    if (
                        (is_queued_wake and old_turn_end is None)
                        or (not can_trust_board)
                        or (not _has_member_post_after_baseline(chk_floor))
                    ):
                        raise SafeWorkerError(
                            f"Paseo worker {paseo_status} before completing turn",
                            is_quota=False,
                        )
                elif is_queued_wake:
                    # 严格先校验终态与旧轮终点已达成，排除旧轮结束前的发帖和文件改动，仅采信两端采集均成功的本轮归属证据
                    if paseo_status not in ("idle", "completed") or latched_failure_status is not None or old_turn_end is None:
                        raise SafeWorkerError(
                            f"Paseo queued wakeup did not reach clean idle terminal state (status={latched_failure_status or paseo_status})",
                            is_quota=False,
                        )
                    has_worktree_progress = (
                        worktree_baseline_valid
                        and final_worktree_valid
                        and (not is_shared_readonly)
                        and (
                            art["head_commit"] != new_turn_baseline_art.get("head_commit")
                            or art["changed_files"] != new_turn_baseline_art.get("changed_files")
                            or art["diff_patch"] != new_turn_baseline_art.get("diff_patch")
                        )
                    )
                    final_ts_raw = str(post_insp_after.get("UpdatedAt") or post_insp_after.get("updatedAt") or "")
                    final_ts_num = _parse_paseo_ts(final_ts_raw)
                    final_usg = post_insp_after.get("LastUsage") if "LastUsage" in post_insp_after else post_insp_after.get("lastUsage")
                    final_sig = f"{final_ts_raw}|{json.dumps(final_usg, sort_keys=True, default=str)}"
                    final_matches_new_completion = any(sig_c == final_sig for _tsc, sig_c in current_turn_completions)
                    final_at_peak_ts = (
                        max_observed_ts_num is None
                        or final_ts_num is None
                        or final_ts_num >= max_observed_ts_num
                    )
                    has_telemetry_progress = (
                        (bool(pre_updated_at) or pre_last_usage is not None)
                        and len(current_turn_completions) >= 1
                        and final_matches_new_completion
                        and final_at_peak_ts
                    )
                    has_board_post_progress = (
                        board_baseline_valid
                        and _has_member_post_after_baseline(new_turn_baseline_head_seq)
                    )
                    if not (
                        has_worktree_progress
                        or has_telemetry_progress
                        or has_board_post_progress
                    ):
                        raise SafeWorkerError(
                            "Paseo queued wakeup lacked turn completion evidence",
                            is_quota=False,
                        )
                with self._get_member_exec_lock(swarm_id, member_name):
                    self._verify_exec_task_still_active(
                        task_id,
                        swarm_id,
                        member_name,
                        task_seq=exec_task_seq,
                    )
                if not is_scratch and home_node and home_node != self.client.node_id and branch_name and art["changed_files"]:
                    sha = GitWorktreeManager.push_remote_branch(
                        eff_dir,
                        swarm_id=swarm_id,
                        member_name=member_name,
                        branch_name=str(branch_name),
                        push_lock=self._get_member_exec_lock(swarm_id, member_name),
                        pre_push_check=lambda: self._verify_exec_task_still_active(
                            task_id,
                            swarm_id,
                            member_name,
                            task_seq=exec_task_seq,
                        ),
                    )
                    if sha:
                        art["head_commit"] = sha

                self.client.push_artifact(
                    swarm_id,
                    member_name,
                    task_id=task_id,
                    head_commit=art["head_commit"],
                    branch_name=None if is_scratch else branch_name,
                    worktree_path=eff_dir,
                    changed_files=art["changed_files"],
                    diff_stat=art["diff_stat"],
                    diff_patch=art["diff_patch"],
                    log_tail=logs,
                )
                self._report_result(
                    task_id,
                    status="succeeded",
                    message=f"Paseo turn completed ({len(art['changed_files'])} files touched)",
                    driver="paseo",
                    driver_session_id=session_id,
                    worktree_path=eff_dir,
                    branch_name=None if is_scratch else branch_name,
                    head_commit=art["head_commit"],
                    last_seen_seq=adv_last_seen_seq,
                    member_state="waiting",
                )
                return
              except _PaseoSpawnFallbackToCli:
                pass

            # Fallback: 原生 CLI 驱动 + GitWorktreeManager
            exec_task_seq_cli = int(params.get("_task_seq") or 0)
            cur_cli_pm = str(eff_params.get("provider_model") or "codex/gpt-6.3-astra@max")
            cur_cli_fam = str(eff_params.get("model_family") or "")
            self._set_task_failure_meta(
                task_id,
                {"driver": "cli", "data": {"executed_driver": "cli"}},
            )
            with self._get_member_exec_lock(swarm_id, member_name):
                self._verify_exec_task_still_active(
                    task_id,
                    swarm_id,
                    member_name,
                    task_seq=exec_task_seq_cli,
                    strict_hub_seat=True,
                )
            wt_path = eff_params.get("worktree_path")
            if owns_isolated_ws and not wt_path:
                cli_seat_brs: Set[str] = set()
                for pt_cli_pre in self._get_persisted_pending_list(swarm_id, member_name):
                    if not isinstance(pt_cli_pre, dict):
                        continue
                    pt_c_rp = str(pt_cli_pre.get("repo_root") or "").strip()
                    if pt_c_rp and repo_root and not is_foreign_os_path(pt_c_rp) and not is_foreign_os_path(repo_root):
                        if os.path.realpath(pt_c_rp) != os.path.realpath(repo_root):
                            continue
                    pt_c_br = str(pt_cli_pre.get("branch_name") or "").strip()
                    if pt_c_br:
                        cli_seat_brs.add(pt_c_br)
                eff_cli_req_br = str(branch_name or f"swarm/{swarm_id}/{member_name}")
                # 与 Paseo 保持完全一致的基线优先级：base_branch 优先，其次 base_commit；新建分支严格防覆盖非本席位已有分支
                unified_base_ref = f"refs/heads/{base_branch}" if base_branch else (base_commit or "HEAD")
                wt_path, branch_name, detected_base = GitWorktreeManager.ensure_worktree(
                    resolved_cwd,
                    swarm_id=swarm_id,
                    member_name=member_name,
                    branch_name=eff_cli_req_br,
                    base_ref=unified_base_ref,
                    allow_existing_branch=(eff_cli_req_br in cli_seat_brs),
                )
                if (
                    not wt_path
                    or os.path.realpath(str(wt_path)) == os.path.realpath(resolved_cwd)
                    or not _is_worktree_registered(resolved_cwd, str(wt_path), expected_branch=str(branch_name or ""))
                ):
                    raise SafeWorkerError(
                        "CROSS_NODE_REPO_NOT_FOUND: CLI worktree invalid or branch mismatch",
                        is_quota=False,
                    )
                if not base_commit:
                    base_commit = detected_base

            eff_cwd = resolved_cwd if is_scratch else str(wt_path or resolved_cwd)
            # 若原本请求 Paseo 但本节点降级为 CLI 执行，传入的旧 driver_session_id 属于 Paseo，严禁串给 CLI resume，同时将其记入 Paseo 待清账本！
            incoming_sid_for_cli = str(eff_params.get("driver_session_id") or "").strip() or None
            if requested_driver == "paseo" or recorded_driver == "paseo":
                if incoming_sid_for_cli:
                    self._add_persisted_pending_target(
                        swarm_id,
                        member_name,
                        {
                            "driver": "paseo",
                            "driver_session_id": incoming_sid_for_cli,
                            "worktree_path": eff_cwd if (wt_path or is_scratch) else None,
                            "branch_name": None if is_scratch else branch_name,
                            "repo_root": repo_root,
                        },
                    )
                cli_resume_sid: Optional[str] = None
            else:
                cli_resume_sid = incoming_sid_for_cli
            # 无论原本请求 CLI 还是 Paseo 降级为 CLI，只要实际走 CLI 且有独立工作树/scratch/分支，统一在启动前预登记本地待清账本！
            if cli_resume_sid:
                self._add_persisted_pending_target(
                    swarm_id,
                    member_name,
                    {
                        "driver": "cli",
                        "driver_session_id": cli_resume_sid,
                        "worktree_path": eff_cwd if (wt_path or is_scratch) else None,
                        "branch_name": None if is_scratch else branch_name,
                        "repo_root": repo_root,
                        "task_seq": exec_task_seq_cli,
                        "provider_model": cur_cli_pm,
                        "model_family": cur_cli_fam,
                    },
                )
            elif wt_path or is_scratch or branch_name:
                self._add_persisted_pending_target(
                    swarm_id,
                    member_name,
                    {
                        "driver": "cli",
                        "driver_session_id": "",
                        "worktree_path": eff_cwd if (wt_path or is_scratch) else None,
                        "branch_name": None if is_scratch else branch_name,
                        "repo_root": repo_root,
                        "task_seq": exec_task_seq_cli,
                        "origin_task_id": task_id,
                    },
                )

            rem_before_cli = self._get_persisted_pending_list(swarm_id, member_name)
            self._set_task_failure_meta(
                task_id,
                {
                    "driver": "cli",
                    "driver_session_id": cli_resume_sid,
                    "worktree_path": eff_cwd if (wt_path or is_scratch) else None,
                    "branch_name": None if is_scratch else branch_name,
                    "data": {"executed_driver": "cli", "pending_cleanup_targets": rem_before_cli},
                },
            )
            cli_wall_timeout_sec, cli_idle_timeout_sec = resolve_worker_turn_timeouts(
                cur_cli_pm,
                reasoning_effort=eff_params.get("reasoning_effort"),
                params=eff_params,
            )
            cli_extra_timeout_kw: Dict[str, Any] = {
                "timeout_sec": cli_wall_timeout_sec,
                "idle_timeout_sec": cli_idle_timeout_sec,
                "cwd_is_dedicated_worktree": bool(
                    ws_mode_val in ("worktree", "branch") and wt_path and not is_shared_readonly
                ),
            }
            if "_activity_poll_interval_sec" in eff_params and eff_params.get("_activity_poll_interval_sec") is not None:
                cli_extra_timeout_kw["activity_poll_interval_sec"] = float(eff_params["_activity_poll_interval_sec"])
            if "_activity_watch_paths" in eff_params and isinstance(eff_params.get("_activity_watch_paths"), list):
                cli_extra_timeout_kw["activity_watch_paths"] = list(eff_params["_activity_watch_paths"])

            all_cli_turn_kw: Dict[str, Any] = {
                "swarm_id": swarm_id,
                "member_name": member_name,
                "provider_model": cur_cli_pm,
                "cwd": eff_cwd,
                "prompt": prompt,
                "session_id": cli_resume_sid,
                "role": role_val,
                "reasoning_effort": eff_params.get("reasoning_effort"),
                "scratch_readonly": is_scratch,
                "ephemeral": (
                    bool(eff_params["ephemeral"])
                    if "ephemeral" in eff_params and eff_params.get("ephemeral") is not None
                    else None
                ),
                "launch_lock": self._get_member_exec_lock(swarm_id, member_name),
                "pre_launch_check": lambda: self._verify_exec_task_still_active(
                    task_id,
                    swarm_id,
                    member_name,
                    task_seq=exec_task_seq_cli,
                    strict_hub_seat=True,
                ),
                "on_popen": lambda p: self._register_cli_popen(swarm_id, member_name, p, task_id=task_id),
                "on_popen_exit": lambda p: self._unregister_cli_popen(swarm_id, member_name, task_id=task_id, popen_obj=p),
                **cli_extra_timeout_kw,
            }
            filtered_cli_kw = _filter_supported_kwargs(DirectCliWorkerDriver.run_turn, all_cli_turn_kw)
            turn_res = DirectCliWorkerDriver.run_turn(**filtered_cli_kw)
            cli_sid_val = str(turn_res.get("driver_session_id") or "").strip() or None
            session_established = bool(cli_sid_val)
            if cli_sid_val:
                cli_cwd_is_main_repo = bool(
                    eff_cwd
                    and repo_root
                    and not is_foreign_os_path(eff_cwd)
                    and not is_foreign_os_path(repo_root)
                    and os.path.realpath(eff_cwd) == os.path.realpath(repo_root)
                )
                cli_valid_wt = eff_cwd if ((wt_path or is_scratch) and not (not owns_isolated_ws and cli_cwd_is_main_repo)) else None
                cli_target_rec = {
                    "driver": "cli",
                    "driver_session_id": cli_sid_val,
                    "worktree_path": cli_valid_wt,
                    "branch_name": None if not owns_isolated_ws else branch_name,
                    "repo_root": repo_root,
                    "workspace_mode": ws_mode_val,
                    "task_seq": exec_task_seq_cli,
                    "provider_model": cur_cli_pm,
                    "model_family": cur_cli_fam,
                    "origin_task_id": task_id,
                }
                self._add_persisted_pending_target(swarm_id, member_name, cli_target_rec)
                rem_after_cli = self._get_persisted_pending_list(swarm_id, member_name)
                self._set_task_failure_meta(
                    task_id,
                    {
                        "driver": "cli",
                        "driver_session_id": cli_sid_val,
                        "worktree_path": cli_valid_wt,
                        "branch_name": None if not owns_isolated_ws else branch_name,
                        "data": {"executed_driver": "cli", "pending_cleanup_targets": rem_after_cli},
                    },
                )
            if turn_res["quota_exhausted"] or turn_res["returncode"] != 0:
                bkind, smsg = classify_safe_worker_error(
                    driver="CLI",
                    family=str(turn_res.get("family") or "unknown"),
                    returncode=turn_res.get("returncode"),
                    raw_text=str(turn_res.get("raw_output") or ""),
                )
                raise SafeWorkerError(smsg, is_quota=(bkind == "quota" or bool(turn_res["quota_exhausted"])))

            # 代发回板与远端分支推送均在实际发起发帖/git push 瞬间与控制任务串行核验席位归属
            self._auto_relay_if_silent(
                swarm_id,
                member_name,
                pre_head_seq,
                str(turn_res.get("summary") or ""),
                task_id=task_id,
                task_seq=exec_task_seq_cli,
            )

            if is_shared_readonly:
                art = dict(empty_art)
            else:
                cli_art_ok = False
                art = dict(empty_art)
                for _cli_wt_try in range(2):
                    try:
                        art = GitWorktreeManager.collect_artifact(eff_cwd, base_commit=base_commit, strict=True)
                        cli_art_ok = True
                        break
                    except Exception:
                        cli_art_ok = False
                if not cli_art_ok:
                    raise SafeWorkerError(
                        "Failed to collect final worktree artifact after CLI turn completion",
                        is_quota=False,
                    )
            if not is_scratch and home_node and home_node != self.client.node_id and branch_name and art["changed_files"]:
                sha = GitWorktreeManager.push_remote_branch(
                    eff_cwd,
                    swarm_id=swarm_id,
                    member_name=member_name,
                    branch_name=str(branch_name),
                    push_lock=self._get_member_exec_lock(swarm_id, member_name),
                    pre_push_check=lambda: self._verify_exec_task_still_active(
                        task_id,
                        swarm_id,
                        member_name,
                        task_seq=exec_task_seq_cli,
                    ),
                )
                if sha:
                    art["head_commit"] = sha

            self.client.push_artifact(
                swarm_id,
                member_name,
                task_id=task_id,
                head_commit=art["head_commit"],
                branch_name=None if is_scratch else branch_name,
                worktree_path=eff_cwd,
                changed_files=art["changed_files"],
                diff_stat=art["diff_stat"],
                diff_patch=art["diff_patch"],
                log_tail=turn_res["log_tail"],
            )
            self._report_result(
                task_id,
                status="succeeded",
                message="CLI turn completed",
                driver="cli",
                driver_session_id=turn_res["driver_session_id"],
                worktree_path=eff_cwd,
                branch_name=None if is_scratch else branch_name,
                head_commit=art["head_commit"],
                last_seen_seq=adv_last_seen_seq,
                member_state="waiting",
            )
        except Exception:
            self._unregister_cli_popen(swarm_id, member_name, task_id=task_id)
            if created_new_scratch and not session_established:
                if self._has_unconfirmed_cli_popen(swarm_id, member_name):
                    # 该任务（或成员）CLI 子进程仍存活或状态未知时，严禁提前删除其正在使用的 scratch 目录，必须保留目录与待清账本！
                    sc_pending_rec = {
                        "driver": "cli",
                        "driver_session_id": "",
                        "worktree_path": resolved_cwd,
                        "branch_name": None,
                        "repo_root": "",
                        "task_seq": 0,
                        "origin_task_id": task_id,
                    }
                    self._add_persisted_pending_target(swarm_id, member_name, sc_pending_rec)
                    self._set_task_failure_meta(
                        task_id,
                        {
                            "driver": "cli",
                            "worktree_path": resolved_cwd,
                            "branch_name": None,
                            "data": {
                                "executed_driver": "cli",
                                "pending_cleanup_targets": self._get_persisted_pending_list(swarm_id, member_name),
                            },
                        },
                    )
                else:
                    cleanup_scratch_dir(
                        resolved_cwd,
                        expected_swarm_id=swarm_id,
                        expected_member=member_name,
                    )
                    if not Path(resolved_cwd).exists():
                        with self._get_pending_ledger_lock(swarm_id, member_name):
                            kept_no_sc = [
                                x
                                for x in self._get_persisted_pending_list(swarm_id, member_name)
                                if str(x.get("worktree_path") or "").strip() != str(resolved_cwd).strip()
                            ]
                            self._save_persisted_pending_list(swarm_id, member_name, kept_no_sc)
            raise
        finally:
            self._unregister_cli_popen(swarm_id, member_name, task_id=task_id)
            self._unregister_active(swarm_id, member_name, task_id=task_id)

    def _report_result(self, task_id: str, **payload: Any) -> None:
        if payload.get("status") == "succeeded":
            self._pop_task_failure_meta(task_id)
        try:
            self.client.request(
                "POST",
                f"/ingest/v1/swarm/daemon/tasks/{task_id}/result",
                payload=payload,
            )
        except SwarmApiError as exc:
            logger.error("Failed to report result for task %s: %s", task_id, exc)

    def poll_once(self, timeout_sec: float = 20.0) -> int:
        now_mono = time.monotonic()
        catalog: Optional[List[Dict[str, Any]]] = None
        local_repos: Optional[List[str]] = None
        if (now_mono - self._last_catalog_sync) >= 120.0:
            catalog = probe_local_models()
            local_repos = discover_local_repos()
            self._last_catalog_sync = now_mono

        if (now_mono - self._last_quota_sync) >= 300.0:
            self._last_quota_sync = now_mono
            self._trigger_quota_sync_async(force_refresh_paseo=False)

        if (now_mono - self._last_metrics_sync) >= self._metrics_interval_sec:
            self.report_host_metrics_once()

        resp = self.client.request(
            "POST",
            "/ingest/v1/swarm/daemon/poll",
            payload={
                "timeout_sec": round(min(max(timeout_sec, 0.0), 24.0), 2),
                "active_members": self._snapshot_active_members(),
                "catalog": catalog,
                "paseo_ready": self.is_paseo_ready(),
                "local_repos": local_repos,
                "daemon_version": "0.1.0",
            },
            timeout=timeout_sec + 12.0,
        )
        if resp.get("refresh_quotas"):
            self._last_quota_sync = time.monotonic()
            self._trigger_quota_sync_async(force_refresh_paseo=True)

        tasks = resp.get("tasks") or []
        for task in tasks:
            t = threading.Thread(
                target=self.execute_task,
                args=(task,),
                name=f"swarm-task-{task.get('task_id')}",
                daemon=True,
            )
            t.start()
        return len(tasks)

    def run_forever(self, poll_timeout_sec: float = 20.0) -> int:
        logger.info(
            "matrix-swarmd started on node=%s hub=%s paseo=%s",
            self.client.node_id,
            self.client.hub_url,
            self.paseo_driver.paseo_bin if self.is_paseo_ready() else "native-cli(auto)",
        )

        def _metrics_loop() -> None:
            while not self._stop_event.is_set():
                self.report_host_metrics_once()
                self._stop_event.wait(self._metrics_interval_sec)

        threading.Thread(target=_metrics_loop, name="swarmd-metrics-hb", daemon=True).start()

        backoff = 2.0
        while not self._stop_event.is_set():
            try:
                self.poll_once(timeout_sec=poll_timeout_sec)
                backoff = 2.0
            except SwarmApiError as exc:
                logger.warning("Hub poll error (%s), retrying in %.1fs", exc, backoff)
                self._stop_event.wait(backoff)
                backoff = min(backoff * 1.8, 30.0)
            except Exception:
                logger.exception("Unexpected error in matrix-swarmd loop")
                self._stop_event.wait(5.0)
        logger.info("matrix-swarmd stopped cleanly")
        return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Matrix Swarm Node User-Space Supervisor Daemon")
    parser.add_argument("--hub-url", default=None)
    parser.add_argument("--token", default=None)
    parser.add_argument("--node-id", default=None)
    parser.add_argument("--once", action="store_true", help="Poll once and exit (for testing/diagnostics)")
    parser.add_argument("--poll-timeout", type=float, default=20.0)
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    try:
        client = MatrixSwarmClient(
            hub_url=args.hub_url,
            token=args.token,
            node_id=args.node_id,
        )
    except ValueError as exc:
        sys.stderr.write(f"matrix-swarmd config error: {exc}\n")
        return 1

    daemon = MatrixSwarmDaemon(client)

    def _on_signal(_signum: int, _frame: Any) -> None:
        daemon.stop()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    if args.once:
        daemon.poll_once(timeout_sec=min(args.poll_timeout, 2.0))
        return 0

    return daemon.run_forever(poll_timeout_sec=args.poll_timeout)


if __name__ == "__main__":
    sys.exit(main())
