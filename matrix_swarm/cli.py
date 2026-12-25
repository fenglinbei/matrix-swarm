#!/usr/bin/env python3
"""Matrix Swarm 统一 CLI 入口（up / demo / wire / node join / mcp / lease）。"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

from matrix_swarm import __version__
from matrix_swarm.demo_fixture import run_demo_replay
from matrix_swarm.mcp_wire import configure_node_mcp, uninstall_node_mcp
from matrix_swarm.sdk import matrix_lease, matrix_swarm, matrix_swarmd

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18770
DEFAULT_DATA_DIR = "~/.matrix-swarm"
DEFAULT_HUB_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"


def is_loopback_host(host: str) -> bool:
    """严格判定绑定地址是否为本机回环地址（127.0.0.0/8、::1 或 localhost）。"""
    cleaned = (host or "").strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        return False
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def validate_bind_security(host: str, auth_mode: str) -> Optional[str]:
    """安全红线校验：auth-mode=local 严禁绑定非回环地址，防止暴露无鉴权远程 RCE。"""
    mode = (auth_mode or "local").strip().lower()
    if mode == "local" and not is_loopback_host(host):
        return (
            f"SECURITY ERROR: Refusing to bind non-loopback host {host!r} with --auth-mode local. "
            "Loopback-only mode relies on local CSRF protection and must not be exposed to LAN/Internet. "
            "Use `--auth-mode token` (team LAN/Tailscale) or `--auth-mode proxy` (oauth2-proxy / Cloudflare Access), "
            "or bind `--host 127.0.0.1`."
        )
    return None


def _http_get_json(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 2.0,
) -> Tuple[int, Dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"Accept": "application/json", **(headers or {})}, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {"detail": raw}
        return exc.code, body
    except Exception:
        return 0, {}


def _http_post_json(
    url: str,
    payload: Dict[str, Any],
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 5.0,
) -> Tuple[int, Dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_hdrs = {"Accept": "application/json", "Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=req_hdrs, method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {"detail": raw}
        return exc.code, body
    except Exception as exc:
        return 0, {"detail": str(exc)}


def _wait_for_hub_ready(
    hub_url: str,
    token_path: Path,
    hub_proc: subprocess.Popen[Any],
    *,
    timeout_sec: float = 20.0,
) -> Optional[str]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if hub_proc.poll() is not None:
            return None
        code, _ = _http_get_json(f"{hub_url}/healthz", timeout=1.5)
        if code == 200 and token_path.is_file():
            tok = token_path.read_text(encoding="utf-8").strip()
            if tok:
                return tok
        time.sleep(0.2)
    return None


def _terminate_proc(proc: Optional[subprocess.Popen[Any]], *, timeout: float = 5.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except Exception:
            pass


def _probe_environment_summary() -> Dict[str, Any]:
    """探测本机已安装 CLI、模型目录与 NVIDIA GPU 状态用于 `matrix-swarm up` 启动面板展示。"""
    detected_clis: Dict[str, Optional[str]] = {}
    for cli_name in ("claude", "codex", "agy", "gemini"):
        detected_clis[cli_name] = matrix_swarm.find_cli_binary(cli_name)
    paseo_bin, paseo_env = matrix_swarm.discover_paseo_env()
    paseo_ready = bool(paseo_bin and matrix_swarmd.probe_paseo_daemon_ready(paseo_bin, paseo_env))
    models = matrix_swarm.probe_local_models()
    gpus = matrix_swarmd.probe_nvidia_gpus()
    return {
        "clis": detected_clis,
        "paseo_bin": paseo_bin,
        "paseo_ready": paseo_ready,
        "models": models,
        "gpus": gpus,
    }


def _print_up_banner(
    *,
    hub_url: str,
    auth_mode: str,
    data_dir: Path,
    node_id: str,
    env_summary: Dict[str, Any],
) -> None:
    clis = env_summary["clis"]
    avail_clis = [k for k, v in clis.items() if v]
    cli_line = ", ".join(avail_clis) if avail_clis else "none detected (attach / demo ready)"
    driver_mode = "paseo (live)" if env_summary["paseo_ready"] else "native-cli (auto, zero Paseo install)"
    gpus = env_summary["gpus"]
    if gpus:
        gpu_desc = ", ".join(
            f"GPU{g['index']} {g['name']} ({g['mem_used_mb']:.0f}/{g['mem_total_mb']:.0f} MiB)"
            for g in gpus
        )
    else:
        gpu_desc = "none detected (CPU-only mode)"
    print(f"\n  Matrix Swarm v{__version__} — Multi-Agent Cockpit", flush=True)
    print(f"  Dashboard : {hub_url}", flush=True)
    print(f"  Auth Mode : {auth_mode}", flush=True)
    if auth_mode == "token":
        admin_tok_file = data_dir / "admin-token"
        if admin_tok_file.is_file():
            print(f"  Admin Tok : {admin_tok_file}", flush=True)
    print(f"  Data Dir  : {data_dir}", flush=True)
    print(f"  Node / Drv: {node_id}  |  driver=auto -> {driver_mode}", flush=True)
    print(f"  Local CLIs: {cli_line}", flush=True)
    print(f"  Local GPUs: {gpu_desc}", flush=True)
    print(f"  Quick Demo: matrix-swarm demo --hub {shlex.quote(hub_url)}", flush=True)
    print("", flush=True)


def resolve_up_options(
    args: argparse.Namespace,
    environ: Optional[Dict[str, str]] = None,
) -> Tuple[str, Path, str, Optional[str]]:
    """按 显式 CLI 参数 > 环境变量 (MATRIX_AUTH_MODE / MATRIX_PROXY_SECRET / MATRIX_DATA_DIR / MATRIX_LOCAL_NODE_ID) > 默认值 解析 `up` 配置。"""
    env = os.environ if environ is None else environ

    raw_data_dir = (args.data_dir or "").strip() if getattr(args, "data_dir", None) is not None else ""
    if not raw_data_dir:
        raw_data_dir = (env.get("MATRIX_DATA_DIR") or "").strip() or DEFAULT_DATA_DIR
    data_dir = Path(raw_data_dir).expanduser().resolve()

    raw_mode = (args.auth_mode or "").strip().lower() if getattr(args, "auth_mode", None) is not None else ""
    if not raw_mode:
        env_mode = (env.get("MATRIX_AUTH_MODE") or "").strip().lower()
        if env_mode:
            raw_mode = env_mode
        elif (env.get("MATRIX_PROXY_SECRET") or "").strip():
            raw_mode = "proxy"
        else:
            raw_mode = "local"
    if raw_mode not in ("local", "token", "proxy"):
        return raw_mode, data_dir, "local", f"Invalid MATRIX_AUTH_MODE {raw_mode!r}; expected one of: local, token, proxy."

    raw_node = (args.node_id or "").strip() if getattr(args, "node_id", None) is not None else ""
    if not raw_node:
        raw_node = (env.get("MATRIX_LOCAL_NODE_ID") or "").strip() or "local"

    return raw_mode, data_dir, raw_node, None


def _is_interactive_tty() -> bool:
    try:
        return bool(sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty())
    except Exception:
        return False


def _should_wire_on_up(args: argparse.Namespace) -> bool:
    """判定 `matrix-swarm up` 是否执行本地 5 客户端 MCP 自动织入：
    - `--headless-check` 或显式 `--no-wire`: 不织入（保护 CI）
    - 显式 `--wire`: 自动织入
    - 未显式指定时: 交互式 TTY 提示用户确认（回车默认 Y），非 TTY 跳过以保护 CI/脚本环境
    """
    if args.headless_check:
        return False
    if args.wire is True:
        return True
    if args.wire is False:
        return False
    if not _is_interactive_tty():
        return False
    try:
        answer = input(
            "  [wire] Auto-wire Matrix Swarm MCP for local AI clients (Claude/Codex/Antigravity/Cursor/Windsurf)? [Y/n]: "
        )
    except (EOFError, KeyboardInterrupt):
        return False
    cleaned = answer.strip().lower()
    return cleaned == "" or cleaned in ("y", "yes")


def _cmd_up(args: argparse.Namespace) -> int:
    auth_mode, data_dir, node_id, resolve_err = resolve_up_options(args)
    if resolve_err:
        sys.stderr.write(f"matrix-swarm up error: {resolve_err}\n")
        return 2

    err_msg = validate_bind_security(args.host, auth_mode)
    if err_msg:
        sys.stderr.write(f"{err_msg}\n")
        return 2

    data_dir.mkdir(parents=True, exist_ok=True)
    host_display = f"[{args.host}]" if ":" in args.host and not args.host.startswith("[") else args.host
    hub_url = f"http://{host_display}:{int(args.port)}"
    token_path = data_dir / "local-node-token"

    hub_env = os.environ.copy()
    hub_env["MATRIX_DATA_DIR"] = str(data_dir)
    hub_env["MATRIX_DB_PATH"] = str(data_dir / "swarm.db")
    hub_env["MATRIX_AUTH_MODE"] = auth_mode
    hub_env["MATRIX_AUTO_BOOTSTRAP_LOCAL_NODE"] = "1"
    hub_env["MATRIX_LOCAL_NODE_ID"] = node_id
    hub_env["MATRIX_PUBLIC_URL"] = hub_url
    if auth_mode == "local":
        hub_env.pop("MATRIX_PROXY_SECRET", None)
        hub_env["MATRIX_DEV_BYPASS_AUTH"] = "0"

    hub_cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "matrix_swarm.hub.main:app",
        "--host",
        args.host,
        "--port",
        str(int(args.port)),
        "--log-level",
        "warning",
    ]
    hub_proc: Optional[subprocess.Popen[Any]] = None
    daemon_proc: Optional[subprocess.Popen[Any]] = None

    try:
        hub_proc = subprocess.Popen(hub_cmd, env=hub_env)
        node_token = _wait_for_hub_ready(hub_url, token_path, hub_proc, timeout_sec=20.0)
        if not node_token:
            sys.stderr.write(
                f"matrix-swarm up error: Hub failed to become healthy or write {token_path} within 20s.\n"
            )
            return 1

        env_summary = _probe_environment_summary()
        _print_up_banner(
            hub_url=hub_url,
            auth_mode=auth_mode,
            data_dir=data_dir,
            node_id=node_id,
            env_summary=env_summary,
        )

        if _should_wire_on_up(args):
            try:
                wire_rep = configure_node_mcp(hub_url=hub_url, node_token=node_token)
                wired = ", ".join(sorted((wire_rep.get("clients") or {}).keys()))
                print(f"  [wire] Configured MCP clients: {wired}", flush=True)
            except ValueError as exc:
                sys.stderr.write(f"  [wire] Skipped due to invalid client config: {exc}\n")

        # 严格通过子进程环境变量 MATRIX_NODE_TOKEN 传递本机令牌，进程命令行 argv 绝不暴露明文 Token
        daemon_env = dict(hub_env)
        daemon_env["MATRIX_NODE_TOKEN"] = node_token
        daemon_env.pop("MATRIX_TOKEN", None)

        daemon_cmd = [
            sys.executable,
            "-m",
            "matrix_swarm.sdk.matrix_swarmd",
            "--hub-url",
            hub_url,
            "--node-id",
            node_id,
        ]
        if args.headless_check:
            daemon_cmd.extend(["--once", "--poll-timeout", "1.0"])
            d_res = subprocess.run(daemon_cmd, env=daemon_env, capture_output=True, text=True, timeout=25.0)
            if d_res.returncode != 0:
                sys.stderr.write(f"matrix-swarm headless-check daemon failed (rc={d_res.returncode}): {d_res.stderr}\n")
                return 1
            m_code, m_body = _http_get_json(
                f"{hub_url}/ingest/v1/swarm/models",
                headers={"Authorization": f"Bearer {node_token}"},
                timeout=5.0,
            )
            if m_code != 200:
                sys.stderr.write(f"matrix-swarm headless-check models verify failed (HTTP {m_code}): {m_body}\n")
                return 1
            print(
                json.dumps(
                    {
                        "ok": True,
                        "headless_check": True,
                        "hub_url": hub_url,
                        "node_id": node_id,
                        "auth_mode": auth_mode,
                        "models_reported": len(m_body.get("models") or []),
                        "gpus_detected": len(env_summary["gpus"]),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                flush=True,
            )
            return 0

        daemon_proc = subprocess.Popen(daemon_cmd, env=daemon_env)
        if not args.no_open:
            try:
                webbrowser.open(hub_url)
            except Exception:
                pass

        stop_requested = False

        def _handle_sig(_signum: int, _frame: Any) -> None:
            nonlocal stop_requested
            stop_requested = True

        signal.signal(signal.SIGINT, _handle_sig)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_sig)

        while not stop_requested:
            if hub_proc.poll() is not None:
                sys.stderr.write(f"matrix-swarm up: Hub exited unexpectedly (rc={hub_proc.returncode})\n")
                return int(hub_proc.returncode or 1)
            if daemon_proc.poll() is not None:
                sys.stderr.write(f"matrix-swarm up: local matrix-swarmd exited unexpectedly (rc={daemon_proc.returncode})\n")
                return int(daemon_proc.returncode or 1)
            time.sleep(0.3)
        return 0
    finally:
        _terminate_proc(daemon_proc)
        _terminate_proc(hub_proc)


def _cmd_demo(args: argparse.Namespace) -> int:
    def _cb(idx: int, total: int, label: str) -> None:
        if not args.json:
            print(f"  [{idx:02d}/{total}] {label}", flush=True)

    try:
        res = run_demo_replay(
            hub_url=args.hub,
            token=args.token,
            data_dir=Path(args.data_dir).expanduser() if args.data_dir else None,
            speed=args.speed,
            instant=args.instant,
            on_progress=_cb,
        )
    except Exception as exc:
        sys.stderr.write(f"matrix-swarm demo error: {exc}\n")
        return 1

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"\n  Demo ready ({res['posts_count']} posts, {res['artifacts_pushed']} diff artifacts): {res['open_url']}\n")
    return 0


def _cmd_wire(args: argparse.Namespace) -> int:
    try:
        if args.uninstall:
            rep = uninstall_node_mcp()
        else:
            rep = configure_node_mcp(
                command=args.command,
                hub_url=args.hub,
                node_token=args.token,
            )
    except ValueError as exc:
        sys.stderr.write(f"matrix-swarm wire error: {exc}\n")
        return 1
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0


def parse_ssh_target(raw_target: str) -> Tuple[str, str, Optional[int]]:
    """解析 `ssh://user@host:port` 或 `user@host` 为 `(ssh_dest, default_node_id, port)`。"""
    s = (raw_target or "").strip()
    if not s:
        raise ValueError("ssh_target 不能为空")
    port: Optional[int] = None
    if s.startswith("ssh://"):
        parsed = urllib.parse.urlsplit(s)
        host = (parsed.hostname or "").strip()
        if not host:
            raise ValueError(f"无效的 SSH 目标: {raw_target!r}")
        user = (parsed.username or "").strip()
        port = parsed.port
        dest = f"{user}@{host}" if user else host
    else:
        dest = s
        host = s.split("@", 1)[-1].split(":", 1)[0].strip()
    node_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", host.split(".")[0]).strip("-").lower() or "worker"
    return dest, node_slug[:48], port


def build_remote_join_script(hub_url: str, node_id: str) -> str:
    """构造远端 POSIX 节点免明文命令行凭据的自举脚本（Token 仅通过 stdin 第一行安全传入，所有参数与回显统一 shlex.quote）。"""
    clean_hub = hub_url.rstrip("/")
    safe_hub = shlex.quote(clean_hub)
    safe_node = shlex.quote(node_id)
    safe_hub_toml = shlex.quote(clean_hub.replace("\\", "\\\\").replace('"', '\\"'))
    safe_node_toml = shlex.quote(node_id.replace("\\", "\\\\").replace('"', '\\"'))
    return (
        "set -eu; "
        "IFS= read -r MATRIX_NODE_TOKEN_IN; "
        'mkdir -p "$HOME/.config/matrix-agent"; '
        "umask 077; "
        f'printf \'hub_url = "%s"\\ntoken = "%s"\\nhostname_override = "%s"\\n\' {safe_hub_toml} "$MATRIX_NODE_TOKEN_IN" {safe_node_toml} > "$HOME/.config/matrix-agent/config.toml"; '
        'chmod 600 "$HOME/.config/matrix-agent/config.toml"; '
        "if command -v matrix-swarmd >/dev/null 2>&1; then "
        f'nohup matrix-swarmd --hub-url {safe_hub} --node-id {safe_node} >"$HOME/.config/matrix-agent/swarmd.log" 2>&1 & '
        "elif command -v uvx >/dev/null 2>&1; then "
        f'nohup uvx --from matrix-swarm matrix-swarmd --hub-url {safe_hub} --node-id {safe_node} >"$HOME/.config/matrix-agent/swarmd.log" 2>&1 & '
        "else "
        'echo "matrix-swarmd / uvx not found on remote host; install via: uv tool install matrix-swarm" >&2; exit 127; '
        "fi; "
        f"printf 'Joined node %s to %s\\n' {safe_node} {safe_hub}"
    )


def _read_secret_file(path_str: Optional[str]) -> str:
    if not path_str or not path_str.strip():
        return ""
    p = Path(path_str).expanduser()
    return p.read_text(encoding="utf-8").strip()


def _resolve_hub_admin_headers(
    *,
    admin_token: Optional[str] = None,
    admin_token_file: Optional[str] = None,
    environ: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """按 显式参数 > 文件 > MATRIX_ADMIN_TOKEN / MATRIX_PROXY_SECRET 环境变量 > <data_dir>/admin-token 构造 Hub 鉴权头。"""
    env = os.environ if environ is None else environ
    hdrs: Dict[str, str] = {}

    eff_admin = (admin_token or "").strip()
    if not eff_admin and admin_token_file:
        eff_admin = _read_secret_file(admin_token_file)
    if not eff_admin:
        eff_admin = (env.get("MATRIX_ADMIN_TOKEN") or "").strip()
    if not eff_admin:
        data_dir = Path((env.get("MATRIX_DATA_DIR") or "").strip() or DEFAULT_DATA_DIR).expanduser()
        admin_file = data_dir / "admin-token"
        if admin_file.is_file():
            try:
                eff_admin = admin_file.read_text(encoding="utf-8").strip()
            except OSError:
                eff_admin = ""

    if eff_admin:
        hdrs["Authorization"] = f"Bearer {eff_admin}"
        return hdrs

    proxy_secret = (env.get("MATRIX_PROXY_SECRET") or "").strip()
    if proxy_secret:
        hdrs["X-Matrix-Proxy-Secret"] = proxy_secret
        fwd_email = (env.get("MATRIX_FORWARDED_EMAIL") or "").strip()
        if not fwd_email:
            allowed_raw = (env.get("MATRIX_ALLOWED_EMAILS") or "").strip()
            fwd_email = next((x.strip() for x in allowed_raw.split(",") if x.strip()), "local@matrix.localhost")
        hdrs["X-Forwarded-Email"] = fwd_email
    return hdrs


def _mint_node_token_on_hub(
    hub_url: str,
    node_id: str,
    *,
    admin_token: Optional[str] = None,
    admin_token_file: Optional[str] = None,
) -> str:
    hdrs = _resolve_hub_admin_headers(
        admin_token=admin_token,
        admin_token_file=admin_token_file,
    )
    s_code, s_data = _http_get_json(f"{hub_url}/api/v1/auth/session", headers=hdrs, timeout=5.0)
    if s_code == 200 and s_data.get("csrf_token"):
        hdrs["X-Matrix-CSRF"] = str(s_data["csrf_token"])
    c_code, c_data = _http_post_json(
        f"{hub_url}/api/v1/nodes",
        {
            "id": node_id,
            "display_name": node_id,
            "role": "compute",
            "os": "linux",
            "arch": "x86_64",
        },
        headers=hdrs,
        timeout=5.0,
    )
    if c_code in (200, 201) and c_data.get("token"):
        return str(c_data["token"])
    if c_code == 409:
        r_code, r_data = _http_post_json(
            f"{hub_url}/api/v1/nodes/{urllib.parse.quote(node_id)}/rotate-token",
            {},
            headers=hdrs,
            timeout=5.0,
        )
        if r_code == 200 and r_data.get("token"):
            return str(r_data["token"])
    raise RuntimeError(f"Unable to register/mint token for node {node_id!r} on {hub_url} (HTTP {c_code}): {c_data}")


def _cmd_node_join(args: argparse.Namespace) -> int:
    try:
        ssh_dest, default_nid, port = parse_ssh_target(args.ssh_target)
    except ValueError as exc:
        sys.stderr.write(f"matrix-swarm node join error: {exc}\n")
        return 2

    node_id = (args.node_id or default_nid).strip()
    hub_url = args.hub.strip().rstrip("/")
    remote_script = build_remote_join_script(hub_url, node_id)

    ssh_cmd = ["ssh"]
    if port is not None:
        ssh_cmd.extend(["-p", str(port)])
    ssh_cmd.extend([ssh_dest, "sh", "-c", shlex.quote(remote_script)])

    if args.dry_run:
        print(
            json.dumps(
                {
                    "ok": True,
                    "dry_run": True,
                    "ssh_cmd": ssh_cmd,
                    "ssh_command_line": " ".join(shlex.quote(tok) for tok in ssh_cmd),
                    "node_id": node_id,
                    "hub_url": hub_url,
                    "remote_script": remote_script,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    try:
        node_token = (args.token or "").strip()
        if not node_token and getattr(args, "token_file", None):
            node_token = _read_secret_file(args.token_file)
        if not node_token:
            node_token = _mint_node_token_on_hub(
                hub_url,
                node_id,
                admin_token=args.admin_token,
                admin_token_file=getattr(args, "admin_token_file", None),
            )
    except Exception as exc:
        sys.stderr.write(f"matrix-swarm node join error: {exc}\n")
        return 1

    # 仅将节点令牌经 stdin 传入，进程命令行中绝不出现明文 Token
    proc = subprocess.run(ssh_cmd, input=f"{node_token}\n", text=True, check=False)
    return int(proc.returncode)


def _forward_mcp_argv(remainder: Sequence[str]) -> List[str]:
    """将 `matrix-swarm mcp [--hub-url ...] [--token ...] [--node-id ...] [--agent-kind ...]` 规范转发给 sdk.matrix_swarm。"""
    top_flags: List[str] = []
    sub_flags: List[str] = []
    idx = 0
    items = list(remainder)
    while idx < len(items):
        arg = items[idx]
        if arg in ("--hub-url", "--token", "--node-id") and idx + 1 < len(items):
            top_flags.extend([arg, items[idx + 1]])
            idx += 2
        elif arg.startswith(("--hub-url=", "--token=", "--node-id=")):
            top_flags.append(arg)
            idx += 1
        else:
            sub_flags.append(arg)
            idx += 1
    return [*top_flags, "mcp", *sub_flags]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="matrix-swarm",
        description="Matrix Swarm unified CLI (up / demo / wire / node join / mcp / lease)",
    )
    parser.add_argument("--version", action="version", version=f"matrix-swarm {__version__}")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_up = sub.add_parser("up", help="Start Matrix Swarm Hub + embedded local matrix-swarmd daemon")
    p_up.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default {DEFAULT_HOST})")
    p_up.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Bind port (default {DEFAULT_PORT})")
    p_up.add_argument("--data-dir", default=None, help=f"Runtime state directory (env MATRIX_DATA_DIR or default {DEFAULT_DATA_DIR})")
    p_up.add_argument("--auth-mode", default=None, choices=["local", "token", "proxy"], help="Authentication mode (env MATRIX_AUTH_MODE / MATRIX_PROXY_SECRET or default local)")
    p_up.add_argument("--node-id", default=None, help="Local node ID (env MATRIX_LOCAL_NODE_ID or default local)")
    p_up.add_argument("--wire", action=argparse.BooleanOptionalAction, default=None, help="Auto-wire 5 MCP clients on startup (interactive TTY prompts by default; use --wire / --no-wire to override)")
    p_up.add_argument("--no-open", action="store_true", help="Do not open browser automatically")
    p_up.add_argument("--headless-check", action="store_true", help="Run Hub + daemon handshake + model sync smoke check and exit 0")

    p_demo = sub.add_parser("demo", help="Replay a zero-token 30-post 4-agent heterogeneous swarm demo")
    p_demo.add_argument("--hub", "--hub-url", dest="hub", default=DEFAULT_HUB_URL, help=f"Target Hub URL (default {DEFAULT_HUB_URL})")
    p_demo.add_argument("--token", default=None, help="Optional Admin or Node Bearer token (prefer MATRIX_ADMIN_TOKEN / MATRIX_PROXY_SECRET / MATRIX_NODE_TOKEN env)")
    p_demo.add_argument("--data-dir", default=None, help="Optional data directory containing local-node-token/admin-token")
    p_demo.add_argument("--speed", type=float, default=1.0, help="Replay speed multiplier (default 1.0 ~= 10s)")
    p_demo.add_argument("--instant", action="store_true", help="Seed all 30 posts immediately with zero delay")
    p_demo.add_argument("--json", action="store_true", help="Print JSON summary")

    p_wire = sub.add_parser("wire", help="Idempotently wire/unwire MCP & Skill for Claude, Codex, Antigravity, Cursor & Windsurf")
    p_wire.add_argument("--hub", "--hub-url", dest="hub", default=None, help="Optional MATRIX_HUB_URL to embed in MCP env")
    p_wire.add_argument("--token", "--node-token", dest="token", default=None, help="Optional MATRIX_NODE_TOKEN to embed in MCP env")
    p_wire.add_argument("--command", default=None, help="Override MCP launcher executable")
    p_wire.add_argument("--uninstall", action="store_true", help="Cleanly remove matrix-swarm MCP entries and SKILL.md")

    p_node = sub.add_parser("node", help="Manage remote Matrix Swarm worker nodes")
    node_sub = p_node.add_subparsers(dest="node_action", required=True)
    p_join = node_sub.add_parser("join", help="Join a remote SSH host to a Matrix Swarm Hub")
    p_join.add_argument("ssh_target", help="SSH target (e.g. ssh://user@gpu-box or user@gpu-box)")
    p_join.add_argument("--hub", "--hub-url", dest="hub", required=True, help="Target Hub URL reachable from remote host")
    p_join.add_argument("--node-id", default=None, help="Explicit node ID (defaults to remote hostname)")
    p_join.add_argument("--token", default=None, help="Pre-minted node Bearer token (prefer --token-file to avoid argv exposure)")
    p_join.add_argument("--token-file", default=None, help="Read pre-minted node Bearer token from a 0600 file")
    p_join.add_argument("--admin-token", default=None, help="Admin token for auto-registering node (prefer MATRIX_ADMIN_TOKEN / MATRIX_PROXY_SECRET env or --admin-token-file)")
    p_join.add_argument("--admin-token-file", default=None, help="Read admin token from a 0600 file")
    p_join.add_argument("--dry-run", action="store_true", help="Print SSH command and bootstrap script without executing")

    sub.add_parser("mcp", help="Run Matrix Swarm JSON-RPC 2.0 stdio MCP server", add_help=False)
    sub.add_parser("lease", help="Run cross-host GPU/resource lease CLI (matrix-lease)", add_help=False)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "mcp":
        return matrix_swarm.main(_forward_mcp_argv(raw_argv[1:]))
    if raw_argv and raw_argv[0] == "lease":
        return matrix_lease.main(raw_argv[1:])

    parser = build_parser()
    args = parser.parse_args(raw_argv)

    if args.subcommand == "up":
        return _cmd_up(args)
    if args.subcommand == "demo":
        return _cmd_demo(args)
    if args.subcommand == "wire":
        return _cmd_wire(args)
    if args.subcommand == "node" and args.node_action == "join":
        return _cmd_node_join(args)

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
