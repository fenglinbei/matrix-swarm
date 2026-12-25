#!/usr/bin/env python3
"""Matrix Swarm 跨会话/跨模型（Gemini / Claude / Codex）MCP Server 与 CLI（零第三方依赖，兼容 Python 3.8+）。"""

from __future__ import annotations

import argparse
from datetime import datetime
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any, BinaryIO, Dict, List, Optional, Sequence, Tuple
import urllib.error
import urllib.parse
import urllib.request

if __package__:
    from .matrix_lease import DEFAULT_HUB_URL, _has_proxy_env, discover_config  # noqa: E402
else:
    try:
        from matrix_swarm.sdk.matrix_lease import DEFAULT_HUB_URL, _has_proxy_env, discover_config  # noqa: E402
    except ImportError:
        _HERE = str(Path(__file__).resolve().parent)
        if _HERE not in sys.path:
            sys.path.insert(0, _HERE)
        from matrix_lease import DEFAULT_HUB_URL, _has_proxy_env, discover_config  # noqa: E402

DEFAULT_HTTP_TIMEOUT_SEC = 32.0
LONG_POLL_SLICE_SEC = 24.0

_DEFAULT_MODELS_BY_FAMILY: Dict[str, List[str]] = {
    "claude": [
        "claude-opus-5-6@max",
        "claude-opus-5-6@xhigh",
        "claude-opus-5-6@high",
        "claude-opus-5-6@medium",
        "claude-opus-5-6@low",
        "claude-opus-5-5@max",
        "claude-opus-5-5@xhigh",
        "claude-opus-5-5@high",
        "claude-opus-5-5@medium",
        "claude-opus-5-5@low",
    ],
    "codex": [
        "gpt-6.3-astra@max",
        "gpt-6.3-astra@ultra",
        "gpt-6.3-astra@xhigh",
        "gpt-6.3-astra@high",
        "gpt-6.3-astra@medium",
        "gpt-6.3-astra@low",
    ],
    "gemini": [
        "gemini-4-neon-xhigh",
        "gemini-4-neon-high",
        "gemini-4-neon-medium",
        "gemini-4-neon-low",
        "gemini-4-carbon-high",
        "gemini-4-carbon-medium",
        "gemini-4-carbon-low",
        "gemini-helium-xhigh",
        "gemini-helium-high",
        "gemini-helium-medium",
        "gemini-helium-low",
    ],
}

VALID_REASONING_TIERS = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")


def split_provider_model_and_effort(
    provider_model: str,
    explicit_effort: Optional[str] = None,
) -> Tuple[str, str, str, Optional[str]]:
    """解析 `provider/model@tier` 或带挡位后缀的 AGY 模型名，返回 `(clean_provider_model, model_slug, family, effort)`。

    遵循五模型高强度默认挡位：GPT-6.3-Astra 默认 `max`，Claude Opus 5.5 默认 `max`，Neon/Helium 默认 `xhigh`，Carbon 默认 `high`。
    """
    raw = (provider_model or "codex/gpt-6.3-astra@max").strip()
    prov_part = ""
    model_part = raw
    if "/" in raw:
        p0, m0 = raw.split("/", 1)
        prov_part = p0.strip().lower()
        model_part = m0.strip()

    at_tier: Optional[str] = None
    for sep in ("@", ":"):
        if sep in model_part:
            b0, t0 = model_part.rsplit(sep, 1)
            t_clean = t0.strip().lower()
            if t_clean in ("extra", "extra-high"):
                t_clean = "xhigh"
            if t_clean in VALID_REASONING_TIERS:
                model_part = b0.strip()
                at_tier = t_clean
            break

    eff_override = (explicit_effort or "").strip().lower() or None
    if eff_override in ("extra", "extra-high"):
        eff_override = "xhigh"
    if eff_override and eff_override not in VALID_REASONING_TIERS:
        eff_override = None

    chosen_tier = eff_override or at_tier
    low_all = f"{prov_part}/{model_part}".lower()

    if any(k in low_all for k in ("antigravity", "gemini", "neon", "carbon", "helium", "hydrogen", "agy")):
        m_low = model_part.lower()
        if m_low in ("", "default", "neon", "gemini-4-neon", "gemini-neon"):
            t = chosen_tier if chosen_tier in ("low", "medium", "high", "xhigh") else "xhigh"
            slug = f"gemini-4-neon-{t}"
            return f"antigravity/{slug}", slug, "gemini", t
        if m_low.startswith(("gemini-4-neon-", "neon-")):
            emb = m_low.rsplit("-", 1)[-1]
            t = chosen_tier if chosen_tier in ("low", "medium", "high", "xhigh") else (emb if emb in ("low", "medium", "high", "xhigh") else "xhigh")
            slug = f"gemini-4-neon-{t}"
            return f"antigravity/{slug}", slug, "gemini", t
        if m_low in ("carbon", "gemini-4-carbon", "gemini-carbon") or m_low.startswith(("gemini-4-carbon-", "carbon-")):
            emb = m_low.rsplit("-", 1)[-1] if "-" in m_low else "high"
            if chosen_tier in ("xhigh", "max", "ultra", "persistent"):
                t = "high"
            elif chosen_tier in ("low", "medium", "high"):
                t = chosen_tier
            else:
                t = emb if emb in ("low", "medium", "high") else "high"
            slug = f"gemini-4-carbon-{t}"
            return f"antigravity/{slug}", slug, "gemini", t
        if m_low in ("helium", "gemini-helium", "gemini-4-helium") or m_low.startswith(("gemini-helium-", "helium-")):
            emb = m_low.rsplit("-", 1)[-1] if "-" in m_low else "xhigh"
            if chosen_tier in ("max", "ultra", "persistent"):
                t = "xhigh"
            elif chosen_tier in ("low", "medium", "high", "xhigh"):
                t = chosen_tier
            else:
                t = emb if emb in ("low", "medium", "high", "xhigh") else "xhigh"
            slug = f"gemini-helium-{t}"
            return f"antigravity/{slug}", slug, "gemini", t
        slug = model_part if model_part and model_part != "default" else "gemini-4-neon-xhigh"
        return f"antigravity/{slug}", slug, "gemini", chosen_tier or "xhigh"

    if any(k in low_all for k in ("claude", "anthropic", "opus", "sonnet", "fable", "haiku")):
        m_cl = model_part.lower()
        if m_cl in ("", "default", "opus", "opus5.6", "opus-5.6"):
            slug = "claude-opus-5-6"
        elif m_cl in ("opus5.5", "opus-5.5"):
            slug = "claude-opus-5-5"
        else:
            slug = model_part
        t_claude = chosen_tier
        if t_claude in ("ultra", "persistent"):
            t_claude = "max"
        if not t_claude and ("opus-5-6" in slug.lower() or "opus-5-5" in slug.lower()):
            t_claude = "max"
        clean_pm = f"claude/{slug}" if slug else "claude"
        return clean_pm, slug, "claude", t_claude

    slug = "gpt-6.3-astra" if model_part.lower() in ("", "default", "astra", "astra6.3", "6.3-astra") else model_part
    t_codex = chosen_tier
    if not t_codex and "6.3-astra" in slug.lower():
        t_codex = "max"
    clean_pm = f"codex/{slug}" if slug else "codex"
    return clean_pm, slug, "codex", t_codex


def filter_whitelist_models_for_family(family: str, raw_ids: Sequence[str]) -> List[str]:
    """仅保留五大白名单底座模型（Opus 5.5 / 6.3 Astra / Carbon / Neon / Helium）并展开标准推理挡位。"""
    norm_ids = [str(x).strip().lower() for x in raw_ids if str(x).strip()]
    if family == "codex":
        has_63_astra = any(
            m == "gpt-6.3-astra" or m.startswith("gpt-6.3-astra@")
            for m in norm_ids
        )
        return list(_DEFAULT_MODELS_BY_FAMILY["codex"]) if has_63_astra else []
    if family == "claude":
        has_opus_56 = any(
            m in ("claude-opus-5-6", "claude-opus-5-6[1m]") or m.startswith("claude-opus-5-6@")
            for m in norm_ids
        )
        has_opus_55 = any(
            m in ("claude-opus-5-5", "claude-opus-5-5[1m]") or m.startswith("claude-opus-5-5@")
            for m in norm_ids
        )
        out_c: List[str] = []
        if has_opus_56:
            out_c.extend([m for m in _DEFAULT_MODELS_BY_FAMILY["claude"] if "opus-5-6" in m])
        if has_opus_55:
            out_c.extend([m for m in _DEFAULT_MODELS_BY_FAMILY["claude"] if "opus-5-5" in m])
        return out_c
    if family == "gemini":
        out: List[str] = []
        if any("neon" in m for m in norm_ids):
            out.extend([m for m in _DEFAULT_MODELS_BY_FAMILY["gemini"] if "neon" in m])
        if any("carbon" in m for m in norm_ids):
            out.extend([m for m in _DEFAULT_MODELS_BY_FAMILY["gemini"] if "carbon" in m])
        if any("helium" in m for m in norm_ids):
            out.extend([m for m in _DEFAULT_MODELS_BY_FAMILY["gemini"] if "helium" in m])
        return out
    return [str(x).strip() for x in raw_ids if str(x).strip()]


class SwarmApiError(RuntimeError):
    """封装 Hub 返回的 HTTP 状态码与结构化错误详情。"""

    def __init__(self, status_code: int, message: str, detail: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


class MatrixSwarmClient:
    """面向 /ingest/v1/swarm/* 的零依赖 HTTP 客户端（自动读取 ~/.config/matrix-agent/config.toml）。"""

    def __init__(
        self,
        hub_url: Optional[str] = None,
        token: Optional[str] = None,
        node_id: Optional[str] = None,
        config_paths: Optional[Sequence[Path]] = None,
    ) -> None:
        resolved_hub, resolved_token, resolved_node = discover_config(
            hub_url=hub_url,
            token=token,
            node_id=node_id,
            config_paths=config_paths,
        )
        if not resolved_hub:
            resolved_hub = (os.environ.get("MATRIX_HUB_URL") or DEFAULT_HUB_URL).strip() or DEFAULT_HUB_URL
        if not resolved_token:
            raise ValueError(
                "未配置 MATRIX_TOKEN / MATRIX_NODE_TOKEN（或 ~/.matrix-swarm/local-node-token / ~/.config/matrix-agent/config.toml 中的 token）"
            )
        self.hub_url = resolved_hub.rstrip("/")
        self.token = resolved_token
        self.node_id = resolved_node
        self._direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._proxy_opener = urllib.request.build_opener()

    def _open_with_direct_first(self, req: urllib.request.Request, timeout: float) -> str:
        try:
            with self._direct_opener.open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, OSError):
            if not _has_proxy_env():
                raise
            with self._proxy_opener.open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")

    def request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        query: Optional[Dict[str, Any]] = None,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
    ) -> Dict[str, Any]:
        url = f"{self.hub_url}{path}"
        if query:
            clean_q = {k: str(v) for k, v in query.items() if v is not None and v != ""}
            if clean_q:
                url = f"{url}?{urllib.parse.urlencode(clean_q)}"

        body: Optional[bytes] = None
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "matrix-swarm-sdk/0.2.0",
        }
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
        try:
            raw = self._open_with_direct_first(req, timeout=timeout)
            return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            err_raw = exc.read().decode("utf-8", errors="replace")
            detail: Any = err_raw
            msg = f"HTTP {exc.code}"
            try:
                parsed = json.loads(err_raw)
                detail = parsed.get("detail", parsed)
                if isinstance(detail, dict) and detail.get("message"):
                    msg = str(detail["message"])
                elif isinstance(detail, str):
                    msg = detail
                else:
                    msg = json.dumps(detail, ensure_ascii=False)
            except ValueError:
                if err_raw:
                    msg = f"HTTP {exc.code}: {err_raw[:240]}"
            raise SwarmApiError(exc.code, msg, detail=detail) from exc
        except urllib.error.URLError as exc:
            raise SwarmApiError(0, f"无法连接 Matrix Hub ({self.hub_url}): {exc}") from exc

    def list_models(self, node_id: Optional[str] = None) -> Dict[str, Any]:
        return self.request("GET", "/ingest/v1/swarm/models", query={"node_id": node_id})

    def sync_models(self, items: List[Dict[str, Any]], replace_all: bool = True) -> Dict[str, Any]:
        return self.request(
            "POST",
            "/ingest/v1/swarm/models",
            payload={"items": items, "replace_all": replace_all},
        )

    def get_quotas(self, home_node: Optional[str] = None, repo_root: str = "") -> Dict[str, Any]:
        return self.request(
            "GET",
            "/ingest/v1/quotas",
            query={"home_node": home_node, "repo_root": repo_root},
        )

    def sync_quotas(self, items: List[Dict[str, Any]], source: str = "cli") -> Dict[str, Any]:
        return self.request(
            "POST",
            "/ingest/v1/quotas/sync",
            payload={"items": items, "source": source},
        )

    def refresh_quotas(self) -> Dict[str, Any]:
        return self.request("POST", "/ingest/v1/quotas/refresh", payload={})

    def resolve_workgroup(
        self,
        *,
        swarm_id: Optional[str] = None,
        query: str = "",
        project: str = "",
        repo_root: str = "",
    ) -> Dict[str, Any]:
        return self.request(
            "GET",
            "/ingest/v1/swarm/resolve",
            query={
                "swarm_id": swarm_id,
                "query": query,
                "project": project,
                "repo_root": repo_root,
            },
        )

    def join_workgroup(self, **kwargs: Any) -> Dict[str, Any]:
        return self.request("POST", "/ingest/v1/swarm/join", payload=kwargs)

    def takeover_swarm(self, swarm_id: str, **kwargs: Any) -> Dict[str, Any]:
        return self.request(
            "POST",
            f"/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/takeover",
            payload=kwargs,
        )

    def create_swarm(self, **kwargs: Any) -> Dict[str, Any]:
        return self.request("POST", "/ingest/v1/swarm", payload=kwargs)

    def list_swarms(self, status: str = "active", project: Optional[str] = None) -> Dict[str, Any]:
        return self.request("GET", "/ingest/v1/swarm", query={"status": status, "project": project})

    def get_swarm(
        self,
        swarm_id: str,
        include_patches: bool = False,
        *,
        compact: bool = False,
        verbose: bool = False,
        include_retired: Optional[bool] = None,
        member: Optional[str] = None,
        member_offset: int = 0,
        max_compact_bytes: Optional[int] = None,
    ) -> Dict[str, Any]:
        query: Dict[str, Any] = {"include_patches": "true" if include_patches else "false"}
        if compact:
            query["compact"] = "true"
        if verbose:
            query["verbose"] = "true"
        if include_retired is not None:
            query["include_retired"] = "true" if include_retired else "false"
        if member:
            query["member"] = member
        if member_offset and int(member_offset) > 0:
            query["member_offset"] = int(member_offset)
        if max_compact_bytes is not None and int(max_compact_bytes) > 0:
            query["max_compact_bytes"] = int(max_compact_bytes)
        return self.request(
            "GET",
            f"/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}",
            query=query,
        )

    def update_swarm(self, swarm_id: str, **kwargs: Any) -> Dict[str, Any]:
        return self.request("PATCH", f"/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}", payload=kwargs)

    def channel_op(self, swarm_id: str, **kwargs: Any) -> Dict[str, Any]:
        return self.request(
            "POST",
            f"/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/channels",
            payload=kwargs,
        )

    def add_member(self, swarm_id: str, **kwargs: Any) -> Dict[str, Any]:
        return self.request(
            "POST",
            f"/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/members",
            payload=kwargs,
        )

    def update_member(self, swarm_id: str, member_name: str, **kwargs: Any) -> Dict[str, Any]:
        return self.request(
            "PATCH",
            f"/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/members/{urllib.parse.quote(member_name)}",
            payload=kwargs,
        )

    def member_action(self, swarm_id: str, member_name: str, **kwargs: Any) -> Dict[str, Any]:
        return self.request(
            "POST",
            f"/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/members/{urllib.parse.quote(member_name)}/action",
            payload=kwargs,
        )

    def push_artifact(self, swarm_id: str, member_name: str, **kwargs: Any) -> Dict[str, Any]:
        return self.request(
            "POST",
            f"/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/members/{urllib.parse.quote(member_name)}/artifact",
            payload=kwargs,
        )

    def report_task_progress(self, task_id: str, **kwargs: Any) -> Dict[str, Any]:
        return self.request(
            "POST",
            f"/ingest/v1/swarm/daemon/tasks/{urllib.parse.quote(task_id)}/progress",
            payload=kwargs,
        )

    def post_message(
        self,
        swarm_id: str,
        *,
        text: str,
        author: str = "coordinator",
        channel: str = "main",
        kind: str = "post",
        coordinator_epoch: Optional[int] = None,
        task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"author": author, "channel": channel, "text": text, "kind": kind}
        if coordinator_epoch is not None:
            payload["coordinator_epoch"] = int(coordinator_epoch)
        if task_id:
            payload["task_id"] = str(task_id)
        return self.request(
            "POST",
            f"/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/messages",
            payload=payload,
        )

    def compact_swarm(
        self,
        swarm_id: str,
        *,
        summary: str,
        author: str = "coordinator",
        channel: str = "main",
        coordinator_epoch: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"summary": summary, "author": author, "channel": channel}
        if coordinator_epoch is not None:
            payload["coordinator_epoch"] = int(coordinator_epoch)
        return self.request(
            "POST",
            f"/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/compact",
            payload=payload,
        )

    def read_board(
        self,
        swarm_id: str,
        *,
        since: int = 0,
        seq: Optional[int] = None,
        pin_seq: Optional[int] = None,
        channel: Optional[str] = None,
        member_name: Optional[str] = None,
        coordinator_epoch: Optional[int] = None,
        limit: int = 80,
        max_bytes: int = 24576,
        full: bool = False,
        advance_cursor: bool = True,
        mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        query: Dict[str, Any] = {
            "since": since,
            "seq": seq,
            "channel": channel,
            "member_name": member_name,
            "limit": limit,
            "max_bytes": max_bytes,
            "full": "true" if full else "false",
        }
        if pin_seq is not None and int(pin_seq) > 0:
            query["pin_seq"] = int(pin_seq)
        if not advance_cursor:
            query["advance_cursor"] = "false"
        if coordinator_epoch is not None:
            query["coordinator_epoch"] = int(coordinator_epoch)
        if mode:
            query["mode"] = str(mode)
        return self.request(
            "GET",
            f"/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/messages",
            query=query,
        )

    def wait_board(
        self,
        swarm_id: str,
        *,
        member_name: str = "coordinator",
        since: int = 0,
        mentions_only: bool = True,
        channel: Optional[str] = None,
        wait_sec: float = 300.0,
        max_bytes: int = 24576,
        full: bool = False,
        coordinator_epoch: Optional[int] = None,
    ) -> Dict[str, Any]:
        """自动串联 <=24s 分段长轮询直至命中唤醒消息或达到总等待时长（兼容 Nginx 60s 网关超时）。"""
        deadline = time.monotonic() + max(0.0, float(wait_sec))
        last_resp: Dict[str, Any] = {
            "woke": False,
            "swarm_id": swarm_id,
            "head": since,
            "trigger_messages": [],
            "messages": [],
        }
        while True:
            remaining = deadline - time.monotonic()
            slice_sec = min(LONG_POLL_SLICE_SEC, max(0.0, remaining))
            req_payload: Dict[str, Any] = {
                "member_name": member_name,
                "since": since,
                "mentions_only": mentions_only,
                "channel": channel,
                "timeout_sec": round(slice_sec, 2),
                "max_bytes": max_bytes,
                "full": full,
            }
            if coordinator_epoch is not None:
                req_payload["coordinator_epoch"] = int(coordinator_epoch)
            last_resp = self.request(
                "POST",
                f"/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/wait",
                payload=req_payload,
                timeout=slice_sec + 10.0,
            )
            if (
                last_resp.get("woke")
                or last_resp.get("coordinator_superseded")
                or last_resp.get("promoted_to_coordinator")
                or (deadline - time.monotonic()) <= 0.05
            ):
                return last_resp


_PROXY_ENV_VARS: Tuple[str, ...] = (
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
)
_PROXY_WITH_NOPROXY_VARS: Tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)
_PROXY_KEY_FAMILIES: Tuple[Tuple[str, str], ...] = (
    ("HTTP_PROXY", "http_proxy"),
    ("HTTPS_PROXY", "https_proxy"),
    ("ALL_PROXY", "all_proxy"),
)
_INTERNAL_DEAD_PROXY_ENV_KEY = "_MATRIX_DEAD_PROXY_KEYS"
_INTERNAL_PROXY_CANDIDATES_ENV_KEY = "_MATRIX_LOOPBACK_PROXY_CANDIDATES"
_SAFE_NO_PROXY_RE = re.compile(r"^[A-Za-z0-9._:*,\-/]+$")


