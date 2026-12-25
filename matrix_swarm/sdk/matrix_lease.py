#!/usr/bin/env python3
"""全开发矩阵跨主机/跨会话资源租约 CLI（单文件零第三方依赖，兼容 Python 3.8+）。"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
import urllib.error
import urllib.parse
import urllib.request

# Ensure `import matrix_lease` and `from matrix_swarm.sdk import matrix_lease` share one singleton module.
sys.modules.setdefault("matrix_lease", sys.modules[__name__])
sys.modules.setdefault("matrix_swarm.sdk.matrix_lease", sys.modules[__name__])

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFLICT = 2
EXIT_LOCAL_GPU_BUSY = 3
EXIT_LOCAL_EXTERNAL_RESERVED = 4
EXIT_LOCAL_GPUBOOK_RESERVED = EXIT_LOCAL_EXTERNAL_RESERVED

DEFAULT_TTL_SEC = 1800
DEFAULT_TIMEOUT_SEC = 10.0
DEFAULT_BUSY_MEM_MB = 1500.0
DEFAULT_HUB_URL = "http://127.0.0.1:18770"
DEFAULT_EXTERNAL_BOOKING_URL = ""
DEFAULT_EXTERNAL_SELF_OWNERS: Tuple[str, ...] = ()

_GPU_KEY_RE = re.compile(r"^gpu:([a-z0-9._-]+):(\d+)$")
_VALID_AGENT_KINDS = ("antigravity", "claude", "codex", "human", "cli")


def default_config_paths() -> List[Path]:
    """返回当前系统下 matrix-agent 配置文件的默认检索路径列表。"""
    paths: List[Path] = [
        Path.home() / ".config" / "matrix-agent" / "config.toml",
    ]
    if sys.platform == "darwin":
        paths.append(Path.home() / "Library" / "Application Support" / "matrix-agent" / "config.toml")
    if sys.platform.startswith("win"):
        program_data = os.environ.get("ProgramData") or r"C:\ProgramData"
        paths.append(Path(program_data) / "matrix-agent" / "config.toml")
    else:
        paths.append(Path("/etc/matrix-agent/config.toml"))
    return paths


def _strip_toml_comment(line: str) -> str:
    """剥离 TOML 行内非引号包裹的注释部分。"""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "'" and not in_double:
            in_single = not in_single
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _parse_simple_toml(text: str) -> Dict[str, Any]:
    """解析极简顶层 TOML 键值配置（零外部依赖，兼容 Python 3.8）。"""
    result: Dict[str, Any] = {}
    for raw_line in text.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            # 跳过段头，仅解析基础键值
            continue
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        val = raw_val.strip()
        if not key or not val:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            inner = val[1:-1]
            if val[0] == '"':
                inner = inner.replace(r"\\", "\\").replace(r"\"", '"')
            result[key] = inner
        elif val.lower() == "true":
            result[key] = True
        elif val.lower() == "false":
            result[key] = False
        else:
            try:
                result[key] = int(val)
            except ValueError:
                try:
                    result[key] = float(val)
                except ValueError:
                    result[key] = val
    return result


def _default_local_node_token_path() -> Path:
    data_dir = Path(os.environ.get("MATRIX_DATA_DIR") or (Path.home() / ".matrix-swarm")).expanduser()
    return data_dir / "local-node-token"


def discover_config(
    *,
    hub_url: Optional[str] = None,
    token: Optional[str] = None,
    node_id: Optional[str] = None,
    config_paths: Optional[Sequence[Path]] = None,
) -> Tuple[Optional[str], Optional[str], str]:
    """按参数 > 环境变量 > 配置文件 > 本机自动引导令牌优先级解析 Hub 地址、Bearer Token 与本机节点名。"""
    resolved_hub = (hub_url or os.environ.get("MATRIX_HUB_URL") or "").strip() or None
    resolved_token = (
        token
        or os.environ.get("MATRIX_TOKEN")
        or os.environ.get("MATRIX_NODE_TOKEN")
        or ""
    ).strip() or None
    resolved_node = (node_id or os.environ.get("MATRIX_NODE_ID") or "").strip().lower() or None

    candidates = list(config_paths) if config_paths is not None else default_config_paths()
    for cfg_path in candidates:
        try:
            if not cfg_path.is_file():
                continue
            parsed = _parse_simple_toml(cfg_path.read_text(encoding="utf-8"))
        except OSError:
            continue

        cfg_hub = parsed.get("hub_url")
        cfg_tok = parsed.get("token")
        cfg_node = parsed.get("hostname_override")

        if not resolved_hub and isinstance(cfg_hub, str) and cfg_hub.strip():
            resolved_hub = cfg_hub.strip()
        if not resolved_token and isinstance(cfg_tok, str) and cfg_tok.strip():
            resolved_token = cfg_tok.strip()
        if not resolved_node and isinstance(cfg_node, str) and cfg_node.strip():
            resolved_node = cfg_node.strip().lower()

        if resolved_hub and resolved_token and resolved_node:
            break

    if config_paths is None and not resolved_token:
        local_tok_path = _default_local_node_token_path()
        try:
            if local_tok_path.is_file():
                tok_txt = local_tok_path.read_text(encoding="utf-8").strip()
                if tok_txt:
                    resolved_token = tok_txt
                    if not resolved_hub:
                        resolved_hub = DEFAULT_HUB_URL
                    if not resolved_node:
                        resolved_node = (os.environ.get("MATRIX_LOCAL_NODE_ID") or "local").strip().lower() or "local"
        except OSError:
            pass

    if resolved_hub:
        resolved_hub = resolved_hub.rstrip("/")
    if not resolved_node:
        resolved_node = socket.gethostname().split(".")[0].lower() or "unknown"
    return resolved_hub, resolved_token, resolved_node


def detect_agent_identity(
    *,
    local_node: str,
    holder: Optional[str] = None,
    agent_kind: Optional[str] = None,
    environ: Optional[Dict[str, str]] = None,
) -> Tuple[str, str]:
    """根据环境变量与显式参数自动识别 (holder, agent_kind)。"""
    env = os.environ if environ is None else environ
    node = (local_node or "unknown").strip().lower()

    inferred_kind = "cli"
    inferred_id = ""

    agy_conv = (env.get("ANTIGRAVITY_CONVERSATION_ID") or env.get("AGY_CONVERSATION_ID") or "").strip()
    if agy_conv:
        inferred_kind = "antigravity"
        inferred_id = agy_conv[:8]
    elif any(k.startswith("CLAUDE") for k in env):
        inferred_kind = "claude"
        cid = (
            env.get("CLAUDE_SESSION_ID")
            or env.get("CLAUDE_CONVERSATION_ID")
            or env.get("CLAUDE_CODE_SESSION_ID")
            or ""
        ).strip()
        inferred_id = cid[:8] if cid else f"ppid{os.getppid()}"
    elif any(k.startswith("CODEX") for k in env):
        inferred_kind = "codex"
        cid = (env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID") or "").strip()
        inferred_id = cid[:8] if cid else f"ppid{os.getppid()}"
    else:
        try:
            user = getpass.getuser()
        except Exception:
            user = "user"
        inferred_id = f"{user}#{os.getppid()}"

    final_kind = (agent_kind or env.get("MATRIX_AGENT_KIND") or inferred_kind).strip().lower()
    if final_kind not in _VALID_AGENT_KINDS:
        final_kind = "cli"

    final_holder = (holder or env.get("MATRIX_HOLDER") or "").strip()
    if not final_holder:
        final_holder = f"{final_kind}:{node}:{inferred_id}"

    return final_holder[:128], final_kind


def parse_gpu_resource_key(resource_key: str) -> Optional[Tuple[str, int]]:
    """解析 gpu:<node>:<idx> 格式资源键。"""
    m = _GPU_KEY_RE.fullmatch(resource_key.strip())
    if not m:
        return None
    return m.group(1), int(m.group(2))


def parse_iso_timestamp(value: Any) -> Optional[float]:
    """解析 ISO8601 时间字符串为 Unix 时间戳（兼容 trailing Z，支持 Python 3.8）。"""
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def check_local_gpu_busy(
    gpu_idx: int,
    *,
    threshold_mb: float = DEFAULT_BUSY_MEM_MB,
) -> Optional[Dict[str, Any]]:
    """通过本机 nvidia-smi 检测指定卡当前显存占用，超过阈值返回占用信息 dict。"""
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,memory.used,memory.total,name",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
    except Exception:
        return None

    if proc.returncode != 0 or not proc.stdout:
        return None

    for line in proc.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            idx = int(parts[0])
            used_mb = float(parts[1])
            total_mb = float(parts[2])
        except ValueError:
            continue
        name = ",".join(parts[3:]).strip() if len(parts) > 3 else ""
        if idx == gpu_idx and used_mb >= threshold_mb:
            return {
                "index": idx,
                "mem_used_mb": round(used_mb, 1),
                "mem_total_mb": round(total_mb, 1),
                "name": name,
                "threshold_mb": threshold_mb,
            }
    return None


def _has_proxy_env() -> bool:
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        if os.environ.get(key):
            return True
    return False


def _parse_owner_csv(raw: str) -> Set[str]:
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def resolve_external_booking_url(
    cli_value: Optional[str] = None,
    *,
    config_paths: Optional[Sequence[Path]] = None,
) -> str:
    """按 CLI 参数 > MATRIX_EXTERNAL_BOOKING_URL > 配置文件 > 默认值解析外部预约守卫 URL。"""
    if cli_value is not None:
        return cli_value.strip()
    env_val = os.environ.get("MATRIX_EXTERNAL_BOOKING_URL")
    if env_val is not None:
        return env_val.strip()

    candidates = list(config_paths) if config_paths is not None else default_config_paths()
    for cfg_path in candidates:
        try:
            if not cfg_path.is_file():
                continue
            parsed = _parse_simple_toml(cfg_path.read_text(encoding="utf-8"))
        except OSError:
            continue
        cfg_url = parsed.get("external_booking_url")
        if isinstance(cfg_url, str) and cfg_url.strip():
            return cfg_url.strip()

    return DEFAULT_EXTERNAL_BOOKING_URL


def resolve_external_self_owners(
    cli_value: Optional[str] = None,
    *,
    config_paths: Optional[Sequence[Path]] = None,
) -> Set[str]:
    """按 CLI 参数 > MATRIX_EXTERNAL_SELF_OWNERS > 配置文件 > 默认值解析本机外部预约自有豁免集合。"""
    if cli_value is not None:
        return _parse_owner_csv(cli_value)
    if "MATRIX_EXTERNAL_SELF_OWNERS" in os.environ:
        return _parse_owner_csv(os.environ.get("MATRIX_EXTERNAL_SELF_OWNERS") or "")

    candidates = list(config_paths) if config_paths is not None else default_config_paths()
    for cfg_path in candidates:
        try:
            if not cfg_path.is_file():
                continue
            parsed = _parse_simple_toml(cfg_path.read_text(encoding="utf-8"))
        except OSError:
            continue
        cfg_owners = parsed.get("external_self_owners")
        if isinstance(cfg_owners, str):
            return _parse_owner_csv(cfg_owners)

    return {item.strip().lower() for item in DEFAULT_EXTERNAL_SELF_OWNERS if item.strip()}


def check_local_external_booking(
    gpu_idx: int,
    *,
    url: str = DEFAULT_EXTERNAL_BOOKING_URL,
    now_ts: Optional[float] = None,
    timeout: float = 1.5,
    self_owners: Optional[Sequence[str]] = None,
) -> Optional[Dict[str, Any]]:
    """查询外部 GPU 预约接口，仅当配置了 url 且当前时间落入非己方 active 预约 [start, end) 时返回命中条目。"""
    clean_url = (url or "").strip()
    if not clean_url:
        return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(clean_url, method="GET", headers={"Accept": "application/json"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    if not isinstance(payload, dict):
        return None
    reservations = payload.get("reservations")
    if not isinstance(reservations, list):
        return None

    now = time.time() if now_ts is None else float(now_ts)
    ignore_owners = {
        str(o).strip().lower()
        for o in (DEFAULT_EXTERNAL_SELF_OWNERS if self_owners is None else self_owners)
        if str(o).strip()
    }
    for item in reservations:
        if not isinstance(item, dict):
            continue
        if str(item.get("status", "")).lower() != "active":
            continue
        gpus = item.get("gpus")
        if not isinstance(gpus, list):
            continue
        try:
            gpu_indices = [int(g) for g in gpus]
        except (ValueError, TypeError):
            continue
        if gpu_idx not in gpu_indices:
            continue
        start_ts = parse_iso_timestamp(item.get("start"))
        end_ts = parse_iso_timestamp(item.get("end"))
        if start_ts is not None and end_ts is not None and start_ts <= now < end_ts:
            owner = str(item.get("owner") or "").strip().lower()
            if owner and owner in ignore_owners:
                continue
            return item
    return None


class HubHttpError(Exception):
    """封装 Hub 返回的非 2xx HTTP 状态与 JSON detail。"""

    def __init__(self, status_code: int, body: Any, raw_text: str) -> None:
        super().__init__(f"HTTP {status_code}: {raw_text}")
        self.status_code = status_code
        self.body = body
        self.raw_text = raw_text

    def detail_dict(self) -> Dict[str, Any]:
        if isinstance(self.body, dict):
            d = self.body.get("detail")
            if isinstance(d, dict):
                return d
            return self.body
        return {}

    def error_code(self) -> str:
        d = self.detail_dict()
        code = d.get("code")
        return str(code) if code else f"HTTP_{self.status_code}"

    def error_message(self) -> str:
        d = self.detail_dict()
        if d.get("message"):
            return str(d["message"])
        if isinstance(self.body, dict) and self.body.get("detail"):
            return str(self.body["detail"])
        return self.raw_text or f"HTTP {self.status_code}"


class HubClient:
    """面向 Matrix Monitor Hub /ingest/v1/leases* 的直连优先客户端。"""

    def __init__(
        self,
        hub_url: str,
        token: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_SEC,
        allow_proxy_fallback: bool = True,
    ) -> None:
        self.hub_url = hub_url.rstrip("/")
        self.token = token
        self.timeout = float(timeout)
        self.allow_proxy_fallback = bool(allow_proxy_fallback)
        self._direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._proxy_opener = urllib.request.build_opener()

    def request_json(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        url = f"{self.hub_url}{path}"
        if query:
            clean_q = {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in query.items() if v is not None}
            if clean_q:
                url = f"{url}?{urllib.parse.urlencode(clean_q)}"

        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"

        t = self.timeout if timeout is None else float(timeout)
        req_direct = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with self._direct_opener.open(req_direct, timeout=t) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {"detail": raw}
            raise HubHttpError(exc.code, body, raw) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as direct_exc:
            if not (self.allow_proxy_fallback and _has_proxy_env()):
                raise ConnectionError(f"直连 Hub 失败 ({url}): {direct_exc}") from direct_exc

            req_proxy = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
            try:
                with self._proxy_opener.open(req_proxy, timeout=t) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
                try:
                    body = json.loads(raw) if raw else {}
                except ValueError:
                    body = {"detail": raw}
                raise HubHttpError(exc.code, body, raw) from exc
            except Exception as proxy_exc:
                raise ConnectionError(
                    f"直连与系统代理均失败 ({url}): direct={direct_exc}; proxy={proxy_exc}"
                ) from proxy_exc


def _fmt_duration(seconds: int) -> str:
    sec = max(0, int(seconds))
    if sec >= 3600:
        return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"
    if sec >= 60:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec}s"


def format_overview_text(data: Dict[str, Any]) -> str:
    """将 /ingest/v1/leases/overview 响应格式化为人类与 Agent 易读的摘要文本。"""
    lines: List[str] = []
    server_time = data.get("server_time")
    active_leases = data.get("active_leases") or []
    lines.append(f"=== Matrix Resource Overview (server_time={server_time}, active_leases={len(active_leases)}) ===")

    colab = data.get("colab_summary") or {}
    if colab.get("available"):
        ccu = colab.get("ccu") or {}
        sessions = colab.get("active_sessions") or []
        bal = ccu.get("balance")
        burn = ccu.get("burn_rate") if ccu.get("burn_rate") is not None else ccu.get("burn_rate_per_hour")
        left_h = ccu.get("estimated_hours_left")
        bal_s = f"{bal:.2f}" if isinstance(bal, (int, float)) else str(bal)
        burn_s = f"{burn:.2f}/h" if isinstance(burn, (int, float)) else (f"{burn}/h" if burn is not None else "-")
        left_s = f", est_left={left_h:.1f}h" if isinstance(left_h, (int, float)) else ""
        lines.append(
            f"[Cloud Bridge] available=True, balance={bal_s} CCU, "
            f"burn_rate={burn_s}{left_s}, active_sessions={len(sessions)}"
        )
        for sess in sessions:
            if isinstance(sess, dict):
                sname = sess.get("session_name") or sess.get("name") or sess.get("id")
                sgpu = sess.get("gpu_type") or sess.get("gpu") or sess.get("accelerator")
                sstate = sess.get("status") or sess.get("state")
                smu = sess.get("mem_used_mb")
                smt = sess.get("mem_total_mb")
                mem_s = (
                    f" ({smu:.0f}/{smt:.0f} MiB)"
                    if isinstance(smu, (int, float)) and isinstance(smt, (int, float))
                    else ""
                )
                proj_s = f" project={sess.get('project')}" if sess.get("project") else ""
                lines.append(
                    f"  - colab:{sname} | gpu={sgpu}{mem_s} | status={sstate}{proj_s}"
                )

    ext_resv = data.get("external_reservations") or {}
    ext_items = ext_resv.get("items") or []
    if ext_resv.get("available") is False:
        lines.append(f"[External Booking] available=False ({ext_resv.get('error', 'unknown')})")
    elif ext_items:
        lines.append(f"[External Booking] reservations={len(ext_items)}")

    nodes = data.get("nodes") or []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = node.get("id")
        st = node.get("status")
        cpu = node.get("cpu_pct")
        mem_u = node.get("mem_used_gb")
        mem_t = node.get("mem_total_gb")
        cpu_str = f"{cpu:.1f}%" if isinstance(cpu, (int, float)) else "-"
        mem_str = f"{mem_u}/{mem_t}GB" if isinstance(mem_u, (int, float)) and isinstance(mem_t, (int, float)) else "-"
        gpus = node.get("gpus") or []
        nleases = node.get("node_leases") or []
        runs = node.get("active_runs") or []
        lines.append(
            f"\n[{nid}] ({node.get('slot_code', '-')}) status={st} cpu={cpu_str} ram={mem_str} "
            f"gpus={len(gpus)} leases={len(nleases)} runs={len(runs)}"
        )
        for g in gpus:
            if not isinstance(g, dict):
                continue
            rkey = g.get("resource_key")
            gname = g.get("name") or "GPU"
            mu = g.get("mem_used_mb", 0)
            mt = g.get("mem_total_mb", 0)
            avail = g.get("availability", "UNKNOWN")
            extra = ""
            lease = g.get("lease")
            resv = g.get("gpubook_reservation")
            if isinstance(lease, dict):
                rem = _fmt_duration(int(lease.get("remaining_sec") or 0))
                extra = f" | holder={lease.get('holder')} task={lease.get('task') or '-'} rem={rem} id={lease.get('lease_id')}"
            elif isinstance(resv, dict):
                self_tag = " (self)" if g.get("gpubook_is_self") else ""
                extra = f" | booked_by={resv.get('owner')}{self_tag} until={resv.get('end')}"
            lines.append(f"  * {rkey} [{avail}] {gname} ({mu:.0f}/{mt:.0f} MiB){extra}")
        for lse in nleases:
            if isinstance(lse, dict):
                rkey = str(lse.get("resource_key", ""))
                if not rkey.startswith("gpu:"):
                    rem = _fmt_duration(int(lse.get("remaining_sec") or 0))
                    lines.append(
                        f"  * {rkey} [LEASED] holder={lse.get('holder')} "
                        f"task={lse.get('task') or '-'} rem={rem} id={lse.get('lease_id')}"
                    )

    if active_leases:
        lines.append("\n[All Active Leases]")
        for lse in active_leases:
            if isinstance(lse, dict):
                rem = _fmt_duration(int(lse.get("remaining_sec") or 0))
                lines.append(
                    f"  - {lse.get('lease_id')} | {lse.get('resource_key')} | "
                    f"holder={lse.get('holder')} ({lse.get('agent_kind')}) | "
                    f"project={lse.get('project') or '-'} | task={lse.get('task') or '-'} | rem={rem}"
                )
    return "\n".join(lines)


def format_leases_text(leases: List[Dict[str, Any]]) -> str:
    """格式化租约列表为纯文本输出。"""
    if not leases:
        return "当前无符合条件的资源租约。"
    lines = [f"共 {len(leases)} 条租约:"]
    for lse in leases:
        rem = _fmt_duration(int(lse.get("remaining_sec") or 0))
        lines.append(
            f"  - {lse.get('lease_id')} | {lse.get('status')} | {lse.get('resource_key')} | "
            f"node={lse.get('target_node')} | holder={lse.get('holder')} ({lse.get('agent_kind')}) | "
            f"project={lse.get('project') or '-'} | task={lse.get('task') or '-'} | rem={rem}"
        )
    return "\n".join(lines)


def _emit_output(payload: Any, *, as_json: bool, text: Optional[str] = None, stream: Any = None) -> None:
    out = sys.stdout if stream is None else stream
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=out)
    else:
        print(text if text is not None else json.dumps(payload, ensure_ascii=False), file=out)


def _perform_acquire(
    client: HubClient,
    *,
    local_node: str,
    resource_key: str,
    holder: str,
    agent_kind: str,
    project: str,
    task: str,
    pid: Optional[int],
    ttl_sec: int,
    target_node: Optional[str],
    allow_shared: bool,
    skip_local_checks: bool,
    busy_threshold_mb: float,
    external_booking_url: str = "",
    external_self_owners: Optional[Sequence[str]] = None,
    as_json: bool,
) -> Tuple[int, Optional[Dict[str, Any]]]:
    """执行本地前置守卫并向 Hub 申请租约，返回 (exit_code, response_dict)。"""
    parsed_gpu = parse_gpu_resource_key(resource_key)
    if parsed_gpu is not None and not allow_shared and not skip_local_checks:
        gpu_node, gpu_idx = parsed_gpu
        if gpu_node == local_node and (external_booking_url or "").strip():
            resv = check_local_external_booking(
                gpu_idx,
                url=external_booking_url,
                self_owners=external_self_owners,
            )
            if resv is not None:
                err_obj = {
                    "ok": False,
                    "code": "LOCAL_EXTERNAL_BOOKING_RESERVED",
                    "message": (
                        f"本地外部预约守卫拦截: GPU {gpu_idx} 正被 {resv.get('owner') or '他人'} "
                        f"占用至 {resv.get('end')}"
                    ),
                    "reservation": resv,
                }
                _emit_output(
                    err_obj,
                    as_json=as_json,
                    text=f"[BLOCKED RC=4 LOCAL_EXTERNAL_BOOKING_RESERVED] {err_obj['message']}",
                    stream=sys.stderr,
                )
                return EXIT_LOCAL_EXTERNAL_RESERVED, err_obj

        if gpu_node == local_node:
            busy = check_local_gpu_busy(gpu_idx, threshold_mb=busy_threshold_mb)
            if busy is not None:
                err_obj = {
                    "ok": False,
                    "code": "LOCAL_GPU_BUSY",
                    "message": (
                        f"本地 nvidia-smi 检测到 {local_node} GPU {gpu_idx} ({busy.get('name')}) "
                        f"显存已用 {busy['mem_used_mb']:.0f} MiB >= {busy_threshold_mb:.0f} MiB，"
                        f"拒绝抢锁（如需共享请显式传 --allow-shared）"
                    ),
                    "gpu": busy,
                }
                _emit_output(
                    err_obj,
                    as_json=as_json,
                    text=f"[BLOCKED RC=3 LOCAL_GPU_BUSY] {err_obj['message']}",
                    stream=sys.stderr,
                )
                return EXIT_LOCAL_GPU_BUSY, err_obj

    req_body: Dict[str, Any] = {
        "resource_key": resource_key,
        "target_node": target_node,
        "holder": holder,
        "agent_kind": agent_kind,
        "project": project,
        "task": task,
        "pid": pid,
        "ttl_sec": int(ttl_sec),
        "allow_shared_gpu": bool(allow_shared),
        "meta": {"local_node": local_node},
    }

    try:
        resp = client.request_json("POST", "/ingest/v1/leases/acquire", payload=req_body)
        return EXIT_OK, resp
    except HubHttpError as exc:
        if exc.status_code == 409:
            code = exc.error_code()
            msg = exc.error_message()
            err_obj = {
                "ok": False,
                "status_code": 409,
                "code": code,
                "message": msg,
                "detail": exc.detail_dict(),
            }
            _emit_output(
                err_obj,
                as_json=as_json,
                text=f"[CONFLICT RC=2 {code}] {msg}",
                stream=sys.stderr,
            )
            return EXIT_CONFLICT, err_obj
        err_obj = {
            "ok": False,
            "status_code": exc.status_code,
            "code": exc.error_code(),
            "message": exc.error_message(),
        }
        _emit_output(
            err_obj,
            as_json=as_json,
            text=f"[ERROR {exc.status_code} {err_obj['code']}] {err_obj['message']}",
            stream=sys.stderr,
        )
        return EXIT_ERROR, err_obj
    except ConnectionError as exc:
        err_obj = {"ok": False, "code": "HUB_UNREACHABLE", "message": str(exc)}
        _emit_output(err_obj, as_json=as_json, text=f"[ERROR HUB_UNREACHABLE] {exc}", stream=sys.stderr)
        return EXIT_ERROR, err_obj


def _cmd_overview(client: HubClient, args: argparse.Namespace) -> int:
    try:
        data = client.request_json("GET", "/ingest/v1/leases/overview")
    except HubHttpError as exc:
        _emit_output(
            {"ok": False, "code": exc.error_code(), "message": exc.error_message()},
            as_json=args.json,
            text=f"[ERROR {exc.status_code}] {exc.error_message()}",
            stream=sys.stderr,
        )
        return EXIT_ERROR
    except ConnectionError as exc:
        _emit_output({"ok": False, "code": "HUB_UNREACHABLE", "message": str(exc)}, as_json=args.json, text=f"[ERROR] {exc}", stream=sys.stderr)
        return EXIT_ERROR

    _emit_output(data, as_json=args.json, text=format_overview_text(data))
    return EXIT_OK


def _cmd_list(client: HubClient, args: argparse.Namespace) -> int:
    query = {
        "node_id": args.node,
        "resource_key": args.resource,
        "include_inactive": args.all,
        "limit": args.limit,
    }
    try:
        data = client.request_json("GET", "/ingest/v1/leases", query=query)
    except HubHttpError as exc:
        _emit_output(
            {"ok": False, "code": exc.error_code(), "message": exc.error_message()},
            as_json=args.json,
            text=f"[ERROR {exc.status_code}] {exc.error_message()}",
            stream=sys.stderr,
        )
        return EXIT_ERROR
    except ConnectionError as exc:
        _emit_output({"ok": False, "code": "HUB_UNREACHABLE", "message": str(exc)}, as_json=args.json, text=f"[ERROR] {exc}", stream=sys.stderr)
        return EXIT_ERROR

    leases = data.get("leases") or []
    _emit_output(data, as_json=args.json, text=format_leases_text(leases))
    return EXIT_OK


def _cmd_acquire(client: HubClient, local_node: str, args: argparse.Namespace) -> int:
    holder, agent_kind = detect_agent_identity(
        local_node=local_node,
        holder=args.holder,
        agent_kind=args.agent_kind,
    )
    ext_booking_url = resolve_external_booking_url(cli_value=args.external_booking_url)
    ext_self_owners = sorted(resolve_external_self_owners(cli_value=args.external_self_owners))
    rc, resp = _perform_acquire(
        client,
        local_node=local_node,
        resource_key=args.resource_key,
        holder=holder,
        agent_kind=agent_kind,
        project=args.project or "",
        task=args.task or "",
        pid=args.pid,
        ttl_sec=args.ttl,
        target_node=args.target_node,
        allow_shared=args.allow_shared,
        skip_local_checks=args.skip_local_checks,
        busy_threshold_mb=args.busy_threshold_mb,
        external_booking_url=ext_booking_url,
        external_self_owners=ext_self_owners,
        as_json=args.json,
    )
    if rc != EXIT_OK or resp is None:
        return rc

    lse = resp.get("lease") or {}
    reused = bool(resp.get("reused"))
    _emit_output(
        resp,
        as_json=args.json,
        text=(
            f"[ACQUIRED{' (REUSED)' if reused else ''}] lease_id={lse.get('lease_id')} "
            f"resource={lse.get('resource_key')} holder={lse.get('holder')} "
            f"ttl={lse.get('ttl_sec')}s expires_at={lse.get('expires_at')}"
        ),
    )
    return EXIT_OK


def _cmd_renew(client: HubClient, local_node: str, args: argparse.Namespace) -> int:
    holder, _ = detect_agent_identity(local_node=local_node, holder=args.holder, agent_kind=None)
    body: Dict[str, Any] = {"holder": args.holder if args.holder is not None else holder}
    if args.ttl is not None:
        body["ttl_sec"] = int(args.ttl)
    try:
        data = client.request_json("POST", f"/ingest/v1/leases/{urllib.parse.quote(args.lease_id)}/renew", payload=body)
    except HubHttpError as exc:
        code = EXIT_CONFLICT if exc.status_code == 409 else EXIT_ERROR
        _emit_output(
            {"ok": False, "status_code": exc.status_code, "code": exc.error_code(), "message": exc.error_message()},
            as_json=args.json,
            text=f"[ERROR {exc.status_code}] {exc.error_message()}",
            stream=sys.stderr,
        )
        return code
    except ConnectionError as exc:
        _emit_output({"ok": False, "code": "HUB_UNREACHABLE", "message": str(exc)}, as_json=args.json, text=f"[ERROR] {exc}", stream=sys.stderr)
        return EXIT_ERROR

    lse = data.get("lease") or {}
    _emit_output(
        data,
        as_json=args.json,
        text=(
            f"[RENEWED] lease_id={lse.get('lease_id')} resource={lse.get('resource_key')} "
            f"remaining={lse.get('remaining_sec')}s expires_at={lse.get('expires_at')}"
        ),
    )
    return EXIT_OK


def _cmd_release(client: HubClient, local_node: str, args: argparse.Namespace) -> int:
    holder, _ = detect_agent_identity(local_node=local_node, holder=args.holder, agent_kind=None)
    body: Dict[str, Any] = {
        "holder": args.holder if args.holder is not None else holder,
        "force": bool(args.force),
        "reason": args.reason or "",
    }
    try:
        data = client.request_json("POST", f"/ingest/v1/leases/{urllib.parse.quote(args.lease_id)}/release", payload=body)
    except HubHttpError as exc:
        _emit_output(
            {"ok": False, "status_code": exc.status_code, "code": exc.error_code(), "message": exc.error_message()},
            as_json=args.json,
            text=f"[ERROR {exc.status_code}] {exc.error_message()}",
            stream=sys.stderr,
        )
        return EXIT_ERROR
    except ConnectionError as exc:
        _emit_output({"ok": False, "code": "HUB_UNREACHABLE", "message": str(exc)}, as_json=args.json, text=f"[ERROR] {exc}", stream=sys.stderr)
        return EXIT_ERROR

    lse = data.get("lease") or {}
    _emit_output(
        data,
        as_json=args.json,
        text=f"[RELEASED] lease_id={lse.get('lease_id')} status={lse.get('status')} resource={lse.get('resource_key')}",
    )
    return EXIT_OK


def _cmd_run(client: HubClient, local_node: str, args: argparse.Namespace) -> int:
    cmd_parts = list(args.cmd or [])
    if cmd_parts and cmd_parts[0] == "--":
        cmd_parts = cmd_parts[1:]
    if not cmd_parts:
        print("错误: `matrix-lease run` 需要通过 `-- <cmd...>` 指定待执行命令", file=sys.stderr)
        return EXIT_ERROR

    holder, agent_kind = detect_agent_identity(
        local_node=local_node,
        holder=args.holder,
        agent_kind=args.agent_kind,
    )
    task_str = (args.task or " ".join(cmd_parts))[:512]
    ext_booking_url = resolve_external_booking_url(cli_value=args.external_booking_url)
    ext_self_owners = sorted(resolve_external_self_owners(cli_value=args.external_self_owners))

    rc, resp = _perform_acquire(
        client,
        local_node=local_node,
        resource_key=args.resource_key,
        holder=holder,
        agent_kind=agent_kind,
        project=args.project or "",
        task=task_str,
        pid=os.getpid(),
        ttl_sec=args.ttl,
        target_node=args.target_node,
        allow_shared=args.allow_shared,
        skip_local_checks=args.skip_local_checks,
        busy_threshold_mb=args.busy_threshold_mb,
        external_booking_url=ext_booking_url,
        external_self_owners=ext_self_owners,
        as_json=False,
    )
    if rc != EXIT_OK or resp is None:
        return rc

    lse = resp.get("lease") or {}
    lease_id = str(lse.get("lease_id") or "")
    if not lease_id:
        print("[ERROR] Hub 未返回有效的 lease_id", file=sys.stderr)
        return EXIT_ERROR

    print(
        f"[matrix-lease] acquired {lease_id} on {args.resource_key} (holder={holder}, ttl={args.ttl}s)",
        file=sys.stderr,
        flush=True,
    )

    hb_interval = float(args.heartbeat_sec) if args.heartbeat_sec is not None else float(max(15, min(args.ttl // 3, 300)))
    stop_event = threading.Event()

    def _heartbeat_loop() -> None:
        while not stop_event.wait(hb_interval):
            try:
                client.request_json(
                    "POST",
                    f"/ingest/v1/leases/{urllib.parse.quote(lease_id)}/renew",
                    payload={"holder": holder, "ttl_sec": int(args.ttl)},
                    timeout=min(client.timeout, 5.0),
                )
            except Exception as exc:
                print(f"[matrix-lease] 心跳续期告警 ({lease_id}): {exc}", file=sys.stderr, flush=True)

    hb_thread = threading.Thread(target=_heartbeat_loop, name=f"lease-hb-{lease_id}", daemon=True)
    hb_thread.start()

    child_env = os.environ.copy()
    child_env["MATRIX_LEASE_ID"] = lease_id
    child_env["MATRIX_RESOURCE_KEY"] = args.resource_key
    child_env["MATRIX_HOLDER"] = holder

    proc: Optional[subprocess.Popen] = None  # type: ignore[type-arg]
    prev_handlers: Dict[int, Any] = {}
    received_sig: List[int] = []

    def _forward_signal(signum: int, _frame: Any) -> None:
        received_sig.append(signum)
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signum)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass

    sigs_to_hook: List[int] = [signal.SIGINT]
    sigterm = getattr(signal, "SIGTERM", None)
    if sigterm is not None:
        sigs_to_hook.append(sigterm)

    if threading.current_thread() is threading.main_thread():
        for sig in sigs_to_hook:
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _forward_signal)
            except Exception:
                pass

    exit_code = EXIT_ERROR
    released = False
    try:
        proc = subprocess.Popen(cmd_parts, env=child_env)
        while True:
            ret = proc.poll()
            if ret is not None:
                exit_code = int(ret)
                break
            try:
                exit_code = int(proc.wait(timeout=0.5))
                break
            except subprocess.TimeoutExpired:
                continue
    except KeyboardInterrupt:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                exit_code = int(proc.wait(timeout=5.0))
            except Exception:
                proc.kill()
                exit_code = 130
        else:
            exit_code = 130
    except OSError as exc:
        print(f"[matrix-lease] 启动子命令失败: {exc}", file=sys.stderr)
        exit_code = EXIT_ERROR
    finally:
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except Exception:
                pass
        stop_event.set()
        hb_thread.join(timeout=2.0)
        if not released:
            reason = f"signal:{received_sig[0]}" if received_sig else f"exit:{exit_code}"
            try:
                client.request_json(
                    "POST",
                    f"/ingest/v1/leases/{urllib.parse.quote(lease_id)}/release",
                    payload={"holder": holder, "force": False, "reason": reason},
                    timeout=5.0,
                )
                released = True
                print(
                    f"[matrix-lease] released {lease_id} ({reason})",
                    file=sys.stderr,
                    flush=True,
                )
            except Exception as exc:
                print(f"[matrix-lease] 自动释放失败 ({lease_id}): {exc}", file=sys.stderr, flush=True)

    return exit_code


def _add_common_flags(p: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    d = argparse.SUPPRESS if suppress_defaults else None
    p.add_argument("--hub-url", default=d, help="覆盖 Matrix Hub URL")
    p.add_argument("--token", default=d, help="覆盖节点 Bearer Token")
    p.add_argument("--node-id", default=d, help="覆盖本机节点 ID（默认读取 hostname_override）")
    p.add_argument(
        "--timeout",
        type=float,
        default=argparse.SUPPRESS if suppress_defaults else DEFAULT_TIMEOUT_SEC,
        help="HTTP 请求超时（秒）",
    )
    p.add_argument(
        "--no-proxy-fallback",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="禁用直连失败后的系统代理回退",
    )
    p.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="以 JSON 格式输出结果",
    )


def build_parser() -> argparse.ArgumentParser:
    """构造支持各子命令及共享参数的 CLI 解析器（支持公共参数置于子命令前或后）。"""
    parser = argparse.ArgumentParser(
        prog="matrix-lease",
        description="全开发矩阵跨主机/跨会话资源租约与防撞 CLI",
    )
    _add_common_flags(parser, suppress_defaults=False)
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_ov = sub.add_parser("overview", help="查看全矩阵节点 GPU、活跃租约与外部预约概览")
    _add_common_flags(p_ov, suppress_defaults=True)

    p_list = sub.add_parser("list", help="列出资源租约")
    _add_common_flags(p_list, suppress_defaults=True)
    p_list.add_argument("--node", default=None, help="按 target_node 过滤")
    p_list.add_argument("--resource", default=None, help="按 resource_key 过滤")
    p_list.add_argument("--all", action="store_true", help="包含已释放/已过期的历史租约")
    p_list.add_argument("--limit", type=int, default=100, help="返回条数上限 (1-500)")

    def _add_acquire_flags(p: argparse.ArgumentParser, *, is_run: bool) -> None:
        _add_common_flags(p, suppress_defaults=True)
        p.add_argument("resource_key", help="资源键，如 gpu:local:0 / custom:worker-1:dataset")
        p.add_argument("--holder", default=None, help="显式指定持有人标识（默认自动识别会话 ID）")
        p.add_argument("--agent-kind", choices=_VALID_AGENT_KINDS, default=None, help="Agent 类型")
        p.add_argument("--project", default="", help="项目名")
        p.add_argument("--task", default="", help="任务描述")
        if not is_run:
            p.add_argument("--pid", type=int, default=None, help="关联进程 PID")
        p.add_argument("--ttl", type=int, default=DEFAULT_TTL_SEC, help="租约 TTL 秒数 (60-86400)")
        p.add_argument("--target-node", default=None, help="显式指定目标节点 ID")
        p.add_argument("--allow-shared", action="store_true", help="显式允许与已有低占比进程共享 GPU")
        p.add_argument("--skip-local-checks", action="store_true", help="跳过本地 nvidia-smi 与外部预约检查")
        p.add_argument("--busy-threshold-mb", type=float, default=DEFAULT_BUSY_MEM_MB, help=argparse.SUPPRESS)
        p.add_argument("--external-booking-url", default=None, help=argparse.SUPPRESS)
        p.add_argument("--external-self-owners", default=None, help=argparse.SUPPRESS)

    p_acq = sub.add_parser("acquire", help="申请资源租约")
    _add_acquire_flags(p_acq, is_run=False)

    p_ren = sub.add_parser("renew", help="续期已有租约")
    _add_common_flags(p_ren, suppress_defaults=True)
    p_ren.add_argument("lease_id", help="租约 ID (lse_...)")
    p_ren.add_argument("--holder", default=None, help="持有人标识")
    p_ren.add_argument("--ttl", type=int, default=None, help="新的 TTL 秒数 (60-86400)")

    p_rel = sub.add_parser("release", help="释放已有租约")
    _add_common_flags(p_rel, suppress_defaults=True)
    p_rel.add_argument("lease_id", help="租约 ID (lse_...)")
    p_rel.add_argument("--holder", default=None, help="持有人标识")
    p_rel.add_argument("--force", action="store_true", help="强制跨 holder 释放")
    p_rel.add_argument("--reason", default="", help="释放原因说明")

    p_run = sub.add_parser("run", help="抢占租约并在命令运行期间自动心跳续期，退出时自动释放")
    _add_acquire_flags(p_run, is_run=True)
    p_run.add_argument("--heartbeat-sec", type=float, default=None, help="自动续期间隔秒数（默认 ttl/3）")
    p_run.add_argument("cmd", nargs="*", help="使用 -- <cmd...> 传入要执行的命令")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI 主入口函数，返回标准退出码（0/1/2/3/4）。"""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    explicit_cmd: List[str] = []
    if "--" in raw_argv:
        sep_idx = raw_argv.index("--")
        parse_argv = raw_argv[:sep_idx]
        explicit_cmd = raw_argv[sep_idx + 1 :]
    else:
        parse_argv = raw_argv

    parser = build_parser()
    args = parser.parse_args(parse_argv)
    if args.subcommand == "run" and explicit_cmd:
        args.cmd = explicit_cmd

    hub_url, token, local_node = discover_config(
        hub_url=args.hub_url,
        token=args.token,
        node_id=args.node_id,
    )
    if not hub_url or not token:
        msg = "未找到 Matrix Hub 凭证（请配置 ~/.config/matrix-agent/config.toml 或设置 MATRIX_HUB_URL / MATRIX_TOKEN）"
        _emit_output({"ok": False, "code": "MISSING_CREDENTIALS", "message": msg}, as_json=args.json, text=f"[ERROR] {msg}", stream=sys.stderr)
        return EXIT_ERROR

    client = HubClient(
        hub_url=hub_url,
        token=token,
        timeout=args.timeout,
        allow_proxy_fallback=not args.no_proxy_fallback,
    )

    if args.subcommand == "overview":
        return _cmd_overview(client, args)
    if args.subcommand == "list":
        return _cmd_list(client, args)
    if args.subcommand == "acquire":
        return _cmd_acquire(client, local_node, args)
    if args.subcommand == "renew":
        return _cmd_renew(client, local_node, args)
    if args.subcommand == "release":
        return _cmd_release(client, local_node, args)
    if args.subcommand == "run":
        return _cmd_run(client, local_node, args)
    parser.print_help(sys.stderr)
    return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