def strip_internal_matrix_env(env: Dict[str, str]) -> Dict[str, str]:
    """剥离仅用于进程内传递状态的 _MATRIX_* 内部标记键，避免泄露给外部子进程环境。"""
    return {str(k): str(v) for k, v in env.items() if not str(k).startswith("_MATRIX_")}


def is_safe_loopback_proxy_url(proxy_url: str) -> bool:
    """严格校验代理 URL 是否为无账号密码、无路径查询参数与控制字符的纯本机回环地址。"""
    raw = str(proxy_url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00", '"', "'", " ", "\t")):
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
        scheme = (parsed.scheme or "").strip().lower()
        if scheme not in ("http", "https", "socks5", "socks5h"):
            return False
        if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
            return False
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port
    except ValueError:
        return False
    if host not in ("127.0.0.1", "localhost", "::1") or not port or port < 1 or port > 65535:
        return False
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False
    return True


def _is_loopback_url_candidate(proxy_url: str) -> bool:
    raw = str(proxy_url or "").strip()
    if not raw:
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
        host = (parsed.hostname or "").strip().lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _probe_loopback_proxy_url(proxy_url: str, timeout_sec: float = 0.25) -> Optional[bool]:
    """检查代理 URL 是否指向无凭据本机回环端口且当前正在监听：回环返回 True/False，非回环外部代理返回 None。"""
    raw = str(proxy_url or "").strip()
    if not raw:
        return None
    if not _is_loopback_url_candidate(raw):
        return None
    if not is_safe_loopback_proxy_url(raw):
        return False
    parsed = urllib.parse.urlsplit(raw)
    host = (parsed.hostname or "").strip().lower()
    port = int(parsed.port or 0)
    connect_host = "::1" if host == "::1" else "127.0.0.1"
    try:
        with socket.create_connection((connect_host, port), timeout=timeout_sec):
            return True
    except OSError:
        return False


def _scan_shell_rc_loopback_proxies(home: Optional[Path] = None) -> Dict[str, List[str]]:
    """从 ~/.bashrc / ~/.zshrc / ~/.profile 按顺序提取所有声明的本机回环代理候选（逐条保留供独立探活）。"""
    eff_home = home if home is not None else Path.home()
    proxy_re = re.compile(
        r"""^\s*(?:export\s+)?(HTTPS_PROXY|HTTP_PROXY|ALL_PROXY|https_proxy|http_proxy|all_proxy)\s*=\s*['"]?((?:https?|socks5h?)://(?:127\.0\.0\.1|localhost|\[::1\]):\d+/?)['"]?\s*(?:#.*)?$"""
    )
    discovered: Dict[str, List[str]] = {}
    for rc_name in (".bashrc", ".zshrc", ".profile"):
        rc_path = eff_home / rc_name
        if not rc_path.is_file():
            continue
        try:
            for line in rc_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                m = proxy_re.match(line)
                if m:
                    key_name = m.group(1)
                    url_val = m.group(2).rstrip("/")
                    discovered.setdefault(key_name, []).append(url_val)
        except OSError:
            continue
    return discovered


def resolve_live_proxy_env(base_env: Optional[Dict[str, str]] = None) -> Tuple[Dict[str, str], bool, bool]:
    """逐端点解析并实时探活本机代理环境变量，返回 (resolved_env, has_active_proxy, had_dead_loopback_proxy)。

    - 对 base_env 及 shell rc 中的每个代理端点逐一独立探活，绝不因其中一个端点存活而放行另一个死端口；
    - 若显式配置的某个协议（如 HTTPS_PROXY）指向死回环端口，剔除该死地址并在 _MATRIX_DEAD_PROXY_KEYS 记录待清空键，绝不用 HTTP_PROXY 静默掩盖；
    - 保留冷启动传入的 _MATRIX_DEAD_PROXY_KEYS 标记，确保 discover_paseo_env 过滤死代理后 Paseo spawn 仍能显式下发 `--env KEY=` 清空旧环境。
    """
    src_env = dict(base_env if base_env is not None else os.environ)
    env = dict(src_env)
    no_proxy_parts = ["127.0.0.1", "localhost", "192.168.0.0/16", "100.64.0.0/10"]
    hub_cand = str(src_env.get("MATRIX_HUB_URL") or os.environ.get("MATRIX_HUB_URL") or DEFAULT_HUB_URL).strip()
    if hub_cand:
        try:
            hub_host = (urllib.parse.urlsplit(hub_cand).hostname or "").strip().lower()
            if hub_host and hub_host not in no_proxy_parts and _SAFE_NO_PROXY_RE.fullmatch(hub_host):
                no_proxy_parts.append(hub_host)
        except ValueError:
            pass
    default_no_proxy = ",".join(no_proxy_parts)
    if not env.get("NO_PROXY") and not env.get("no_proxy"):
        env["NO_PROXY"] = default_no_proxy
        env["no_proxy"] = default_no_proxy
    elif env.get("NO_PROXY") and not env.get("no_proxy"):
        env["no_proxy"] = env["NO_PROXY"]
    elif env.get("no_proxy") and not env.get("NO_PROXY"):
        env["NO_PROXY"] = env["no_proxy"]

    dead_keys: set[str] = {
        k.strip()
        for k in str(src_env.get(_INTERNAL_DEAD_PROXY_ENV_KEY) or "").split(",")
        if k.strip() in _PROXY_ENV_VARS
    }
    saved_loopback_candidates: Dict[str, str] = {}
    raw_saved_cands = str(src_env.get(_INTERNAL_PROXY_CANDIDATES_ENV_KEY) or "").strip()
    if raw_saved_cands:
        try:
            parsed_cands = json.loads(raw_saved_cands)
            if isinstance(parsed_cands, dict):
                for ck, cv in parsed_cands.items():
                    if ck in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY") and is_safe_loopback_proxy_url(str(cv or "")):
                        saved_loopback_candidates[str(ck)] = str(cv).strip()
        except ValueError:
            pass

    for pk in _PROXY_ENV_VARS:
        env.pop(pk, None)

    probe_cache: Dict[str, Optional[bool]] = {}

    def _cached_probe(u: str) -> Optional[bool]:
        if u not in probe_cache:
            probe_cache[u] = _probe_loopback_proxy_url(u)
        return probe_cache[u]

    kept_by_family: Dict[str, str] = {}
    explicit_dead_families: set[str] = set()
    had_any_input_key = False

    for up_k, low_k in _PROXY_KEY_FAMILIES:
        chosen_val = ""
        fam_saw_dead = False
        fam_had_explicit_input = False
        for cand_k in (up_k, low_k):
            raw_v = str(src_env.get(cand_k) or "").strip()
            if not raw_v:
                continue
            had_any_input_key = True
            fam_had_explicit_input = True
            if is_safe_loopback_proxy_url(raw_v):
                saved_loopback_candidates[up_k] = raw_v
            if any(ch in raw_v for ch in ("\r", "\n", "\x00")):
                fam_saw_dead = True
                continue
            st = _cached_probe(raw_v)
            if st is True or st is None:
                if not chosen_val:
                    chosen_val = raw_v
            else:
                fam_saw_dead = True
        # 若冷启动时仅通过环境变量提供了安全回环代理且当时离线（paseo_env 已剔除明文键），每轮重探保留的安全候选以支持代理恢复后自动热愈
        if not fam_had_explicit_input and up_k in saved_loopback_candidates:
            had_any_input_key = True
            cand_saved_u = saved_loopback_candidates[up_k]
            if _cached_probe(cand_saved_u) is True:
                chosen_val = cand_saved_u
            else:
                fam_saw_dead = True
        if chosen_val:
            kept_by_family[up_k] = chosen_val
            dead_keys.discard(up_k)
            dead_keys.discard(low_k)
        elif fam_saw_dead:
            explicit_dead_families.add(up_k)
            dead_keys.add(up_k)
            dead_keys.add(low_k)

    def _persist_internal_proxy_markers() -> None:
        if saved_loopback_candidates:
            env[_INTERNAL_PROXY_CANDIDATES_ENV_KEY] = json.dumps(
                saved_loopback_candidates,
                sort_keys=True,
                separators=(",", ":"),
            )
        else:
            env.pop(_INTERNAL_PROXY_CANDIDATES_ENV_KEY, None)
        if dead_keys:
            env[_INTERNAL_DEAD_PROXY_ENV_KEY] = ",".join(sorted(dead_keys))
        else:
            env.pop(_INTERNAL_DEAD_PROXY_ENV_KEY, None)

    # 若当前环境中未找到任何可用代理，回退逐条扫描 shell rc（倒序优先最新配置，跳过死端口继续探测其余候选）
    if not kept_by_family:
        discovered = _scan_shell_rc_loopback_proxies()
        for up_k, low_k in _PROXY_KEY_FAMILIES:
            merged_cands = [
                *(discovered.get(low_k) or []),
                *(discovered.get(up_k) or []),
            ]
            if not merged_cands:
                continue
            chosen_rc = ""
            rc_saw_dead = False
            for cand_u in reversed(merged_cands):
                if _cached_probe(cand_u) is True:
                    chosen_rc = cand_u
                    break
                rc_saw_dead = True
            if chosen_rc:
                kept_by_family[up_k] = chosen_rc
                explicit_dead_families.discard(up_k)
                dead_keys.discard(up_k)
                dead_keys.discard(low_k)
            elif rc_saw_dead:
                explicit_dead_families.add(up_k)
                dead_keys.add(up_k)
                dead_keys.add(low_k)

    if kept_by_family:
        # 恢复存活时清理此前“全死兜底展开”留下的未显式配置协议键，仅保留真实显式配置且仍探活失败的协议在 dead_keys 中
        for up_k_chk, low_k_chk in _PROXY_KEY_FAMILIES:
            if up_k_chk not in kept_by_family and up_k_chk not in explicit_dead_families:
                dead_keys.discard(up_k_chk)
                dead_keys.discard(low_k_chk)
        # 仅在另一侧协议未显式配死时做 HTTP <-> HTTPS 镜像补齐，绝不用活 HTTP 掩盖显式配死的 HTTPS
        if "HTTP_PROXY" in kept_by_family and "HTTPS_PROXY" not in kept_by_family and "HTTPS_PROXY" not in explicit_dead_families:
            kept_by_family["HTTPS_PROXY"] = kept_by_family["HTTP_PROXY"]
            dead_keys.discard("HTTPS_PROXY")
            dead_keys.discard("https_proxy")
        elif "HTTPS_PROXY" in kept_by_family and "HTTP_PROXY" not in kept_by_family and "HTTP_PROXY" not in explicit_dead_families:
            kept_by_family["HTTP_PROXY"] = kept_by_family["HTTPS_PROXY"]
            dead_keys.discard("HTTP_PROXY")
            dead_keys.discard("http_proxy")

        for up_k, low_k in _PROXY_KEY_FAMILIES:
            if up_k in kept_by_family:
                env[up_k] = kept_by_family[up_k]
                env[low_k] = kept_by_family[up_k]

        _persist_internal_proxy_markers()
        return env, True, bool(dead_keys)

    if dead_keys:
        dead_keys.update(_PROXY_ENV_VARS)
        _persist_internal_proxy_markers()
        return env, False, True

    _persist_internal_proxy_markers()
    return env, False, False


def resolve_safe_loopback_proxy_controls(
    base_env: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[str, str], List[str]]:
    """提取允许写入持久化配置文件与命令行 `--env` 的无凭据存活本机回环代理键值及需显式置空的失效代理键。"""
    resolved_env, _has_active, _had_dead = resolve_live_proxy_env(base_env)
    safe_kv: Dict[str, str] = {}
    for pk in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        pval = str(resolved_env.get(pk) or "").strip()
        if pval and is_safe_loopback_proxy_url(pval):
            safe_kv[pk] = pval
    if safe_kv:
        for nk in ("NO_PROXY", "no_proxy"):
            nval = str(resolved_env.get(nk) or "").strip()
            if nval and _SAFE_NO_PROXY_RE.fullmatch(nval):
                safe_kv[nk] = nval

    raw_dead = {
        k.strip()
        for k in str(resolved_env.get(_INTERNAL_DEAD_PROXY_ENV_KEY) or "").split(",")
        if k.strip() in _PROXY_ENV_VARS
    }
    ordered_clear = [
        pk
        for pk in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
        if pk in raw_dead and pk not in safe_kv
    ]
    return safe_kv, ordered_clear


def discover_local_proxy_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """为 systemd --user 守护进程自动补齐本机活跃回环代理（如 127.0.0.1:24421），防 Google OAuth 超时。"""
    resolved, _has_active, _had_dead = resolve_live_proxy_env(base_env)
    return resolved


def discover_agy_cli_env(
    base_env: Optional[Dict[str, str]] = None,
    *,
    force_file_storage: bool = False,
) -> Dict[str, str]:
    """构建仅用于 Antigravity CLI (`agy`) 的子进程环境变量（代理 + 可选文件凭证开关）。

    - 不修改通用 discover_local_proxy_env()，避免影响其他 CLI 或桌面环境；
    - 严格尊重显式设置的 AGY_CLI_FORCE_FILE_TOKEN_STORAGE（含 "0"）；
    - 无头 systemd 服务请在 unit 中显式配置 Environment=AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1。
    """
    env = discover_local_proxy_env(base_env)
    if force_file_storage and "AGY_CLI_FORCE_FILE_TOKEN_STORAGE" not in env:
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    return env


_CODEX_HOME_SYNC_LOCK = threading.Lock()
_SAFE_CODEX_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{3,127}$")
_TOML_SECTION_HEADER_RE = re.compile(r"^\[([^\]]+)\]\s*(?:#.*)?$")
_TOML_PROJECT_HEADER_RE = re.compile(r'^\[projects\."((?:[^"\\]|\\.)*)"\]\s*(?:#.*)?$')
_MAX_ISOLATED_CODEX_TRUSTED_PROJECTS = 128


def _escape_toml_basic_str(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"')


def _unescape_toml_basic_str(val: str) -> str:
    return re.sub(r'\\(["\\])', r"\1", val)


def is_swarm_codex_home_isolation_enabled(base_env: Optional[Dict[str, str]] = None) -> bool:
    """是否启用后台受管 Codex Worker 的独立 CODEX_HOME 隔离（默认开启，防止污染个人 Codex App 会话列表）。"""
    env = base_env if base_env is not None else os.environ
    raw = str(env.get("MATRIX_SWARM_ISOLATE_CODEX_HOME") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def get_swarm_codex_home(base_env: Optional[Dict[str, str]] = None) -> Path:
    """返回跨平台后台受管 Codex Worker 专用 CODEX_HOME 路径（支持 MATRIX_SWARM_CODEX_HOME 覆盖）。"""
    env = base_env if base_env is not None else os.environ
    explicit = str(env.get("MATRIX_SWARM_CODEX_HOME") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    if os.name == "nt" or sys.platform.startswith("win"):
        local_app = str(env.get("LOCALAPPDATA") or "").strip()
        base_dir = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        return base_dir / "MatrixAIHub" / "codex-swarm-home"
    return Path.home() / ".local" / "share" / "MatrixAIHub" / "codex-swarm-home"


def _atomic_write_private_bytes(target: Path, payload: bytes) -> None:
    """以 0o600 权限原子写入敏感配置/凭证文件（拒绝符号链接目标）。"""
    if target.is_symlink():
        target.unlink()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    try:
        os.chmod(str(tmp_path), 0o600)
    except OSError:
        pass
    os.replace(str(tmp_path), str(target))
    try:
        os.chmod(str(target), 0o600)
    except OSError:
        pass


def _extract_codex_auth_identity(auth_path: Path) -> Tuple[str, str]:
    """提取 auth.json 账号主体指纹（不含明文密钥），用于区分用户切换账号与后台同账号 OAuth 刷新。"""
    try:
        raw = auth_path.read_text(encoding="utf-8")
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            return ("", "")
        tokens = obj.get("tokens") if isinstance(obj.get("tokens"), dict) else {}
        acct = str(
            tokens.get("account_id")
            or obj.get("account_id")
            or obj.get("email")
            or obj.get("auth_mode")
            or ""
        ).strip()
        api_key = str(obj.get("OPENAI_API_KEY") or "").strip()
        key_fp = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16] if api_key else ""
        return (acct, key_fp)
    except (OSError, ValueError, TypeError):
        return ("", "")


def build_isolated_codex_config_toml(
    user_toml_text: str,
    *,
    existing_isolated_toml: str = "",
    python_exe: Optional[str] = None,
    swarm_script: Optional[Path] = None,
    trusted_paths: Sequence[str] = (),
) -> str:
    """从个人 ~/.codex/config.toml 提取模型/Provider/项目信任，剥离桌面插件与无关重型 MCP，仅挂载 matrix_swarm。"""
    cleaned_user = re.sub(
        r"(?ms)^# BEGIN MATRIX_SWARM_MCP\r?\n.*?^# END MATRIX_SWARM_MCP\r?\n?",
        "",
        user_toml_text or "",
    )

    top_lines: List[str] = []
    kept_sections: List[Tuple[str, List[str]]] = []
    extracted_mcp_lines: List[str] = []
    trusted_project_order: List[str] = []
    trusted_project_blocks: Dict[str, List[str]] = {}

    cur_header: Optional[str] = None
    cur_raw_header_line = ""
    cur_lines: List[str] = []

    def _flush_section() -> None:
        nonlocal cur_header, cur_raw_header_line, cur_lines, extracted_mcp_lines
        if cur_header is None:
            return
        sec = cur_header.strip()
        proj_m = _TOML_PROJECT_HEADER_RE.match(cur_raw_header_line.strip())
        if sec == "mcp_servers.matrix_swarm":
            if not extracted_mcp_lines:
                extracted_mcp_lines = [cur_raw_header_line, *cur_lines]
        elif proj_m is not None:
            p_key = _unescape_toml_basic_str(proj_m.group(1))
            if p_key:
                if p_key not in trusted_project_blocks:
                    trusted_project_order.append(p_key)
                trusted_project_blocks[p_key] = [cur_raw_header_line, *[ln for ln in cur_lines if ln.strip()]]
        elif (
            sec == "tui"
            or sec.startswith("tui.")
            or sec == "marketplaces"
            or sec.startswith("marketplaces.")
            or sec == "plugins"
            or sec.startswith("plugins.")
            or sec == "mcp_servers"
            or sec.startswith("mcp_servers.")
        ):
            pass
        else:
            kept_sections.append((cur_raw_header_line, [ln for ln in cur_lines]))
        cur_header = None
        cur_raw_header_line = ""
        cur_lines = []

    for raw_ln in cleaned_user.splitlines():
        stripped = raw_ln.strip()
        m_sec = _TOML_SECTION_HEADER_RE.match(stripped)
        if m_sec is not None:
            _flush_section()
            cur_header = m_sec.group(1)
            cur_raw_header_line = stripped
            cur_lines = []
            continue
        if cur_header is None:
            if stripped:
                top_lines.append(raw_ln.rstrip())
        else:
            cur_lines.append(raw_ln.rstrip())
    _flush_section()

    # 继承隔离目录已登记过的历史动态信任目录（带上限防无限膨胀）
    if existing_isolated_toml:
        ex_proj_key: Optional[str] = None
        for ex_ln in existing_isolated_toml.splitlines():
            ex_s = ex_ln.strip()
            pm2 = _TOML_PROJECT_HEADER_RE.match(ex_s)
            if pm2 is not None:
                ex_proj_key = _unescape_toml_basic_str(pm2.group(1))
                if ex_proj_key and ex_proj_key not in trusted_project_blocks:
                    trusted_project_order.append(ex_proj_key)
                    trusted_project_blocks[ex_proj_key] = [
                        f'[projects."{_escape_toml_basic_str(ex_proj_key)}"]',
                        'trust_level = "trusted"',
                    ]
                continue
            if _TOML_SECTION_HEADER_RE.match(ex_s):
                ex_proj_key = None

    # 将本次 Worker 的目标工作区/仓库/Worktree 根目录自动标记为 trusted，确保 Codex 必定加载 matrix_swarm MCP
    for raw_tp in trusted_paths:
        tp_s = str(raw_tp or "").strip()
        if not tp_s or is_foreign_os_path(tp_s):
            continue
        candidates_tp = [os.path.abspath(tp_s)]
        try:
            real_tp = os.path.realpath(tp_s)
            if real_tp and real_tp not in candidates_tp:
                candidates_tp.append(real_tp)
        except OSError:
            pass
        for norm_tp in candidates_tp:
            if norm_tp in trusted_project_blocks:
                trusted_project_order = [k for k in trusted_project_order if k != norm_tp]
            trusted_project_order.append(norm_tp)
            trusted_project_blocks[norm_tp] = [
                f'[projects."{_escape_toml_basic_str(norm_tp)}"]',
                'trust_level = "trusted"',
            ]

    if len(trusted_project_order) > _MAX_ISOLATED_CODEX_TRUSTED_PROJECTS:
        keep_keys = set(trusted_project_order[-_MAX_ISOLATED_CODEX_TRUSTED_PROJECTS:])
        trusted_project_order = [k for k in trusted_project_order if k in keep_keys]

    # 优先使用显式传入的 python_exe/swarm_script；否则沿用用户 config.toml 里的 matrix_swarm 段或当前 SDK 路径
    eff_py = (python_exe or "").strip()
    eff_script = swarm_script.resolve() if isinstance(swarm_script, Path) else None
    if not eff_py and not eff_script and extracted_mcp_lines:
        mcp_body = "\n".join([ln for ln in extracted_mcp_lines if ln.strip()])
        managed_block = f"# BEGIN MATRIX_SWARM_MCP\n{mcp_body}\n# END MATRIX_SWARM_MCP"
    else:
        resolved_py = eff_py or sys.executable or "python3"
        resolved_script = str(eff_script or Path(__file__).resolve())
        is_win = sys.platform.startswith("win") or os.name == "nt"
        py_flags = ["-I", "-B", "-X", "utf8"] if is_win else ["-I", "-B"]
        mcp_args = [*py_flags, resolved_script, "mcp", "--agent-kind", "codex"]
        toml_args = ", ".join(f'"{_escape_toml_basic_str(a)}"' for a in mcp_args)
        managed_block = (
            "# BEGIN MATRIX_SWARM_MCP\n"
            "[mcp_servers.matrix_swarm]\n"
            f'command = "{_escape_toml_basic_str(resolved_py)}"\n'
            f"args = [{toml_args}]\n"
            "# END MATRIX_SWARM_MCP"
        )

    out_chunks: List[str] = []
    if top_lines:
        out_chunks.append("\n".join(top_lines))
    for sec_hdr, sec_body in kept_sections:
        trimmed_body = "\n".join(sec_body).strip()
        out_chunks.append(f"{sec_hdr}\n{trimmed_body}" if trimmed_body else sec_hdr)
    for p_key in trusted_project_order:
        blk = trusted_project_blocks.get(p_key)
        if blk:
            out_chunks.append("\n".join(blk))
    out_chunks.append(managed_block)
    return "\n\n".join(out_chunks).rstrip() + "\n"


def ensure_swarm_codex_home(
    *,
    base_env: Optional[Dict[str, str]] = None,
    user_codex_home: Optional[Path] = None,
    trusted_paths: Sequence[str] = (),
    python_exe: Optional[str] = None,
    swarm_script: Optional[Path] = None,
) -> Optional[str]:
    """确保后台受管 Codex Worker 拥有独立 0o700 CODEX_HOME，并幂等原子同步 auth.json 与精简 config.toml。"""
    if not is_swarm_codex_home_isolation_enabled(base_env):
        return None
    env = base_env if base_env is not None else os.environ
    target_dir = get_swarm_codex_home(env)
    if target_dir.is_symlink():
        raise RuntimeError(f"Refusing symlinked swarm CODEX_HOME: {target_dir}")

    explicit_user_dir = str(env.get("MATRIX_USER_CODEX_HOME") or "").strip()
    src_dir = (
        user_codex_home
        if user_codex_home is not None
        else (Path(explicit_user_dir).expanduser() if explicit_user_dir else (Path.home() / ".codex"))
    )

    with _CODEX_HOME_SYNC_LOCK:
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(str(target_dir), 0o700)
        except OSError:
            pass

        # 防护：若用户显式将 MATRIX_SWARM_CODEX_HOME 指向个人 ~/.codex 本身，则绝不覆盖裁剪个人 config.toml
        try:
            if src_dir.exists() and os.path.realpath(str(target_dir)) == os.path.realpath(str(src_dir)):
                return str(target_dir)
        except OSError:
            pass

        # 1. 原子同步 auth.json：用户新登录/切号时立即覆盖；若同账号后台刚做过 OAuth 刷新 (dst 更新) 则保留新 Token
        src_auth = src_dir / "auth.json"
        dst_auth = target_dir / "auth.json"
        if src_auth.is_file() and not src_auth.is_symlink():
            need_auth_sync = not dst_auth.is_file() or dst_auth.is_symlink()
            if not need_auth_sync:
                try:
                    src_mtime = src_auth.stat().st_mtime
                    dst_mtime = dst_auth.stat().st_mtime
                    if src_mtime > dst_mtime:
                        need_auth_sync = True
                    else:
                        src_id = _extract_codex_auth_identity(src_auth)
                        dst_id = _extract_codex_auth_identity(dst_auth)
                        if src_id != ("", "") and src_id != dst_id:
                            need_auth_sync = True
                except OSError:
                    need_auth_sync = True
            if need_auth_sync:
                try:
                    _atomic_write_private_bytes(dst_auth, src_auth.read_bytes())
                except OSError:
                    pass

        # 2. 幂等生成精简版 config.toml（仅在内容变化时落盘，避免高并发无谓写盘）
        src_cfg = src_dir / "config.toml"
        dst_cfg = target_dir / "config.toml"
        user_toml = ""
        if src_cfg.is_file() and not src_cfg.is_symlink():
            try:
                user_toml = src_cfg.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                user_toml = ""
        existing_iso_toml = ""
        if dst_cfg.is_file() and not dst_cfg.is_symlink():
            try:
                existing_iso_toml = dst_cfg.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                existing_iso_toml = ""
        desired_toml = build_isolated_codex_config_toml(
            user_toml,
            existing_isolated_toml=existing_iso_toml,
            python_exe=python_exe,
            swarm_script=swarm_script,
            trusted_paths=trusted_paths,
        )
        if desired_toml != existing_iso_toml or dst_cfg.is_symlink() or not dst_cfg.is_file():
            _atomic_write_private_bytes(dst_cfg, desired_toml.encode("utf-8"))

        # 3. 同步 models_cache.json 加速冷启动（跳过符号链接，仅缺失或源文件更新时拷贝）
        src_mc = src_dir / "models_cache.json"
        dst_mc = target_dir / "models_cache.json"
        if src_mc.is_file() and not src_mc.is_symlink():
            try:
                if (not dst_mc.is_file()) or dst_mc.is_symlink() or src_mc.stat().st_mtime > dst_mc.stat().st_mtime:
                    _atomic_write_private_bytes(dst_mc, src_mc.read_bytes())
            except OSError:
                pass

    return str(target_dir)


def cleanup_swarm_codex_session(
    session_id: str,
    *,
    base_env: Optional[Dict[str, str]] = None,
) -> int:
    """在 kill_worker 时安全清理隔离 codex-swarm-home 内对应 CLI 会话的 rollout 文件（绝不触碰个人 ~/.codex）。"""
    sid = str(session_id or "").strip()
    if not sid or not _SAFE_CODEX_SESSION_ID_RE.match(sid):
        return 0
    if not is_swarm_codex_home_isolation_enabled(base_env):
        return 0
    env = base_env if base_env is not None else os.environ
    iso_dir = get_swarm_codex_home(env)
    if iso_dir.is_symlink() or not iso_dir.is_dir():
        return 0
    user_dir = Path(str(env.get("MATRIX_USER_CODEX_HOME") or "").strip() or (Path.home() / ".codex")).expanduser()
    try:
        if user_dir.exists() and os.path.realpath(str(iso_dir)) == os.path.realpath(str(user_dir)):
            return 0
    except OSError:
        return 0

    sessions_root = iso_dir / "sessions"
    if sessions_root.is_symlink() or not sessions_root.is_dir():
        return 0

    removed = 0
    suffix = f"-{sid}.jsonl"
    exact = f"{sid}.jsonl"
    try:
        for p in sessions_root.rglob("*.jsonl"):
            if p.is_symlink() or not p.is_file():
                continue
            if p.name == exact or p.name.endswith(suffix):
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


def discover_paseo_env() -> Tuple[Optional[str], Dict[str, str]]:
    """探测本机 Paseo CLI 二进制路径及私有 matrix-paseo 守护进程环境变量。"""
    env = discover_local_proxy_env(os.environ)
    matrix_paseo_root = Path.home() / ".local" / "share" / "MatrixAIHub" / "paseo"
    priv_sock = matrix_paseo_root / "private.sock"
    priv_home = matrix_paseo_root / "home"
    priv_node_dir = matrix_paseo_root / "node"

    if priv_node_dir.is_dir():
        env["PATH"] = f"{priv_node_dir}:{env.get('PATH', '')}"
    if priv_home.is_dir() and "PASEO_HOME" not in env:
        env["PASEO_HOME"] = str(priv_home)
    if priv_sock.exists() and "PASEO_LISTEN" not in env:
        env["PASEO_LISTEN"] = str(priv_sock)

    explicit = env.get("MATRIX_PASEO_BIN", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit, env

    candidates = sorted(
        glob.glob(str(matrix_paseo_root / "cli-*" / "node_modules" / ".bin" / "paseo")),
        reverse=True,
    )
    for cand in candidates:
        if os.access(cand, os.X_OK):
            return cand, env

    found = shutil.which("paseo", path=env.get("PATH"))
    return found, env


def find_cli_binary(name: str) -> Optional[str]:
    """跨 Linux / macOS / Windows 检索异构 Agent CLI（含 nvm、Homebrew、npm global 等常见路径）。"""
    found = shutil.which(name)
    if found:
        return found
    extra_dirs = [
        str(Path.home() / ".local" / "share" / "MatrixAIHub" / "bin"),
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        *sorted(
            glob.glob(str(Path.home() / ".nvm" / "versions" / "node" / "*" / "bin")),
            reverse=True,
        ),
    ]
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA")
        localapp = os.environ.get("LOCALAPPDATA")
        if appdata:
            extra_dirs.append(str(Path(appdata) / "npm"))
        if localapp:
            extra_dirs.append(str(Path(localapp) / "Programs" / "Antigravity" / "bin"))
            extra_dirs.append(str(Path(localapp) / "Microsoft" / "WinGet" / "Links"))
    search_path = os.pathsep.join([d for d in extra_dirs if os.path.isdir(d)])
    if search_path:
        found2 = shutil.which(name, path=search_path)
        if found2:
            return found2
    return None


def _detect_configured_cli_model(family: str) -> Optional[str]:
    """从本机 ~/.codex/config.toml 或 ~/.claude/settings.json 读取用户已配置的主力默认模型（不触碰任何密钥字段）。"""
    home = Path.home()
    try:
        if family == "codex":
            cfg = home / ".codex" / "config.toml"
            if cfg.is_file():
                for raw_line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = raw_line.strip()
                    if line.startswith("["):
                        break
                    if line.startswith("model") and "=" in line:
                        k, v = line.split("=", 1)
                        if k.strip() == "model":
                            cleaned = v.split("#", 1)[0].strip().strip('"').strip("'")
                            if cleaned:
                                return cleaned
        elif family == "claude":
            cfg = home / ".claude" / "settings.json"
            if cfg.is_file():
                data = json.loads(cfg.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(data, dict) and isinstance(data.get("model"), str) and data["model"].strip():
                    return data["model"].strip()
    except (OSError, ValueError):
        pass
    return None


def _query_paseo_models(paseo_bin: str, paseo_env: Dict[str, str], provider: str, family: str) -> List[str]:
    """实时调用 `paseo provider models <provider> --json`，严格过滤出五大白名单模型并展开推理挡位。"""
    try:
        proc = subprocess.run(
            [paseo_bin, "provider", "models", provider, "--json"],
            env=strip_internal_matrix_env(paseo_env),
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            items = json.loads(proc.stdout)
            if isinstance(items, list) and items:
                all_ids = [
                    str(it.get("id") or "").strip()
                    for it in items
                    if isinstance(it, dict) and str(it.get("id") or "").strip()
                ]
                return filter_whitelist_models_for_family(family, all_ids)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return []


def _probe_direct_cli_whitelist_models(cli_name: str, bin_path: Optional[str], family: str, paseo_models: Optional[List[str]]) -> List[str]:
    """探测原生 CLI 支持的模型列表：优先五大前沿白名单模型，若为公开标准 CLI 则自动回退公开模型目录。"""
    home = Path.home()
    if family == "gemini":
        if cli_name == "gemini":
            return ["gemini-2.5-pro", "gemini-2.5-flash"]
        return list(_DEFAULT_MODELS_BY_FAMILY["gemini"])

    if family == "codex":
        if paseo_models:
            return list(paseo_models)
        raw_slugs: List[str] = []
        cfg_m = _detect_configured_cli_model("codex")
        if cfg_m:
            raw_slugs.append(cfg_m)
        cache_p = home / ".codex" / "models_cache.json"
        if cache_p.is_file():
            try:
                cdata = json.loads(cache_p.read_text(encoding="utf-8", errors="ignore"))
                for m in cdata.get("models") or []:
                    if isinstance(m, dict) and m.get("slug"):
                        raw_slugs.append(str(m["slug"]))
            except (OSError, ValueError):
                pass
        filtered = filter_whitelist_models_for_family("codex", raw_slugs)
        if filtered:
            return filtered
        if bin_path:
            public_codex = [m for m in raw_slugs if m and m not in ("default",)]
            if public_codex:
                return list(dict.fromkeys(public_codex))[:8]
            return ["gpt-5.4", "o3"]
        return list(_DEFAULT_MODELS_BY_FAMILY["codex"])

    if family == "claude":
        cfg_m = _detect_configured_cli_model("claude")
        if cfg_m and ("opus-5-6" in cfg_m.lower() or "opus-5-5" in cfg_m.lower()):
            return list(_DEFAULT_MODELS_BY_FAMILY["claude"])
        if bin_path:
            try:
                vproc = subprocess.run(
                    [bin_path, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                )
                m_ver = re.search(r"(\d+)\.(\d+)\.(\d+)", vproc.stdout or vproc.stderr or "")
                if m_ver:
                    ver_tuple = (int(m_ver.group(1)), int(m_ver.group(2)), int(m_ver.group(3)))
                    if ver_tuple >= (2, 1, 250):
                        return list(_DEFAULT_MODELS_BY_FAMILY["claude"])
            except (OSError, subprocess.TimeoutExpired):
                pass
            if paseo_models:
                return list(paseo_models)
            public_claude = [cfg_m] if cfg_m else []
            for m_pub in ("claude-opus-4-6", "claude-sonnet-4-6"):
                if m_pub not in public_claude:
                    public_claude.append(m_pub)
            return public_claude
        if paseo_models:
            return list(paseo_models)
        return list(_DEFAULT_MODELS_BY_FAMILY["claude"])

    return []


def probe_local_models() -> List[Dict[str, Any]]:
    """只读探测本机 Paseo 与原生 CLI 可用的五大白名单模型目录及推理挡位（不读取任何凭证/登录私钥文件）。"""
    catalog: List[Dict[str, Any]] = []
    paseo_models_cache: Dict[str, List[str]] = {}

    paseo_bin, paseo_env = discover_paseo_env()
    if paseo_bin:
        try:
            proc = subprocess.run(
                [paseo_bin, "provider", "ls", "--json"],
                env=strip_internal_matrix_env(paseo_env),
                capture_output=True,
                text=True,
                timeout=6.0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                providers = json.loads(proc.stdout)
                if isinstance(providers, list):
                    for item in providers:
                        if not isinstance(item, dict):
                            continue
                        prov = str(item.get("provider") or "").strip().lower()
                        enabled = str(item.get("enabled") or "").lower()
                        st_raw = str(item.get("status") or "").lower()
                        if not prov or enabled == "disabled":
                            continue
                        if prov == "claude":
                            fam = "claude"
                        elif prov == "codex":
                            fam = "codex"
                        elif prov in ("antigravity", "gemini"):
                            fam = "gemini"
                        else:
                            continue

                        status = "available" if st_raw in ("available", "ready", "ok") else "unavailable"
                        if status == "unavailable":
                            continue
                        models = _query_paseo_models(paseo_bin, paseo_env, prov, fam)
                        paseo_models_cache[fam] = models
                        if not models:
                            continue
                        catalog.append(
                            {
                                "provider": prov,
                                "family": fam,
                                "driver": "paseo",
                                "default_model": models[0],
                                "models": models,
                                "status": status,
                                "quota_note": None,
                            }
                        )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass

    home = Path.home()
    attach_markers = {
        "claude": (home / ".claude.json").is_file(),
        "codex": (home / ".codex" / "config.toml").is_file(),
        "agy": (home / ".gemini" / "config").is_dir(),
    }

    for cli_name, fam in (("claude", "claude"), ("codex", "codex"), ("agy", "gemini"), ("gemini", "gemini")):
        bin_path = find_cli_binary(cli_name)
        prov_name = "antigravity" if cli_name == "agy" else cli_name
        models = _probe_direct_cli_whitelist_models(
            cli_name,
            bin_path,
            fam,
            paseo_models_cache.get(fam) if cli_name != "gemini" else None,
        )

        if bin_path and models:
            catalog.append(
                {
                    "provider": prov_name,
                    "family": fam,
                    "driver": "cli",
                    "default_model": models[0],
                    "models": models,
                    "status": "available",
                    "quota_note": None,
                }
            )
            if cli_name == "agy":
                catalog.append(
                    {
                        "provider": prov_name,
                        "family": fam,
                        "driver": "attach",
                        "default_model": models[0],
                        "models": models,
                        "status": "available",
                        "quota_note": "interactive MCP attach",
                    }
                )
        elif not bin_path and attach_markers.get(cli_name) and models:
            catalog.append(
                {
                    "provider": prov_name,
                    "family": fam,
                    "driver": "attach",
                    "default_model": models[0],
                    "models": models,
                    "status": "available",
                    "quota_note": "interactive MCP attach",
                }
            )

    return catalog


_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:(?:[\\/]|$)")


def is_foreign_os_path(raw_path: str) -> bool:
    """判断路径字符串是否明显属于另一操作系统，避免 Windows 将 /tmp 误当成当前盘符目录。"""
    s = (raw_path or "").strip()
    if not s:
        return False
    if os.name == "nt":
        # Windows 端将单斜杠 POSIX 绝对路径判定为异机路径（排除 //server/share UNC 写法）
        return s.startswith("/") and not s.startswith("//")
    # POSIX 端识别 Windows 盘符路径（C:\... / C:/... / C:）或反斜杠 UNC 路径
    if _WIN_DRIVE_RE.match(s):
        return True
    if s.startswith("\\\\"):
        return True
    if "\\" in s and "/" not in s:
        return True
    return False


def extract_path_basename(raw_path: str) -> str:
    """跨 OS 提取路径末级名称（兼容 POSIX、Windows 盘符、UNC 与尾斜杠）。"""
    s = (raw_path or "").strip()
    if not s:
        return ""
    norm = s.replace("\\", "/")
    if norm.startswith("//"):
        trimmed = norm.rstrip("/")
        parts = [p for p in trimmed[2:].split("/") if p]
        # //server/share 仅含共享根时无子目录项目名
        if len(parts) <= 2:
            return ""
        return parts[-1]
    stripped = norm.rstrip("/")
    if not stripped or re.fullmatch(r"[A-Za-z]:", stripped):
        return ""
    return stripped.rsplit("/", 1)[-1]


def detect_git_context(cwd: Optional[str] = None) -> Tuple[str, str, str]:
    """安全检测本机目录的 Git 根目录、分支与 HEAD commit（异机/非目录/异常均返回空三元组）。"""
    if cwd is not None:
        work_dir = str(cwd).strip()
        if not work_dir:
            return "", "", ""
    else:
        work_dir = os.getcwd()

    if not work_dir or is_foreign_os_path(work_dir) or not os.path.isdir(work_dir):
        return "", "", ""

    def _git(*args: str) -> str:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=work_dir,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=5.0,
            )
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            return ""

    root = _git("rev-parse", "--show-toplevel")
    branch = _git("rev-parse", "--abbrev-ref", "HEAD") if root else ""
    commit = _git("rev-parse", "--verify", "HEAD") if root else ""
    return root, branch, commit


def _resolve_repo_arg(raw_repo: Any) -> Tuple[str, str, str]:
    """统一 init/join/quotas 的仓库路径口径：显式空保持空，相对路径先转绝对，显式异机原样保留。"""
    if raw_repo is None:
        return detect_git_context(None)
    req = str(raw_repo).strip()
    if not req:
        return "", "", ""
    if is_foreign_os_path(req):
        return req, "", ""
    abs_req = req if os.path.isabs(req) else os.path.abspath(req)
    det_root, branch, commit = detect_git_context(abs_req)
    return det_root or abs_req, branch, commit


_EMAIL_MASK_RE = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_LOCAL_SECRET_RE = re.compile(r"(?i)(sk-[a-z0-9_-]{12,}|mx_[a-f0-9]{16,}|ya29\.[a-z0-9._-]+|eyJ[a-zA-Z0-9_-]{15,})")


def mask_local_account_label(raw: str, fallback: str = "") -> str:
    """在节点本地脱敏任意账号/窗口标签中的明文邮箱与 Token，确保敏感字符串绝不离机。"""
    s = _LOCAL_SECRET_RE.sub("[REDACTED]", (raw or "").strip())
    if not s:
        return fallback

    def _sub_email(m: re.Match[str]) -> str:
        user, dom = m.group(1), m.group(2)
        if "•" in user or "*" in user:
            return m.group(0)
        pref = user[:2] if len(user) > 2 else user[:1]
        return f"{pref}•••@{dom}"

    return _EMAIL_MASK_RE.sub(_sub_email, s)[:120]


def _parse_iso_to_epoch(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        v = int(raw)
        return v if v > 0 else None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        return None


def discover_local_repos() -> List[str]:
    """只读枚举本机常见项目根目录下的 Git 仓库路径（不读取任何仓库内容）。"""
    repos: List[str] = []
    home = Path.home()
    candidates = [home / "project", home / "projects", home / "work"]
    for base in candidates:
        if not base.is_dir():
            continue
        try:
            for child in sorted(base.iterdir()):
                if child.is_dir() and (child / ".git").exists():
                    repos.append(str(child.resolve()))
                    if len(repos) >= 80:
                        return repos
        except OSError:
            continue
    return repos


def probe_local_quotas(
    node_id: str,
    *,
    include_ai_hub: bool = True,
    force_refresh_paseo: bool = False,
) -> List[Dict[str, Any]]:
    """零 Token 静默采集本机 Paseo / AGY CLI 与 Matrix AI Hub 订阅额度快照（不触发 5h 窗口、不读私钥文件）。"""
    items: List[Dict[str, Any]] = []
    now = int(time.time())
    proxy_env = discover_local_proxy_env(os.environ)

    # 1. Matrix AI Hub 跨机聚合快照（已按订阅去重，含 7 日 Token 明细与 paused 标记）
    ai_hub_script = Path.home() / ".agents" / "skills" / "matrix-ai-hub" / "scripts" / "control.py"
    if include_ai_hub and ai_hub_script.is_file():
        try:
            proc = subprocess.run(
                [sys.executable or "python3", "-I", "-B", str(ai_hub_script), "inventory"],
                capture_output=True,
                text=True,
                timeout=16.0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                inv = json.loads(proc.stdout)
                for acc in inv.get("accounts") or []:
                    if not isinstance(acc, dict):
                        continue
                    raw_prov = str(acc.get("provider") or "").strip().lower()
                    prov = "antigravity" if raw_prov == "neon" else raw_prov
                    host = str(acc.get("host") or "").strip()
                    if not prov or not host:
                        continue
                    wins_out: List[Dict[str, Any]] = []
                    for w in acc.get("windows") or []:
                        if not isinstance(w, dict):
                            continue
                        mins = int(w["mins"]) if isinstance(w.get("mins"), (int, float)) else None
                        left = float(w["left"]) if isinstance(w.get("left"), (int, float)) else None
                        rst = _parse_iso_to_epoch(w.get("reset"))
                        short_lbl = "5h" if mins == 300 else ("wk" if mins == 10080 else f"{mins or ''}m")
                        full_lbl = "5h 突发窗口" if mins == 300 else ("Weekly 周限额" if mins == 10080 else "限额窗口")
                        wins_out.append(
                            {
                                "id": f"{prov}-{short_lbl}",
                                "label": full_lbl,
                                "short_label": short_lbl,
                                "window_mins": mins,
                                "remaining_pct": round(max(0.0, min(100.0, left)), 2) if left is not None else None,
                                "used_pct": round(max(0.0, min(100.0, 100.0 - left)), 2) if left is not None else None,
                                "reset_at": rst,
                                "disabled": False,
                                "group_name": str(acc.get("plan") or ""),
                            }
                        )
                    daily_out = [
                        {"day": str(d["day"]), "tokens": max(0, int(d.get("tokens") or 0))}
                        for d in (acc.get("daily") or [])
                        if isinstance(d, dict) and re.match(r"^\d{4}-\d{2}-\d{2}$", str(d.get("day") or ""))
                    ]
                    raw_acc_id = str(acc.get("account") or "").strip()
                    if raw_acc_id.startswith("neon-"):
                        raw_acc_id = "antigravity-" + raw_acc_id[len("neon-") :]
                    items.append(
                        {
                            "account_id": raw_acc_id,
                            "provider": prov,
                            "node_id": host,
                            "label": mask_local_account_label(str(acc.get("label") or ""), fallback=prov),
                            "plan": str(acc.get("plan") or ""),
                            "state": str(acc.get("state") or "ready"),
                            "windows": wins_out,
                            "balances": [],
                            "daily": daily_out[-14:],
                            "lifetime_tokens": int(acc["lifetime_tokens"]) if isinstance(acc.get("lifetime_tokens"), (int, float)) else None,
                            "default_enabled": True,
                            "paseo_ready": (str(acc.get("paseo") or "") == "ready") if acc.get("paseo") is not None else None,
                            "cli_ready": True,
                            "source": "ai_hub",
                            "checked_at": int(acc["checked"]) if isinstance(acc.get("checked"), (int, float)) else now,
                        }
                    )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass

    # 2. 本机 Paseo 零 Token 用量报告（覆盖 Claude Code、Codex Credits 等）
    paseo_bin, paseo_env = discover_paseo_env()
    if paseo_bin:
        paseo_cmd = [paseo_bin, "usage", "--json"]
        if force_refresh_paseo:
            paseo_cmd.insert(2, "--refresh")
        try:
            proc = subprocess.run(
                paseo_cmd,
                env=strip_internal_matrix_env(paseo_env),
                capture_output=True,
                text=True,
                timeout=15.0 if force_refresh_paseo else 6.0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                reports = json.loads(proc.stdout)
                if isinstance(reports, list):
                    for rep_item in reports:
                        if not isinstance(rep_item, dict):
                            continue
                        src_id = str(rep_item.get("sourceId") or "").strip().lower()
                        rep = rep_item.get("report") if isinstance(rep_item.get("report"), dict) else {}
                        rep_status = str(rep.get("status") or "").lower()
                        if not src_id or rep_status in ("not_fetched", ""):
                            continue
                        acc_meta = rep_item.get("account") if isinstance(rep_item.get("account"), dict) else {}
                        raw_label = str(acc_meta.get("label") or rep_item.get("sourceLabel") or src_id)
                        masked_lbl = mask_local_account_label(raw_label, fallback=src_id)
                        raw_uid = str(acc_meta.get("label") or rep_item.get("id") or f"{src_id}:{node_id}").lower()
                        fp = hashlib.sha256(f"{src_id}:{raw_uid}".encode("utf-8")).hexdigest()[:12]
                        wins_out = []
                        for w in rep.get("windows") or []:
                            if not isinstance(w, dict):
                                continue
                            dur_sec = w.get("durationSeconds")
                            w_mins = int(dur_sec) // 60 if isinstance(dur_sec, (int, float)) and dur_sec > 0 else None
                            rem = float(w["remainingPct"]) if isinstance(w.get("remainingPct"), (int, float)) else None
                            used = float(w["usedPct"]) if isinstance(w.get("usedPct"), (int, float)) else None
                            if rem is None and used is not None:
                                rem = max(0.0, 100.0 - used)
                            wins_out.append(
                                {
                                    "id": str(w.get("id") or "window"),
                                    "label": str(w.get("label") or w.get("id") or "Window"),
                                    "short_label": str(w.get("shortLabel") or "")[:16],
                                    "window_mins": w_mins,
                                    "remaining_pct": round(max(0.0, min(100.0, rem)), 2) if rem is not None else None,
                                    "used_pct": round(max(0.0, min(100.0, used)), 2) if used is not None else None,
                                    "reset_at": _parse_iso_to_epoch(w.get("resetsAt")),
                                    "disabled": False,
                                    "group_name": str(rep.get("planLabel") or ""),
                                }
                            )
                        bals_out = [
                            {
                                "id": str(b.get("id") or "credits"),
                                "label": str(b.get("label") or "Credits"),
                                "remaining": round(float(b.get("remaining") or 0.0), 2),
                                "unit": str(b.get("unit") or "credits"),
                            }
                            for b in (rep.get("balances") or [])
                            if isinstance(b, dict)
                        ]
                        items.append(
                            {
                                "account_id": f"{src_id}-{fp}",
                                "provider": src_id,
                                "node_id": node_id,
                                "label": masked_lbl,
                                "plan": str(rep.get("planLabel") or ""),
                                "state": "ready" if rep_status == "available" else rep_status,
                                "windows": wins_out,
                                "balances": bals_out,
                                "daily": [],
                                "default_enabled": bool(rep_item.get("defaultEnabled", src_id != "copilot")),
                                "paseo_ready": True,
                                "cli_ready": True,
                                "source": "paseo",
                                "checked_at": _parse_iso_to_epoch(rep_item.get("successfulAt") or rep_item.get("fetchedAt")) or now,
                            }
                        )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass

    # 3. 本机 Antigravity CLI (`agy usage --json`) 零 Token 配额（含 Gemini 主桶与 AGY 3P 桶）
    agy_bin = find_cli_binary("agy")
    if agy_bin:
        try:
            proc = subprocess.run(
                [agy_bin, "usage", "--json"],
                env=strip_internal_matrix_env(discover_agy_cli_env(proxy_env)),
                capture_output=True,
                text=True,
                timeout=12.0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                agy_obj = json.loads(proc.stdout)
                groups = (((agy_obj.get("command") or {}).get("data") or {}).get("groups")) or []
                wins_out = []
                for grp in groups:
                    if not isinstance(grp, dict):
                        continue
                    gname = str(grp.get("name") or "")
                    for bkt in grp.get("buckets") or []:
                        if not isinstance(bkt, dict):
                            continue
                        frac = bkt.get("remaining_fraction")
                        rem_pct = round(max(0.0, min(100.0, float(frac) * 100.0)), 2) if isinstance(frac, (int, float)) else None
                        used_pct = round(100.0 - rem_pct, 2) if rem_pct is not None else None
                        win_str = str(bkt.get("window") or "")
                        w_mins = 300 if win_str == "5h" else (10080 if win_str == "weekly" else None)
                        is_3p = "claude" in gname.lower() or "3p" in str(bkt.get("id") or "")
                        lbl_prefix = "AGY 3P " if is_3p else ""
                        wins_out.append(
                            {
                                "id": str(bkt.get("id") or f"agy-{win_str}"),
                                "label": f"{lbl_prefix}{bkt.get('name') or win_str}",
                                "short_label": f"{'3p-' if is_3p else ''}{win_str or 'win'}",
                                "window_mins": w_mins,
                                "remaining_pct": rem_pct,
                                "used_pct": used_pct,
                                "reset_at": _parse_iso_to_epoch(bkt.get("reset_time")),
                                "disabled": bool(bkt.get("disabled", False)),
                                "group_name": gname,
                            }
                        )
                if wins_out:
                    fp = hashlib.sha256(f"agy:{node_id}".encode("utf-8")).hexdigest()[:12]
                    items.append(
                        {
                            "account_id": f"antigravity-{fp}",
                            "provider": "antigravity",
                            "node_id": node_id,
                            "label": "Antigravity",
                            "plan": "Gemini",
                            "state": "ready",
                            "windows": wins_out,
                            "balances": [],
                            "daily": [],
                            "default_enabled": True,
                            "cli_ready": True,
                            "source": "agy",
                            "checked_at": now,
                        }
                    )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass

    return items


# ==================== 标准 JSON-RPC 2.0 stdio MCP Server ====================


MCP_TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "name": "swarm",
        "description": (
            "Manage a cross-session, cross-model (Gemini 4 / GPT-6.3-Astra / Claude 5.5) & cross-host Matrix Swarm ('工作群'). "
            "Actions: 'init' starts a swarm with live quota-aware subagent recommendations; 'join' attaches ANY external session to an existing workgroup by `swarm_id` or fuzzy `query` (project/title/latest) and returns a 1-call `join_digest`; "
            "'workgroups' / 'list' lists active workgroups; 'quotas' shows unified multi-account quotas & 4-role allocation recommendations; 'add' spawns a worker (auto-routes around <3% quota-exhausted nodes when `node_id` is omitted). "
            "Default 4-role routing when `provider_model` is omitted: `author` -> `antigravity/gemini-4-neon-high`, "
            "`sub-author`/`researcher` -> `antigravity/gemini-helium-high`, `verifier` -> `codex/gpt-6.3-astra`, `visual-verifier` -> `claude/claude-opus-5-5`. "
            "IMPORTANT: On startup (`init` / `add`), ALWAYS present the returned `assignment_summary.markdown_table` (including remaining quotas & allocation recommendations) to the user."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "init",
                        "join",
                        "takeover",
                        "workgroups",
                        "list",
                        "status",
                        "quotas",
                        "models",
                        "add",
                        "wake",
                        "model",
                        "kill",
                        "title",
                        "channel",
                        "merge",
                        "compact",
                    ],
                },
                "swarm_id": {"type": "string", "description": "Target swarm ID (defaults to active session swarm)."},
                "verbose": {"type": "boolean", "description": "For `status` / `add`: set true to include full log tails, diff file lists, and retired members."},
                "include_retired": {"type": "boolean", "description": "For `status`: include killed/retired members (defaults to false in compact mode)."},
                "member_offset": {"type": "integer", "description": "For compact `status`: 0-based member pagination offset (pass `next_member_offset` from previous page)."},
                "reuse_existing": {"type": "boolean", "description": "For `add`: default true; reuses an idle warm handle in-place to preserve 95%+ Prompt Cache."},
                "cold_spawn": {"type": "boolean", "description": "For `add`: set true only to force a brand-new cold session instead of reusing a warm handle."},
                "takeover": {"type": "boolean", "description": "For `join`: set true to explicitly take over `@coordinator`, or false to force peer handle."},
                "takeover_mode": {"type": "string", "enum": ["auto", "never", "takeover"], "description": "For `join`: adaptive coordinator takeover policy (default 'auto')."},
                "from_member": {"type": "string", "description": "For `takeover` / `join`: existing peer handle being promoted or claimed."},
                "claim_epoch": {"type": "integer", "description": "For `join`: granted `coordinator_epoch` when claiming a pending Web takeover."},
                "prompt": {"type": "string", "description": "For `wake`: explicit wakeup instruction posted to the member."},
                "agent_kind": {"type": "string", "enum": ["antigravity", "claude", "codex", "human", "other"]},
                "worktree_path": {"type": "string"},
                "branch_name": {"type": "string"},
                "lease_ttl_sec": {"type": "integer"},
                "allow_shared_gpu": {"type": "boolean"},
                "rejoin": {"type": "boolean"},
                "members": {
                    "type": "array",
                    "description": "For batch `add`: dispatch multiple workers in 1 call, each item having `{name, role, owned_paths, brief, provider_model?, node_id?}`.",
                    "items": {"type": "object"},
                },
                "summary": {"type": "string", "description": "For `compact`: phase baseline summary posted as `[epoch]` to advance `compact_seq` and prevent long-loop context bloat."},
                "query": {"type": "string", "description": "Fuzzy workgroup search keyword for `join` (project name, title keyword, or 'latest')."},
                "intro": {"type": "string", "description": "Optional greeting or discussion summary posted immediately upon `join`."},
                "refresh": {"type": "boolean", "description": "For `quotas`: trigger live daemon refresh."},
                "title": {"type": "string", "description": "Swarm title (for init / title)."},
                "project": {"type": "string", "description": "Project name (for init / list)."},
                "repo_root": {"type": "string", "description": "Repository root path (auto-detected on init if omitted)."},
                "merge_policy": {"type": "string", "enum": ["coordinator", "human_approve"]},
                "model_routing": {"type": "string", "enum": ["hetero-review", "uniform", "manual"]},
                "name": {"type": "string", "description": "Member roster name (e.g. 'api', 'verifier', 'coordinator')."},
                "node_id": {"type": "string", "description": "Target Matrix node ID (e.g. 'local', 'gpu-worker-1')."},
                "role": {
                    "type": "string",
                    "enum": [
                        "coordinator",
                        "author",
                        "sub-author",
                        "verifier",
                        "visual-verifier",
                        "researcher",
                    ],
                },
                "driver": {
                    "type": "string",
                    "enum": ["auto", "cli", "paseo", "attach", "agy_ls"],
                    "default": "auto",
                    "description": "'auto' (default: uses Paseo ACP when daemon is live, otherwise native CLI with zero extra install), 'cli' (direct CLI), 'paseo' (Paseo ACP), 'attach' (interactive session), or 'agy_ls'.",
                },
                "provider_model": {
                    "type": "string",
                    "description": (
                        "Optional explicit model among the 5 approved families (`opus` / `opus5.6`, `opus5.5` [for LLM research], "
                        "`astra` / `6.3-astra`, `carbon`, `neon`, `helium`), optionally suffixed with `@<tier>` "
                        "(e.g. 'claude/claude-opus-5-6@max', 'claude/claude-opus-5-5@max', 'codex/gpt-6.3-astra@max', "
                        "'antigravity/gemini-4-neon-xhigh', 'antigravity/gemini-4-carbon-high', 'antigravity/gemini-helium-xhigh'). "
                        "WARNING: NEVER use claude-opus-5-6 for LLM/pretraining/architecture/alignment research; use claude-opus-5-5, gpt-6.3-astra, or gemini-4-neon instead."
                    ),
                },
                "reasoning_effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"],
                    "description": "Optional manual reasoning effort / thinking tier override (defaults to high-intensity max: Astra `max`, Opus `max`, Neon/Helium `xhigh`, Carbon `high`).",
                },
                "workspace_mode": {"type": "string", "enum": ["inherit", "worktree", "branch"]},
                "owned_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Disjoint relative file/directory paths owned by this author.",
                },
                "resources": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Exclusive matrix-lease resource keys to bind (e.g. ['gpu:local:0']).",
                },
                "brief": {"type": "string", "description": "Self-contained public assignment posted as @<name> <brief>."},
                "fork_from": {"type": "string", "description": "Optional existing member name to copy recent board context from."},
                "n": {"type": "integer", "description": "Optional homogeneous shard count (<name>-1..<name>-n)."},
                "tasks": {"type": "array", "items": {"type": "string"}, "description": "Optional per-shard tasks."},
                "channel": {"type": "string", "description": "Channel name for channel ops or initial subscription."},
                "channels": {"type": "array", "items": {"type": "string"}},
                "op": {"type": "string", "enum": ["create", "subscribe", "unsubscribe", "archive", "list"]},
                "topic": {"type": "string"},
                "timeout_sec": {"type": "number", "description": "Optional per-turn wall-clock timeout override in seconds (for `add` / `wake`)."},
                "max_timeout_sec": {"type": "number", "description": "Optional hard maximum per-turn wall-clock timeout override in seconds (for `add` / `wake`)."},
                "idle_timeout_sec": {"type": "number", "description": "Optional no-progress idle timeout override in seconds (for `add` / `wake`)."},
                "force": {"type": "boolean"},
                "reason": {"type": "string"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "post_message",
        "description": (
            "Post a message to the shared Matrix Swarm board. Use @name (or @all / @#channel) as a wakeup doorbell "
            "for whoever acts next, cite earlier posts by #seq instead of copy-pasting, and prefix milestones with [checkpoint] or [done]."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Message text (<= 32 KiB). Include @target to wake peers."},
                "channel": {"type": "string", "description": "Target channel (defaults to 'main')."},
                "author": {"type": "string", "description": "Optional explicit member name if running in a shared MCP worker."},
                "swarm_id": {"type": "string"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "read_board",
        "description": (
            "Read messages from the Matrix Swarm shared board since sequence number `since` with automatic 24 KiB byte-budget "
            "and epoch compaction protection. Pass `seq` + `full: true` to inspect a specific folded long post verbatim."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "integer", "description": "Highest sequence number already processed (0 for current epoch baseline + tail)."},
                "seq": {"type": "integer", "description": "Optional single floor `#seq` to read directly."},
                "full": {"type": "boolean", "description": "Set true to bypass byte-budget folding or `compact_seq` watermark."},
                "max_bytes": {"type": "integer", "description": "Total response UTF-8 byte budget (default 24576)."},
                "channel": {"type": "string", "description": "Optional channel name, or '*' for all channels."},
                "limit": {"type": "integer", "description": "Max tail messages to fetch (default 80)."},
                "swarm_id": {"type": "string"},
            },
        },
    },
    {
        "name": "swarm_wait",
        "description": (
            "Sleep on the Matrix Swarm board at zero token cost until a new message arrives after `since`. "
            "By default (`mentions_only: true`), wakes only when @your-name, @all, or @#your-channel is mentioned."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "integer", "description": "Highest sequence number you have actually read."},
                "mentions_only": {"type": "boolean", "description": "Default true. Set false to wake on any post in your channels."},
                "channel": {"type": "string"},
                "wait_sec": {"type": "number", "description": "Max seconds to sleep before returning (default 300)."},
                "max_bytes": {"type": "integer", "description": "Total response UTF-8 byte budget on wakeup (default 24576)."},
                "full": {"type": "boolean", "description": "Set true to disable wakeup deduplication and byte-budget folding."},
                "swarm_id": {"type": "string"},
            },
            "required": ["since"],
        },
    },
]


WORKER_MCP_TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "name": "post_message",
        "description": (
            "Post `[checkpoint]` or `@coordinator [done] <summary>` to the Matrix Swarm board. "
            "Tag `@name` only when waking a peer; cite `#seq` instead of pasting."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Message body (<= 32 KiB)."},
                "channel": {"type": "string", "description": "Channel (default 'main')."},
                "author": {"type": "string"},
                "swarm_id": {"type": "string"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "read_board",
        "description": (
            "Read board updates after `since`, or expand a folded post with `seq` + `full: true`. "
            "Skip on Turn 1 when board context is already inlined in your prompt."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "integer"},
                "seq": {"type": "integer"},
                "full": {"type": "boolean"},
                "channel": {"type": "string"},
                "limit": {"type": "integer"},
                "max_bytes": {"type": "integer"},
                "swarm_id": {"type": "string"},
            },
        },
    },
]


class SwarmMcpSession:
    """持有当前 stdio MCP 会话绑定的默认 swarm_id、member_name 与客户端身份。"""

    def __init__(
        self,
        client: MatrixSwarmClient,
        *,
        default_swarm_id: Optional[str] = None,
        default_member: Optional[str] = None,
        agent_kind: str = "antigravity",
    ) -> None:
        self.client = client
        env_sid = (default_swarm_id or os.environ.get("MATRIX_SWARM_ID") or "").strip() or None
        env_mem = (default_member or os.environ.get("MATRIX_SWARM_MEMBER") or "").strip() or None
        env_role = (os.environ.get("MATRIX_SWARM_ROLE") or "").strip()
        self.swarm_id = env_sid
        self._env_member = env_mem or ""
        self._env_role = env_role
        self.agent_kind = (os.environ.get("MATRIX_SWARM_AGENT_KIND") or agent_kind or "antigravity").strip()
        self._explicitly_bound = bool(env_sid and env_mem)
        ak_short = "agy" if self.agent_kind == "antigravity" else self.agent_kind
        fallback_peer = re.sub(r"[^a-z0-9_-]", "-", f"{ak_short}-{self.client.node_id}".lower())[:20].strip("-") or "peer"
        self.member_name = env_mem or fallback_peer
        self._epochs_by_swarm: Dict[str, int] = {}
        self._superseded_by_swarm: Dict[str, bool] = {}
        self._fallback_superseded: bool = False
        self.last_seq = 0

    @property
    def coordinator_epoch(self) -> Optional[int]:
        """当前绑定 swarm_id 的总控代际（向后兼容旧测试，内部按 swarm_id 严格隔离存储）。"""
        if not self.swarm_id:
            return None
        return self._epochs_by_swarm.get(self.swarm_id)

    @coordinator_epoch.setter
    def coordinator_epoch(self, value: Optional[int]) -> None:
        if not self.swarm_id:
            return
        if value is None:
            self._epochs_by_swarm.pop(self.swarm_id, None)
        else:
            self._epochs_by_swarm[self.swarm_id] = int(value)

    @property
    def _coordinator_superseded(self) -> bool:
        if not self.swarm_id:
            return self._fallback_superseded
        return bool(self._superseded_by_swarm.get(self.swarm_id, False))

    @_coordinator_superseded.setter
    def _coordinator_superseded(self, value: bool) -> None:
        if not self.swarm_id:
            self._fallback_superseded = bool(value)
            return
        self._superseded_by_swarm[self.swarm_id] = bool(value)

    def is_managed_worker_session(self) -> bool:
        """判断当前 MCP 进程是否为守护进程拉起的后台受管 Worker（不误伤手动设置环境变量的交互式 peer）。"""
        if (os.environ.get("MATRIX_SWARM_FULL_TOOLS") or "").strip().lower() in ("1", "true", "yes"):
            return False
        if self.member_name == "coordinator" or self._env_role == "coordinator":
            return False
        managed_flag = (os.environ.get("MATRIX_SWARM_MANAGED_WORKER") or "").strip().lower() in ("1", "true", "yes")
        worker_role = self._env_role in ("author", "sub-author", "verifier", "visual-verifier", "researcher")
        return bool(self._explicitly_bound and self._env_member and self._env_member != "coordinator" and (managed_flag or worker_role))

    def _coord_epoch_kwargs(
        self,
        *,
        swarm_id: Optional[str] = None,
        for_author: Optional[str] = None,
    ) -> Dict[str, Any]:
        eff = self.member_name if for_author is None else for_author
        if eff != "coordinator":
            return {}
        target_sid = (swarm_id if swarm_id is not None else self.swarm_id) or ""
        if not target_sid:
            return {}
        ep = self._epochs_by_swarm.get(target_sid)
        if ep is not None:
            return {"coordinator_epoch": int(ep)}
        if self._superseded_by_swarm.get(target_sid, False):
            return {"coordinator_epoch": 1}
        return {}

    def get_tools_schema(self) -> List[Dict[str, Any]]:
        return WORKER_MCP_TOOLS_SCHEMA if self.is_managed_worker_session() else MCP_TOOLS_SCHEMA

    def _require_swarm_id(self, explicit: Optional[str] = None) -> str:
        sid = (explicit or self.swarm_id or "").strip()
        if not sid:
            raise ValueError("尚未绑定活跃 swarm_id，请先调用 swarm(action='init', ...) 或 swarm(action='join', swarm_id=...)")
        return sid

    def dispatch_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "swarm":
            if self.is_managed_worker_session():
                act = str(args.get("action") or "").strip()
                if act in ("init", "add", "wake", "kill", "merge", "takeover", "model", "title", "compact"):
                    raise PermissionError("Managed worker session is restricted to board tools (read_board / post_message)")
            return self._handle_swarm(args)
        if name == "post_message":
            sid = self._require_swarm_id(args.get("swarm_id"))
            eff_author = str(args.get("author") or "").strip() or self.member_name
            ep_kw = self._coord_epoch_kwargs(swarm_id=sid, for_author=eff_author)
            res = self.client.post_message(
                sid,
                text=str(args["text"]),
                author=eff_author,
                channel=str(args.get("channel") or "main"),
                **ep_kw,
            )
            msg = res.get("message") or {}
            if (
                not self.is_managed_worker_session()
                and sid == self.swarm_id
                and isinstance(msg.get("seq"), int)
                and self.last_seq >= int(msg["seq"]) - 1
            ):
                self.last_seq = max(self.last_seq, int(msg["seq"]))
            return res
        if name == "read_board":
            sid = self._require_swarm_id(args.get("swarm_id"))
            since = int(args.get("since", 0))
            seq_arg = int(args["seq"]) if args.get("seq") is not None else None
            ep_kw_r = self._coord_epoch_kwargs(swarm_id=sid)
            adv_cur = not self.is_managed_worker_session()
            res = self.client.read_board(
                sid,
                since=since,
                seq=seq_arg,
                channel=args.get("channel"),
                member_name=self.member_name,
                limit=int(args.get("limit", 80)),
                max_bytes=int(args.get("max_bytes", 24576)),
                full=bool(args.get("full", False)),
                advance_cursor=adv_cur,
                **ep_kw_r,
            )
            msgs = res.get("messages") or []
            if adv_cur and sid == self.swarm_id and seq_arg is None and msgs:
                self.last_seq = max(self.last_seq, max(int(m["seq"]) for m in msgs))
            return res
        if name == "swarm_wait":
            sid = self._require_swarm_id(args.get("swarm_id"))
            since = int(args.get("since", self.last_seq if sid == self.swarm_id else 0))
            ep_kw_w = self._coord_epoch_kwargs(swarm_id=sid)
            res = self.client.wait_board(
                sid,
                member_name=self.member_name,
                since=since,
                mentions_only=bool(args.get("mentions_only", True)),
                channel=args.get("channel"),
                wait_sec=float(args.get("wait_sec", 300.0)),
                max_bytes=int(args.get("max_bytes", 24576)),
                full=bool(args.get("full", False)),
                **ep_kw_w,
            )
            if res.get("coordinator_superseded"):
                self._superseded_by_swarm[sid] = True
                if sid not in self._epochs_by_swarm:
                    self._epochs_by_swarm[sid] = int(res.get("provided_epoch") or 1)
                return res
            if res.get("promoted_to_coordinator"):
                self.swarm_id = sid
                self.member_name = "coordinator"
                self._superseded_by_swarm[sid] = False
                self._explicitly_bound = True
                if res.get("coordinator_epoch") is not None:
                    self._epochs_by_swarm[sid] = int(res["coordinator_epoch"])
                if res.get("head") is not None:
                    self.last_seq = int(res["head"])
            msgs = res.get("messages") or []
            if sid == self.swarm_id and msgs:
                self.last_seq = max(self.last_seq, max(int(m["seq"]) for m in msgs))
            return res
        raise ValueError(f"Unknown MCP tool: {name}")

    def _handle_swarm(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action") or "").strip()

        if action == "models":
            target_node = args.get("node_id")
            res = self.client.list_models(node_id=target_node)
            if not res.get("models") and (not target_node or target_node == self.client.node_id):
                local_items = probe_local_models()
                if local_items:
                    synced = self.client.sync_models(local_items, replace_all=False)
                    return {"server_time": int(time.time()), "models": synced.get("models", local_items)}
            return res

        if action in ("list", "workgroups"):
            return self.client.list_swarms(
                status=str(args.get("status") or "active"),
                project=args.get("project"),
            )

        if action == "quotas":
            repo_root, _, _ = _resolve_repo_arg(args.get("repo_root"))
            if args.get("refresh"):
                local_q = probe_local_quotas(self.client.node_id, include_ai_hub=True, force_refresh_paseo=True)
                if local_q:
                    return self.client.sync_quotas(local_q, source="mcp_refresh").get("overview", {})
                self.client.refresh_quotas()
            res = self.client.get_quotas(home_node=args.get("node_id") or self.client.node_id, repo_root=repo_root)
            if not res.get("accounts"):
                local_q = probe_local_quotas(self.client.node_id, include_ai_hub=True, force_refresh_paseo=False)
                if local_q:
                    synced = self.client.sync_quotas(local_q, source="mcp_auto")
                    return synced.get("overview", res)
            return res

        if action == "init":
            # 缺省仅接受本机探测到的 Git 仓库根；相对路径统一转绝对；非 Git 目录置空，禁回落 IDE 安装目录
            eff_repo, base_branch, base_commit = _resolve_repo_arg(args.get("repo_root"))
            eff_proj = str(args.get("project") or extract_path_basename(eff_repo) or "default")
            eff_title = str(args.get("title") or f"{eff_proj} swarm")
            # 同步本机模型目录与初始零 Token 额度快照，确保启动即给出准确的四角色智能分配建议
            local_models = probe_local_models()
            if local_models:
                try:
                    self.client.sync_models(local_models, replace_all=False)
                except SwarmApiError:
                    pass
            try:
                cur_q = self.client.get_quotas(home_node=self.client.node_id, repo_root=eff_repo)
                if not cur_q.get("accounts"):
                    local_q = probe_local_quotas(self.client.node_id, include_ai_hub=True, force_refresh_paseo=False)
                    if local_q:
                        self.client.sync_quotas(local_q, source="init_auto")
            except SwarmApiError:
                pass
            detail = self.client.create_swarm(
                title=eff_title,
                project=eff_proj,
                repo_root=eff_repo,
                home_node=args.get("node_id") or self.client.node_id,
                base_branch=base_branch,
                base_commit=base_commit,
                merge_policy=str(args.get("merge_policy") or "coordinator"),
                model_routing=str(args.get("model_routing") or "hetero-review"),
                coordinator_agent_kind=self.agent_kind,
                coordinator_driver="attach",
                coordinator_model=str(args.get("provider_model") or ""),
            )
            self.swarm_id = detail["swarm"]["swarm_id"]
            self.member_name = "coordinator"
            self.coordinator_epoch = int(detail["swarm"].get("coordinator_epoch") or 1)
            self._coordinator_superseded = False
            self._explicitly_bound = True
            self.last_seq = int(detail["swarm"]["head_seq"])
            raw_summary = detail.get("assignment_summary")
            slim_summary: Any = raw_summary
            if isinstance(raw_summary, dict):
                # 仅保留 markdown_table（其已完整内嵌成员指派、延迟拉起计划与四角色实时额度表）与汇报要求，将 MCP init 压入 < 4 KiB
                slim_summary = {
                    k: raw_summary[k]
                    for k in ("markdown_table", "reporting_requirement")
                    if k in raw_summary
                }
            sw_raw = detail["swarm"]
            slim_sw = {
                k: sw_raw[k]
                for k in (
                    "swarm_id",
                    "title",
                    "project",
                    "repo_root",
                    "home_node",
                    "status",
                    "head_seq",
                    "compact_seq",
                    "coordinator_epoch",
                    "merge_policy",
                    "model_routing",
                )
                if k in sw_raw
            }
            init_res: Dict[str, Any] = {
                "ok": True,
                "swarm_id": self.swarm_id,
                "member_name": self.member_name,
                "swarm": slim_sw,
                "assignment_summary": slim_summary,
                "open_board": f"{self.client.hub_url}/#swarm={self.swarm_id}",
            }
            if len(json.dumps(init_res, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 4300:
                for k_sw, cap_sw in (("title", 48), ("project", 36), ("repo_root", 64)):
                    v_sw = str(slim_sw.get(k_sw) or "")
                    if len(v_sw) > cap_sw:
                        h_sw = max(10, (cap_sw - 10) // 2)
                        slim_sw[k_sw] = f"{v_sw[:h_sw]}...{v_sw[-h_sw:]}({len(v_sw)}c)"
                        slim_sw["metadata_folded"] = True
                if isinstance(slim_summary, dict) and isinstance(slim_summary.get("markdown_table"), str):
                    cur_b = len(json.dumps(init_res, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    if cur_b > 4300:
                        md_txt = slim_summary["markdown_table"]
                        # 保留表格与按需唤醒核心行，按剩余字节裁剪尾部以严格守住 <= 4300 B
                        md_bytes = md_txt.encode("utf-8")
                        allow_md_b = max(600, len(md_bytes) - (cur_b - 4120))
                        slim_summary["markdown_table"] = (
                            md_bytes[:allow_md_b].decode("utf-8", errors="ignore").rstrip()
                            + "\n...(调用 swarm(action='status', verbose=true) 或 swarm(action='quotas') 查看完整明细)"
                        )
                        init_res["expand_hint"] = "swarm(action='status', verbose=true)"
            return init_res

        if action == "join":
            eff_j_repo, _, _ = _resolve_repo_arg(args.get("repo_root"))
            eff_proj = str(args.get("project") or extract_path_basename(eff_j_repo) or "")
            req_name = str(args.get("name") or "").strip()
            as_coord = req_name == "coordinator"
            join_kw: Dict[str, Any] = {}
            if args.get("takeover") is not None:
                join_kw["takeover"] = bool(args["takeover"])
            if args.get("takeover_mode") is not None:
                join_kw["takeover_mode"] = str(args["takeover_mode"])
            if args.get("from_member") is not None:
                join_kw["from_member"] = str(args["from_member"])
            if args.get("claim_epoch") is not None:
                join_kw["claim_epoch"] = int(args["claim_epoch"])
            if args.get("announce") is not None:
                join_kw["announce"] = bool(args["announce"])
            if args.get("force") is not None:
                join_kw["force"] = bool(args["force"])
            joined = self.client.join_workgroup(
                swarm_id=args.get("swarm_id") or self.swarm_id,
                query=str(args.get("query") or ""),
                project=eff_proj,
                repo_root=eff_j_repo,
                name=req_name or None,
                role=str(args.get("role") or "verifier"),
                agent_kind=str(args.get("agent_kind") or self.agent_kind),
                provider_model=str(args.get("provider_model") or ""),
                owned_paths=list(args.get("owned_paths") or []),
                channels=list(args.get("channels") or ([args["channel"]] if args.get("channel") else [])),
                intro=str(args.get("intro") or args.get("brief") or ""),
                as_coordinator=as_coord,
                **join_kw,
            )
            self.swarm_id = str(joined["swarm_id"])
            self.member_name = str(joined["joined_as"])
            if self.member_name == "coordinator":
                self.coordinator_epoch = int(joined.get("coordinator_epoch") or 1)
            else:
                self.coordinator_epoch = None
            self._coordinator_superseded = False
            self._explicitly_bound = True
            self.last_seq = int(joined.get("head_seq") or 0)
            return joined

        sid = self._require_swarm_id(args.get("swarm_id"))

        if action == "takeover":
            explicit_from = str(args.get("from_member") or "").strip() or None
            auto_from = (
                self.member_name
                if (
                    explicit_from is None
                    and self._explicitly_bound
                    and self.swarm_id == sid
                    and self.member_name != "coordinator"
                )
                else None
            )
            eff_from = explicit_from or auto_from
            promoting_other_peer = bool(
                explicit_from is not None
                and (not self._explicitly_bound or self.swarm_id != sid or explicit_from != self.member_name)
            )
            took = self.client.takeover_swarm(
                sid,
                node_id=args.get("node_id") or (None if promoting_other_peer else self.client.node_id),
                agent_kind=str(args.get("agent_kind") or self.agent_kind),
                provider_model=str(args.get("provider_model") or ""),
                from_member=eff_from,
                force=bool(args.get("force", False)),
                reason=str(args.get("reason") or "mcp_takeover"),
            )
            pres = took.get("coordinator_presence") if isinstance(took.get("coordinator_presence"), dict) else {}
            if took.get("ok") and not promoting_other_peer and not pres.get("pending_attach"):
                self.swarm_id = sid
                self.member_name = "coordinator"
                self.coordinator_epoch = int(took.get("coordinator_epoch") or 1)
                self._coordinator_superseded = False
                self._explicitly_bound = True
                sw_info = took.get("swarm") if isinstance(took.get("swarm"), dict) else {}
                if sw_info.get("head_seq") is not None:
                    self.last_seq = int(sw_info["head_seq"])
            return took

        def _shrink_mcp_compact_payload(
            payload_obj: Dict[str, Any],
            *,
            max_bytes: int = 4300,
            default_offset: int = 0,
            allow_member_pop: bool = True,
        ) -> Dict[str, Any]:
            def _bsize() -> int:
                return len(json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

            if _bsize() <= max_bytes:
                return payload_obj
            payload_obj.pop("roster_markdown", None)
            if _bsize() <= max_bytes:
                return payload_obj

            chs = payload_obj.get("channels")
            if isinstance(chs, list) and chs:
                for ch_it in chs:
                    if isinstance(ch_it, dict):
                        t_raw = str(ch_it.get("topic") or "")
                        if len(t_raw) > 24:
                            ch_it["topic"] = f"{t_raw[:20]}...({len(t_raw)}c)"
                            ch_it["topic_folded"] = True
                            payload_obj["expand_channels_hint"] = "swarm(action='channel', op='list')"
                if _bsize() > max_bytes:
                    for ch_it in chs:
                        if isinstance(ch_it, dict) and ch_it.get("topic"):
                            ch_it["topic"] = ""
                            ch_it["topic_folded"] = True
                            payload_obj["expand_channels_hint"] = "swarm(action='channel', op='list')"
                    if len(chs) > 4:
                        extra_ch = len(chs) - 4
                        payload_obj["channels"] = chs[:4]
                        payload_obj["channels_truncated_count"] = int(payload_obj.get("channels_truncated_count") or 0) + extra_ch

            mems = payload_obj.get("members")
            recs = payload_obj.get("posted_brief_receipts")
            while allow_member_pop and _bsize() > max_bytes and (
                (isinstance(mems, list) and len(mems) > 1)
                or (isinstance(recs, list) and len(recs) > 1)
            ):
                if isinstance(mems, list) and len(mems) > 1 and (
                    not isinstance(recs, list) or len(mems) >= len(recs)
                ):
                    mems.pop()
                    cur_off = int(payload_obj.get("member_offset") or default_offset)
                    if "swarm" in payload_obj:
                        payload_obj["member_offset"] = cur_off
                    payload_obj["members_truncated_count"] = int(payload_obj.get("members_truncated_count") or 0) + 1
                    payload_obj["next_member_offset"] = (
                        cur_off + len(mems) if "swarm" in payload_obj else max(1, int(payload_obj.get("next_member_offset") or (len(mems) + 2)) - 1)
                    )
                    if isinstance(recs, list) and len(recs) > len(mems):
                        recs.pop()
                        payload_obj["receipts_truncated_count"] = int(payload_obj.get("receipts_truncated_count") or 0) + 1
                elif isinstance(recs, list) and len(recs) > 1:
                    recs.pop()
                    payload_obj["receipts_truncated_count"] = int(payload_obj.get("receipts_truncated_count") or 0) + 1
                else:
                    break

            if _bsize() > max_bytes and isinstance(mems, list) and mems and isinstance(mems[0], dict):
                m0 = mems[0]
                payload_obj["expand_member_hint"] = f"swarm(action='status', name='{m0.get('name')}', verbose=true)"
                if m0.get("log_tail"):
                    m0["log_tail"] = [str(ln)[:48] for ln in m0["log_tail"][-1:]]
                    m0["log_tail_folded"] = True
                ds0 = m0.get("diff_stat")
                if isinstance(ds0, dict) and isinstance(ds0.get("sample_files"), list) and ds0["sample_files"]:
                    extra_sf = max(0, len(ds0["sample_files"]) - 1)
                    ds0["sample_files"] = [str(ds0["sample_files"][0])[:48]]
                    if extra_sf > 0:
                        ds0["truncated_files"] = int(ds0.get("truncated_files") or 0) + extra_sf
                if isinstance(m0.get("out_of_scope_files"), list) and m0["out_of_scope_files"]:
                    m0["out_of_scope_files"] = [str(m0["out_of_scope_files"][0])[:48]]
                    m0["out_of_scope_folded"] = True
                ow0 = m0.get("owned_paths")
                if isinstance(ow0, list) and ow0:
                    tot_ow = len(ow0) + int(m0.get("owned_paths_more") or 0)
                    keep_ow = 1 if _bsize() > max_bytes + 400 else min(2, len(ow0))
                    clipped_ow: List[str] = []
                    for p_it in ow0[:keep_ow]:
                        ps = str(p_it)
                        if len(ps) > 48:
                            ps = f"{ps[:20]}...{ps[-18:]}({len(ps)}c)"
                        clipped_ow.append(ps)
                    m0["owned_paths"] = clipped_ow
                    m0["owned_paths_folded"] = True
                    if tot_ow > len(clipped_ow):
                        m0["owned_paths_more"] = tot_ow - len(clipped_ow)

            if _bsize() > max_bytes:
                sw_d = payload_obj.get("swarm")
                if isinstance(sw_d, dict):
                    for fld_s, cap_s in (("title", 40), ("project", 28), ("repo_root", 52), ("compaction_hint", 60)):
                        vs = str(sw_d.get(fld_s) or "")
                        if len(vs) > cap_s:
                            hs = max(8, (cap_s - 10) // 2)
                            sw_d[fld_s] = f"{vs[:hs]}...{vs[-hs:]}({len(vs)}c)"
                            sw_d["metadata_folded"] = True
                            payload_obj["expand_swarm_hint"] = "swarm(action='status', verbose=true)"
                if isinstance(payload_obj.get("compaction_hint"), str) and len(payload_obj["compaction_hint"]) > 60:
                    payload_obj["compaction_hint"] = f"{payload_obj['compaction_hint'][:52]}..."
            if _bsize() > max_bytes and isinstance(mems, list) and mems and isinstance(mems[0], dict):
                m0_ag = mems[0]
                if m0_ag.get("log_tail"):
                    m0_ag["log_tail"] = [str(m0_ag["log_tail"][-1])[:24]]
                    m0_ag["log_tail_folded"] = True
                if isinstance(m0_ag.get("owned_paths"), list) and m0_ag["owned_paths"]:
                    tot_ow2 = len(m0_ag["owned_paths"]) + int(m0_ag.get("owned_paths_more") or 0)
                    p0_s = str(m0_ag["owned_paths"][0])
                    m0_ag["owned_paths"] = [p0_s if len(p0_s) <= 32 else f"{p0_s[:12]}...{p0_s[-12:]}"]
                    m0_ag["owned_paths_folded"] = True
                    if tot_ow2 > 1:
                        m0_ag["owned_paths_more"] = tot_ow2 - 1
            return payload_obj

        if action == "status":
            verbose = bool(args.get("verbose", False))
            target_mem = str(args.get("name") or args.get("member") or "").strip() or None
            raw_off = args.get("member_offset") if args.get("member_offset") is not None else args.get("offset")
            mem_offset = max(0, int(raw_off or 0))
            inc_retired = args.get("include_retired")
            eff_inc_retired = bool(inc_retired) if inc_retired is not None else (True if verbose else False)
            use_compact = (not verbose) or bool(target_mem)
            detail = self.client.get_swarm(
                sid,
                include_patches=False,
                compact=use_compact,
                verbose=verbose,
                include_retired=eff_inc_retired,
                member=target_mem,
                member_offset=mem_offset,
            )
            status_out: Dict[str, Any] = {
                "swarm": detail["swarm"],
                "channels": detail["channels"],
                "members": list(detail["members"]),
                "open_board": f"{self.client.hub_url}/#swarm={sid}",
            }
            for opt_key in (
                "coordinator_presence",
                "retired_members_count",
                "member_offset",
                "members_truncated_count",
                "next_member_offset",
                "channels_truncated_count",
                "expand_channels_hint",
                "expand_member_hint",
                "expand_swarm_hint",
                "roster_markdown",
                "compaction_recommended",
                "uncompacted_span",
                "compaction_hint",
            ):
                if opt_key in detail:
                    status_out[opt_key] = detail[opt_key]
            if verbose and "assignment_summary" in detail:
                status_out["assignment_summary"] = detail["assignment_summary"]
            if not verbose:
                _shrink_mcp_compact_payload(
                    status_out,
                    max_bytes=4300,
                    default_offset=mem_offset,
                    allow_member_pop=not bool(target_mem),
                )
            return status_out

        if action == "title":
            return self.client.update_swarm(
                sid,
                title=str(args.get("title") or "").strip(),
                **self._coord_epoch_kwargs(swarm_id=sid),
            )

        if action == "channel":
            return self.client.channel_op(
                sid,
                op=str(args.get("op") or "list"),
                channel=args.get("channel"),
                topic=str(args.get("topic") or ""),
                name=args.get("name"),
                actor=self.member_name,
                **self._coord_epoch_kwargs(swarm_id=sid),
            )

        if action == "add":
            verbose_add = bool(args.get("verbose", False))
            ep_add = self._coord_epoch_kwargs(swarm_id=sid)
            batch_members = list(args.get("members") or [])
            if batch_members:
                norm_batch: List[Dict[str, Any]] = []
                for bm in batch_members:
                    if not isinstance(bm, dict):
                        continue
                    b_role = str(bm.get("role") or "author")
                    b_drv = str(bm.get("driver") or "auto")
                    b_ws = str(
                        bm.get("workspace_mode")
                        or ("worktree" if (b_role in ("author", "sub-author") and b_drv != "attach") else "inherit")
                    )
                    b_chs = list(bm.get("channels") or [])
                    if bm.get("channel") and bm["channel"] not in b_chs:
                        b_chs.insert(0, str(bm["channel"]))
                    item_d: Dict[str, Any] = {
                        "name": str(bm["name"]),
                        "node_id": bm.get("node_id") or args.get("node_id") or "auto",
                        "role": b_role,
                        "driver": b_drv,
                        "provider_model": str(bm.get("provider_model") or ""),
                        "reasoning_effort": bm.get("reasoning_effort"),
                        "workspace_mode": b_ws,
                        "owned_paths": list(bm.get("owned_paths") or []),
                        "resources": list(bm.get("resources") or []),
                        "channels": b_chs,
                        "brief": str(bm.get("brief") or ""),
                        "fork_from": bm.get("fork_from"),
                        "n": int(bm.get("n") or 1),
                        "tasks": list(bm.get("tasks") or []),
                        "reuse_existing": bool(bm.get("reuse_existing", args.get("reuse_existing", True))),
                        "cold_spawn": bool(bm.get("cold_spawn", args.get("cold_spawn", False))),
                        "force": bool(bm.get("force", args.get("force", False))),
                    }
                    for opt_bm_k in (
                        "agent_kind",
                        "worktree_path",
                        "branch_name",
                        "lease_ttl_sec",
                        "allow_shared_gpu",
                        "rejoin",
                        "timeout_sec",
                        "max_timeout_sec",
                        "idle_timeout_sec",
                    ):
                        if bm.get(opt_bm_k) is not None:
                            item_d[opt_bm_k] = bm[opt_bm_k]
                        elif opt_bm_k in ("timeout_sec", "max_timeout_sec", "idle_timeout_sec") and args.get(opt_bm_k) is not None:
                            item_d[opt_bm_k] = args[opt_bm_k]
                    norm_batch.append(item_d)
                add_batch_res = self.client.add_member(
                    sid,
                    preferred_node=self.client.node_id,
                    members=norm_batch,
                    compact_response=not verbose_add,
                    added_by=self.member_name,
                    **ep_add,
                )
                return _shrink_mcp_compact_payload(add_batch_res, max_bytes=4300) if not verbose_add else add_batch_res

            role = str(args.get("role") or "author")
            req_driver = str(args.get("driver") or "auto")
            default_ws = (
                "worktree"
                if (role in ("author", "sub-author") and req_driver != "attach")
                else "inherit"
            )
            channels = list(args.get("channels") or [])
            if args.get("channel") and args["channel"] not in channels:
                channels.insert(0, str(args["channel"]))
            single_extra: Dict[str, Any] = {}
            for opt_s_k in (
                "agent_kind",
                "worktree_path",
                "branch_name",
                "lease_ttl_sec",
                "allow_shared_gpu",
                "rejoin",
                "timeout_sec",
                "max_timeout_sec",
                "idle_timeout_sec",
            ):
                if args.get(opt_s_k) is not None:
                    single_extra[opt_s_k] = args[opt_s_k]
            add_single_res = self.client.add_member(
                sid,
                name=str(args["name"]),
                node_id=args.get("node_id") or "auto",
                preferred_node=self.client.node_id,
                role=role,
                driver=req_driver,
                provider_model=str(args.get("provider_model") or ""),
                reasoning_effort=args.get("reasoning_effort"),
                workspace_mode=str(args.get("workspace_mode") or default_ws),
                owned_paths=list(args.get("owned_paths") or []),
                resources=list(args.get("resources") or []),
                channels=channels,
                brief=str(args.get("brief") or ""),
                fork_from=args.get("fork_from"),
                n=int(args.get("n") or 1),
                tasks=list(args.get("tasks") or []),
                reuse_existing=bool(args.get("reuse_existing", True)),
                cold_spawn=bool(args.get("cold_spawn", False)),
                compact_response=not verbose_add,
                force=bool(args.get("force", False)),
                added_by=self.member_name,
                **single_extra,
                **ep_add,
            )
            return _shrink_mcp_compact_payload(add_single_res, max_bytes=4300) if not verbose_add else add_single_res

        if action == "wake":
            target_member = str(args["name"])
            wake_prompt = str(args.get("prompt") or args.get("brief") or args.get("topic") or "").strip()
            wake_extra: Dict[str, Any] = {}
            for opt_w_k in ("timeout_sec", "max_timeout_sec", "idle_timeout_sec"):
                if args.get(opt_w_k) is not None:
                    wake_extra[opt_w_k] = args[opt_w_k]
            return self.client.member_action(
                sid,
                target_member,
                action="wake",
                prompt=wake_prompt,
                force=bool(args.get("force", False)),
                reason=str(args.get("reason") or "mcp_wake"),
                **wake_extra,
                **self._coord_epoch_kwargs(swarm_id=sid),
            )

        if action == "model":
            target_member = str(args.get("name") or self.member_name)
            return self.client.update_member(
                sid,
                target_member,
                action="model",
                provider_model=str(args.get("provider_model") or ""),
                reasoning_effort=args.get("reasoning_effort"),
                force=bool(args.get("force", False)),
                reason=str(args.get("reason") or "mcp_model_switch"),
                actor=self.member_name,
                **self._coord_epoch_kwargs(swarm_id=sid),
            )

        if action == "kill":
            target_member = str(args["name"])
            return self.client.update_member(
                sid,
                target_member,
                action="kill",
                force=bool(args.get("force", False)),
                reason=str(args.get("reason") or "killed_by_coordinator"),
                actor=self.member_name,
                **self._coord_epoch_kwargs(swarm_id=sid),
            )

        if action == "merge":
            target_member = str(args["name"])
            return self.client.member_action(
                sid,
                target_member,
                action="approve_merge",
                force=bool(args.get("force", False)),
                reason=str(args.get("reason") or "merged_by_coordinator"),
                **self._coord_epoch_kwargs(swarm_id=sid),
            )

        if action == "compact":
            summary_txt = str(args.get("summary") or args.get("brief") or args.get("topic") or "").strip()
            if not summary_txt:
                raise ValueError("swarm(action='compact') 需要提供 summary 阶段总结文本")
            ep_kw_c = self._coord_epoch_kwargs(swarm_id=sid)
            compacted = self.client.compact_swarm(
                sid,
                summary=summary_txt,
                author=self.member_name,
                channel=str(args.get("channel") or "main"),
                **ep_kw_c,
            )
            c_seq = int(compacted.get("compact_seq") or 0)
            if c_seq > 0:
                self.last_seq = max(self.last_seq, c_seq)
            return compacted

        raise ValueError(f"Unsupported swarm action: {action}")


def read_jsonrpc_message(stream: BinaryIO) -> Tuple[Optional[Dict[str, Any]], str]:
    """同时兼容标准 MCP 换行分隔 JSON 与 LSP Content-Length 帧格式的 stdio 读取器。"""
    while True:
        line = stream.readline()
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{"):
            return json.loads(stripped.decode("utf-8")), "ndjson"
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            if not body:
                return None, "lsp"
            return json.loads(body.decode("utf-8")), "lsp"


def write_jsonrpc_message(stream: BinaryIO, message: Dict[str, Any], framing: str = "ndjson") -> None:
    encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def handle_jsonrpc_request(session: SwarmMcpSession, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = str(msg.get("method") or "")
    req_id = msg.get("id")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    # JSON-RPC Notification（无 id 字段）无需返回响应帧
    if req_id is None:
        return None

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or "2024-11-05")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "matrix-swarm", "version": "0.2.0"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": session.get_tools_schema()}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            out = session.dispatch_tool(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(out, ensure_ascii=False, separators=(",", ":")),
                        }
                    ],
                    "isError": False,
                },
            }
        except Exception as exc:
            err_payload: Dict[str, Any] = {"error": str(exc)}
            if isinstance(exc, SwarmApiError) and exc.detail is not None:
                err_payload["status_code"] = exc.status_code
                err_payload["detail"] = exc.detail
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(err_payload, ensure_ascii=False, indent=2),
                        }
                    ],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def run_mcp_stdio_loop(session: SwarmMcpSession) -> int:
    in_stream = sys.stdin.buffer
    out_stream = sys.stdout.buffer
    while True:
        try:
            req, framing = read_jsonrpc_message(in_stream)
        except ValueError as exc:
            write_jsonrpc_message(
                out_stream,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
            )
            continue
        if req is None:
            return 0
        resp = handle_jsonrpc_request(session, req)
        if resp is not None:
            write_jsonrpc_message(out_stream, resp, framing=framing)


def build_mcp_install_snippets(script_path: str) -> Dict[str, Any]:
    """生成 Antigravity / Claude Code / Codex CLI 挂载 matrix-swarm MCP 的标准配置片段。"""
    python_exe = sys.executable or "python3"
    return {
        "antigravity_mcp_config_json": {
            "mcpServers": {
                "matrix-swarm": {
                    "command": python_exe,
                    "args": [script_path, "mcp", "--agent-kind", "antigravity"],
                }
            }
        },
        "claude_code_command": (
            f"claude mcp add matrix-swarm -- {python_exe} {script_path} mcp --agent-kind claude"
        ),
        "codex_config_toml": (
            "[mcp_servers.matrix_swarm]\n"
            f'command = "{python_exe}"\n'
            f'args = ["{script_path}", "mcp", "--agent-kind", "codex"]\n'
        ),
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Matrix Swarm CLI & stdio MCP Server")
    parser.add_argument("--hub-url", default=None, help="Override Matrix Hub URL")
    parser.add_argument("--token", default=None, help="Override node Bearer token")
    parser.add_argument("--node-id", default=None, help="Override local node ID")

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_mcp = sub.add_parser("mcp", help="Run JSON-RPC 2.0 stdio MCP server")
    p_mcp.add_argument("--swarm-id", default=None)
    p_mcp.add_argument("--member", default=None)
    p_mcp.add_argument(
        "--agent-kind",
        default="antigravity",
        choices=["antigravity", "claude", "codex", "human", "cli"],
    )

    p_probe = sub.add_parser("probe-models", help="Probe local Paseo/CLI models and optionally sync to Hub")
    p_probe.add_argument("--sync", action="store_true", help="Upload probed catalog to Hub")

    p_quotas = sub.add_parser("quotas", help="Inspect or zero-token sync unified AI subscription quotas")
    p_quotas.add_argument("--sync", action="store_true", help="Probe local/AI-Hub quotas and upload to Hub")
    p_quotas.add_argument("--refresh", action="store_true", help="Force Paseo usage refresh during sync")
    p_quotas.add_argument("--local-only", action="store_true", help="Print local probe JSON without contacting Hub")

    p_wg = sub.add_parser("workgroups", help="List active Matrix Swarm workgroups")
    p_wg.add_argument("--all", action="store_true", help="Include completed/archived workgroups")
    p_wg.add_argument("--project", default=None)

    p_join = sub.add_parser("join", help="Attach an external session to an existing Matrix Swarm workgroup")
    p_join.add_argument("target", nargs="?", default="", help="swarm_id, project name, title keyword, or 'latest'")
    p_join.add_argument("--as", dest="member_name", default=None, help="Collaborator handle (e.g. codex-peer)")
    p_join.add_argument("--role", default="verifier", choices=["author", "sub-author", "verifier", "visual-verifier", "researcher"])
    p_join.add_argument("--agent-kind", default="codex", choices=["antigravity", "claude", "codex", "human", "cli"])
    p_join.add_argument("--intro", default="", help="Optional intro/conclusion posted upon joining")

    p_models = sub.add_parser("models", help="List available models across Matrix nodes")
    p_models.add_argument("--target-node", default=None)

    p_init = sub.add_parser("init", help="Initialize a new Matrix Swarm")
    p_init.add_argument("--title", required=True)
    p_init.add_argument("--project", default=None)
    p_init.add_argument("--repo-root", default=None)
    p_init.add_argument("--merge-policy", default="coordinator", choices=["coordinator", "human_approve"])
    p_init.add_argument("--model-routing", default="hetero-review", choices=["hetero-review", "uniform", "manual"])

    p_list = sub.add_parser("list", help="List swarms")
    p_list.add_argument("--status", default="active", choices=["active", "all", "completed", "archived"])
    p_list.add_argument("--project", default=None)

    p_status = sub.add_parser("status", help="Inspect a swarm's members, channels & recent posts")
    p_status.add_argument("swarm_id")

    p_post = sub.add_parser("post", help="Post a message to a swarm board")
    p_post.add_argument("swarm_id")
    p_post.add_argument("text")
    p_post.add_argument("--author", default="coordinator")
    p_post.add_argument("--channel", default="main")

    p_compact = sub.add_parser("compact", help="Post an [epoch] summary and advance board compact_seq watermark")
    p_compact.add_argument("swarm_id")
    p_compact.add_argument("summary")
    p_compact.add_argument("--author", default="coordinator")
    p_compact.add_argument("--channel", default="main")

    p_read = sub.add_parser("read", help="Read messages from a swarm board")
    p_read.add_argument("swarm_id")
    p_read.add_argument("--since", type=int, default=0)
    p_read.add_argument("--seq", type=int, default=None, help="Read a specific #seq post")
    p_read.add_argument("--full", action="store_true", help="Disable byte-budget folding and epoch compaction")
    p_read.add_argument("--max-bytes", type=int, default=24576)
    p_read.add_argument("--channel", default=None)
    p_read.add_argument("--member", default=None)

    p_wait = sub.add_parser("wait", help="Wait for new @mentions or posts on a swarm board")
    p_wait.add_argument("swarm_id")
    p_wait.add_argument("--member", default="coordinator")
    p_wait.add_argument("--since", type=int, default=0)
    p_wait.add_argument("--all-posts", action="store_true")
    p_wait.add_argument("--wait-sec", type=float, default=120.0)

    p_inst = sub.add_parser("install-mcp", help="Print MCP config snippets for AGY / Claude Code / Codex")
    p_inst.add_argument("--write-agy", action="store_true", help="Merge matrix-swarm into ~/.gemini/config/mcp_config.json if empty/safe")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.cmd == "install-mcp":
        script_path = str(Path(__file__).resolve())
        snippets = build_mcp_install_snippets(script_path)
        if args.write_agy:
            agy_cfg_path = Path.home() / ".gemini" / "config" / "mcp_config.json"
            agy_cfg_path.parent.mkdir(parents=True, exist_ok=True)
            existing: Dict[str, Any] = {}
            if agy_cfg_path.is_file() and agy_cfg_path.stat().st_size > 0:
                existing = json.loads(agy_cfg_path.read_text(encoding="utf-8"))
            servers = existing.setdefault("mcpServers", {})
            servers["matrix-swarm"] = snippets["antigravity_mcp_config_json"]["mcpServers"]["matrix-swarm"]
            agy_cfg_path.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            snippets["written_to"] = str(agy_cfg_path)
        print(json.dumps(snippets, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "probe-models" and not args.sync:
        print(json.dumps({"models": probe_local_models()}, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "quotas" and args.local_only:
        _, _, det_node = discover_config(node_id=args.node_id)
        print(
            json.dumps(
                {
                    "items": probe_local_quotas(
                        det_node or "local",
                        include_ai_hub=True,
                        force_refresh_paseo=args.refresh,
                    )
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    try:
        client = MatrixSwarmClient(
            hub_url=args.hub_url,
            token=args.token,
            node_id=args.node_id,
        )
        if args.cmd == "mcp":
            session = SwarmMcpSession(
                client,
                default_swarm_id=args.swarm_id,
                default_member=args.member,
                agent_kind=args.agent_kind,
            )
            return run_mcp_stdio_loop(session)

        if args.cmd == "probe-models":
            items = probe_local_models()
            res = client.sync_models(items, replace_all=True)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "quotas":
            if args.sync or args.refresh:
                q_items = probe_local_quotas(
                    client.node_id,
                    include_ai_hub=True,
                    force_refresh_paseo=args.refresh,
                )
                res = client.sync_quotas(q_items, source="cli_sync")
            else:
                repo_root, _, _ = detect_git_context()
                res = client.get_quotas(home_node=client.node_id, repo_root=repo_root)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "workgroups":
            st = "all" if args.all else "active"
            print(json.dumps(client.list_swarms(status=st, project=args.project), indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "join":
            repo_root, _, _ = detect_git_context()
            target = str(args.target or "").strip()
            sid = target if target.startswith("swm_") else None
            q_str = "" if sid else target
            res = client.join_workgroup(
                swarm_id=sid,
                query=q_str,
                project=extract_path_basename(repo_root) if repo_root else "",
                repo_root=repo_root,
                name=args.member_name,
                role=args.role,
                agent_kind=args.agent_kind,
                intro=args.intro,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "models":
            res = client.list_models(node_id=args.target_node)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "init":
            session = SwarmMcpSession(client)
            res = session.dispatch_tool(
                "swarm",
                {
                    "action": "init",
                    "title": args.title,
                    "project": args.project,
                    "repo_root": args.repo_root,
                    "merge_policy": args.merge_policy,
                    "model_routing": args.model_routing,
                },
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "list":
            print(json.dumps(client.list_swarms(status=args.status, project=args.project), indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "status":
            print(json.dumps(client.get_swarm(args.swarm_id, include_patches=False), indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "post":
            print(
                json.dumps(
                    client.post_message(args.swarm_id, text=args.text, author=args.author, channel=args.channel),
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        if args.cmd == "compact":
            print(
                json.dumps(
                    client.compact_swarm(args.swarm_id, summary=args.summary, author=args.author, channel=args.channel),
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        if args.cmd == "read":
            print(
                json.dumps(
                    client.read_board(
                        args.swarm_id,
                        since=args.since,
                        seq=args.seq,
                        channel=args.channel,
                        member_name=args.member,
                        max_bytes=args.max_bytes,
                        full=args.full,
                    ),
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        if args.cmd == "wait":
            print(
                json.dumps(
                    client.wait_board(
                        args.swarm_id,
                        member_name=args.member,
                        since=args.since,
                        mentions_only=not args.all_posts,
                        wait_sec=args.wait_sec,
                    ),
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
    except Exception as exc:
        sys.stderr.write(f"matrix-swarm error: {exc}\n")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
