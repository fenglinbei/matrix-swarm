#!/usr/bin/env python3
"""5 客户端幂等 MCP + Skill 自动织入与无损卸载工具（Claude Code / Codex / Antigravity / Cursor / Windsurf）。"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11 fallback
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ImportError:
        tomllib = None  # type: ignore[assignment]
from typing import Any, Dict, List, Optional, Sequence, Tuple

SUPPORTED_MCP_CLIENTS: Tuple[str, ...] = (
    "claude",
    "codex",
    "antigravity",
    "cursor",
    "windsurf",
)


def _atomic_write_text(
    target: Path,
    content: str,
    *,
    private: bool = False,
    default_mode: Optional[int] = None,
) -> None:
    """原子写入文本文件：保留既有权限位 (st_mode & 0o777)，私有或新建敏感配置严格以 0o600 创建，杜绝 umask 022 放宽权限。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    is_win = sys.platform.startswith("win")
    orig_mode: Optional[int] = None
    if not is_win and target.exists():
        try:
            orig_mode = stat.S_IMODE(target.stat().st_mode)
        except OSError:
            orig_mode = None

    if private:
        final_mode: Optional[int] = 0o600
    elif orig_mode is not None:
        final_mode = orig_mode & 0o777
    elif default_mode is not None:
        final_mode = default_mode & 0o777
    else:
        final_mode = None

    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}.{os.urandom(4).hex()}")
    try:
        if not is_win and final_mode is not None:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            try:
                os.chmod(str(tmp), final_mode)
            except OSError:
                pass
        else:
            tmp.write_text(content, encoding="utf-8")
        os.replace(str(tmp), str(target))
        if not is_win and final_mode is not None:
            try:
                os.chmod(str(target), final_mode)
            except OSError:
                pass
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _backup_if_exists(target: Path) -> Optional[Path]:
    """在首次修改已有配置文件前自动创建 `<filename>.bak` 备份（保留原权限位且幂等不覆盖已有原始备份）。"""
    if not target.is_file() or target.stat().st_size <= 0:
        return None
    bak = target.with_name(f"{target.name}.bak")
    if not bak.exists():
        raw_bytes = target.read_bytes()
        is_win = sys.platform.startswith("win")
        orig_mode = stat.S_IMODE(target.stat().st_mode) if not is_win else None
        tmp_bak = bak.with_name(f".{bak.name}.tmp.{os.getpid()}.{os.urandom(4).hex()}")
        try:
            if not is_win:
                fd = os.open(str(tmp_bak), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw_bytes)
                if orig_mode is not None:
                    try:
                        os.chmod(str(tmp_bak), orig_mode)
                    except OSError:
                        pass
            else:
                tmp_bak.write_bytes(raw_bytes)
            os.replace(str(tmp_bak), str(bak))
            if not is_win and orig_mode is not None:
                try:
                    os.chmod(str(bak), orig_mode)
                except OSError:
                    pass
        except BaseException:
            try:
                if tmp_bak.exists():
                    tmp_bak.unlink()
            except OSError:
                pass
            raise
    return bak


def _escape_toml_str(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"')


def default_skill_source() -> Path:
    here = Path(__file__).resolve().parent
    pkg_skill = here / "skills" / "matrix-swarm" / "SKILL.md"
    if pkg_skill.is_file():
        return pkg_skill
    if (here / "SKILL.md").is_file():
        return here / "SKILL.md"
    return here.parent / "matrix_swarm" / "skills" / "matrix-swarm" / "SKILL.md"


def _resolve_mcp_command_builder(
    *,
    command: Optional[str],
    python_exe: Optional[str],
    swarm_script: Optional[Path],
) -> Tuple[str, Any]:
    """解析写入各客户端的 MCP 启动命令，返回 `(resolved_cmd, args_builder(kind))`。"""
    is_win = sys.platform.startswith("win")
    extra_py_flags = ["-I", "-B", "-X", "utf8"] if is_win else ["-I", "-B"]

    if command:
        cmd_str = str(command).strip()
        return cmd_str, (lambda kind: ["mcp", "--agent-kind", kind])

    if swarm_script is not None:
        py = (python_exe or sys.executable or "python3").strip()
        script_str = str(swarm_script.resolve())
        return py, (lambda kind: [*extra_py_flags, script_str, "mcp", "--agent-kind", kind])

    installed_bin = shutil.which("matrix-swarm")
    if installed_bin:
        return installed_bin, (lambda kind: ["mcp", "--agent-kind", kind])

    py = (python_exe or sys.executable or "python3").strip()
    return py, (lambda kind: ["-m", "matrix_swarm.cli", "mcp", "--agent-kind", kind])


_LEGACY_CODEX_MATRIX_HEADER_RE = re.compile(
    r"^\s*\[\s*mcp_servers\.(?:matrix_swarm|\"matrix_swarm\"|'matrix_swarm')(?:\.[A-Za-z0-9_.-]+)?\s*\]\s*(?:#.*)?$"
)
_ANY_TOML_TABLE_HEADER_RE = re.compile(r"^\s*\[")


def _parse_json_config_object(cfg_path: Path, raw_text: str) -> Dict[str, Any]:
    """严格解析 JSON 配置文件顶层对象，解析失败时抛出 ValueError 绝不覆盖用户配置。"""
    try:
        loaded = json.loads(raw_text)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON config at {cfg_path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError(f"Invalid JSON config at {cfg_path}: top-level value must be an object")
    return loaded


def _validate_toml_text(codex_path: Path, raw_text: str) -> Dict[str, Any]:
    """严格校验 TOML 语法并返回解析树；无解析器或解析失败时抛出 ValueError 绝不静默跳过或覆盖用户配置。"""
    if tomllib is None:
        raise ValueError(
            f"Cannot safely validate TOML config at {codex_path}: tomllib/tomli parser is unavailable"
        )
    if not raw_text.strip():
        return {}
    try:
        parsed = tomllib.loads(raw_text)
    except Exception as exc:
        raise ValueError(f"Invalid TOML config at {codex_path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Invalid TOML config at {codex_path}: top-level value must be a table")
    return parsed


def _without_managed_codex_ast(parsed: Dict[str, Any]) -> Dict[str, Any]:
    clone: Dict[str, Any] = json.loads(json.dumps(parsed, default=str))
    mcp_tbl = clone.get("mcp_servers")
    if isinstance(mcp_tbl, dict):
        mcp_tbl.pop("matrix_swarm", None)
        if not mcp_tbl:
            clone.pop("mcp_servers", None)
    return clone


def _assert_codex_non_managed_ast_unchanged(
    codex_path: Path,
    before_toml: str,
    after_toml: str,
) -> None:
    before_parsed = _validate_toml_text(codex_path, before_toml)
    after_parsed = _validate_toml_text(codex_path, after_toml)
    if _without_managed_codex_ast(before_parsed) != _without_managed_codex_ast(after_parsed):
        raise ValueError(
            f"Refusing to modify {codex_path}: non-managed TOML keys would change after stripping matrix_swarm"
        )


def _wire_json_mcp_client(
    cfg_path: Path,
    *,
    cmd: str,
    args: List[str],
    env_map: Dict[str, str],
    include_stdio_type: bool = False,
    default_mode: Optional[int] = None,
) -> Tuple[str, Optional[str]]:
    """幂等写入基于 mcpServers JSON 结构的客户端配置，解析失败报错停止，修改前自动备份 `.bak` 并保留权限位。"""
    data: Dict[str, Any] = {}
    existing_raw: Optional[str] = None
    if cfg_path.is_file() and cfg_path.stat().st_size > 0:
        existing_raw = cfg_path.read_text(encoding="utf-8")
        data = _parse_json_config_object(cfg_path, existing_raw)

    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    elif not isinstance(servers, dict):
        raise ValueError(f"Invalid JSON config at {cfg_path}: 'mcpServers' must be an object")

    entry: Dict[str, Any] = {}
    if include_stdio_type:
        entry["type"] = "stdio"
    entry["command"] = cmd
    entry["args"] = list(args)
    if include_stdio_type or env_map:
        entry["env"] = dict(env_map)

    servers["matrix-swarm"] = entry
    rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    bak_path: Optional[Path] = None
    if existing_raw != rendered:
        bak_path = _backup_if_exists(cfg_path)
        _atomic_write_text(
            cfg_path,
            rendered,
            private=bool(env_map.get("MATRIX_NODE_TOKEN") or env_map.get("MATRIX_TOKEN")),
            default_mode=default_mode,
        )
    return str(cfg_path), (str(bak_path) if bak_path else None)


def _scan_toml_top_level_lines(lines: Sequence[str]) -> List[bool]:
    """标记每一行起始处是否处于顶层 TOML 语法上下文（即不在多行 `\"\"\"` 或 `'''` 字符串内部）。"""
    top_level_flags: List[bool] = []
    in_multiline: Optional[str] = None

    for line in lines:
        top_level_flags.append(in_multiline is None)
        pos = 0
        n = len(line)
        while pos < n:
            if in_multiline is None:
                ch = line[pos]
                if ch == "#":
                    break
                if line.startswith('"""', pos):
                    in_multiline = '"""'
                    pos += 3
                    continue
                if line.startswith("'''", pos):
                    in_multiline = "'''"
                    pos += 3
                    continue
                if ch == '"':
                    pos += 1
                    while pos < n:
                        if line[pos] == "\\":
                            pos += 2
                            continue
                        if line[pos] == '"':
                            pos += 1
                            break
                        pos += 1
                    continue
                if ch == "'":
                    pos += 1
                    while pos < n:
                        if line[pos] == "'":
                            pos += 1
                            break
                        pos += 1
                    continue
                pos += 1
            elif in_multiline == '"""':
                if line[pos] == "\\":
                    pos += 2
                    continue
                if line.startswith('"""', pos):
                    pos += 3
                    while pos < n and line[pos] == '"':
                        pos += 1
                    in_multiline = None
                    continue
                pos += 1
            else:  # in_multiline == "'''"
                if line.startswith("'''", pos):
                    pos += 3
                    while pos < n and line[pos] == "'":
                        pos += 1
                    in_multiline = None
                    continue
                pos += 1

    return top_level_flags


def _strip_codex_managed_toml_ex(existing_toml: str) -> Tuple[str, bool]:
    """仅在顶层 TOML 上下文（非多行字符串内）剥离受管 MATRIX_SWARM_MCP 块与旧 `[mcp_servers.matrix_swarm]` 表。

    若未命中任何受管段落，原样返回 `(existing_toml, False)`，绝不压缩或篡改用户空行与多行字符串！
    """
    if not existing_toml:
        return "", False

    lines = existing_toml.splitlines(keepends=True)
    top_flags = _scan_toml_top_level_lines(lines)
    removed_any = False

    # Pass 1: strip top-level # BEGIN MATRIX_SWARM_MCP ... # END MATRIX_SWARM_MCP blocks
    after_markers: List[str] = []
    idx = 0
    n_lines = len(lines)
    while idx < n_lines:
        if top_flags[idx] and lines[idx].strip() == "# BEGIN MATRIX_SWARM_MCP":
            end_idx: Optional[int] = None
            for scan in range(idx + 1, n_lines):
                if top_flags[scan] and lines[scan].strip() == "# END MATRIX_SWARM_MCP":
                    end_idx = scan
                    break
            if end_idx is None:
                raise ValueError("Unclosed '# BEGIN MATRIX_SWARM_MCP' marker block in Codex config.toml")
            removed_any = True
            # Trim at most one adjacent separator blank line that we inserted before the managed block
            if after_markers and after_markers[-1].strip() == "" and len(after_markers) >= 2:
                after_markers.pop()
            idx = end_idx + 1
            continue
        after_markers.append(lines[idx])
        idx += 1

    # Pass 2: strip top-level legacy unmarked [mcp_servers.matrix_swarm] / [mcp_servers.matrix_swarm.*] tables
    top_flags_2 = _scan_toml_top_level_lines(after_markers)
    kept: List[str] = []
    skipping_legacy = False
    for line_idx, line in enumerate(after_markers):
        is_top = top_flags_2[line_idx]
        if is_top and _LEGACY_CODEX_MATRIX_HEADER_RE.match(line):
            skipping_legacy = True
            removed_any = True
            continue
        if skipping_legacy:
            if is_top and _ANY_TOML_TABLE_HEADER_RE.match(line):
                skipping_legacy = False
                kept.append(line)
            continue
        kept.append(line)

    if not removed_any:
        return existing_toml, False

    cleaned = "".join(kept)
    if not cleaned.strip():
        return "", True
    if not cleaned.endswith("\n"):
        cleaned += "\n"
    return cleaned, True


def _strip_codex_managed_toml(existing_toml: str) -> str:
    cleaned, _changed = _strip_codex_managed_toml_ex(existing_toml)
    return cleaned.strip("\r\n")


def _wire_codex_toml(
    codex_path: Path,
    *,
    cmd: str,
    args: List[str],
    env_map: Dict[str, str],
    default_mode: Optional[int] = 0o600,
) -> Tuple[str, Optional[str]]:
    existing_toml = codex_path.read_text(encoding="utf-8") if codex_path.is_file() else ""
    if existing_toml.strip():
        _validate_toml_text(codex_path, existing_toml)
    cleaned_raw, _changed = _strip_codex_managed_toml_ex(existing_toml)
    cleaned = cleaned_raw.rstrip("\r\n")

    toml_args = ", ".join(f'"{_escape_toml_str(a)}"' for a in args)
    block_lines = [
        "# BEGIN MATRIX_SWARM_MCP",
        "[mcp_servers.matrix_swarm]",
        f'command = "{_escape_toml_str(cmd)}"',
        f"args = [{toml_args}]",
    ]
    if env_map:
        block_lines.append("[mcp_servers.matrix_swarm.env]")
        for k, v in sorted(env_map.items()):
            block_lines.append(f'{k} = "{_escape_toml_str(v)}"')
    block_lines.append("# END MATRIX_SWARM_MCP")
    managed_block = "\n".join(block_lines) + "\n"
    final_toml = f"{cleaned}\n\n{managed_block}" if cleaned else managed_block
    _assert_codex_non_managed_ast_unchanged(codex_path, existing_toml, final_toml)

    bak_path: Optional[Path] = None
    if existing_toml != final_toml:
        bak_path = _backup_if_exists(codex_path)
        _atomic_write_text(
            codex_path,
            final_toml,
            private=bool(env_map.get("MATRIX_NODE_TOKEN") or env_map.get("MATRIX_TOKEN")),
            default_mode=default_mode,
        )
    return str(codex_path), (str(bak_path) if bak_path else None)


def _is_managed_skill_file(skill_path: Path) -> bool:
    """仅当 SKILL.md 明确包含 matrix-swarm 托管标识时返回 True，避免误删用户同名自定义 Skill。"""
    try:
        content = skill_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    low = content.lower()
    if re.search(r"(?m)^\s*name:\s*['\"]?matrix-swarm['\"]?\s*$", low):
        return True
    if "matrix-swarm" in low and (
        "matrix swarm" in low or "mcp_servers.matrix_swarm" in low or "swarm_wait" in low
    ):
        return True
    return False


def _import_sdk_helpers(swarm_script: Optional[Path] = None) -> Tuple[Any, Any]:
    try:
        from matrix_swarm.sdk.matrix_swarm import (
            ensure_swarm_codex_home,
            resolve_safe_loopback_proxy_controls,
        )

        return ensure_swarm_codex_home, resolve_safe_loopback_proxy_controls
    except ImportError:
        if swarm_script is not None:
            sdk_dir = str(swarm_script.resolve().parent)
            if sdk_dir not in sys.path:
                sys.path.insert(0, sdk_dir)
        from matrix_swarm import (  # type: ignore
            ensure_swarm_codex_home,
            resolve_safe_loopback_proxy_controls,
        )

        return ensure_swarm_codex_home, resolve_safe_loopback_proxy_controls


def configure_node_mcp(
    *,
    python_exe: Optional[str] = None,
    swarm_script: Optional[Path] = None,
    skill_src: Optional[Path] = None,
    command: Optional[str] = None,
    hub_url: Optional[str] = None,
    node_token: Optional[str] = None,
    home_dir: Optional[Path] = None,
    clients: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """为 5 大 AI 编码客户端幂等织入 Matrix Swarm MCP 与 SKILL.md，并在修改前自动备份 `.bak`。"""
    home = home_dir.expanduser() if home_dir is not None else Path.home()
    is_win = sys.platform.startswith("win")
    selected = tuple(
        c.strip().lower()
        for c in (clients if clients is not None else SUPPORTED_MCP_CLIENTS)
        if c and c.strip().lower() in SUPPORTED_MCP_CLIENTS
    )

    eff_skill_src = skill_src if skill_src is not None else default_skill_source()
    eff_py = (python_exe or sys.executable or "python3").strip()
    cmd, args_fn = _resolve_mcp_command_builder(
        command=command,
        python_exe=eff_py,
        swarm_script=swarm_script,
    )

    mcp_env: Dict[str, str] = {}
    if hub_url and hub_url.strip():
        mcp_env["MATRIX_HUB_URL"] = hub_url.strip().rstrip("/")
    if node_token and node_token.strip():
        mcp_env["MATRIX_NODE_TOKEN"] = node_token.strip()

    report: Dict[str, Any] = {
        "home": str(home),
        "command": cmd,
        "python_exe": eff_py,
        "swarm_script": str(swarm_script.resolve()) if swarm_script is not None else None,
        "clients": {},
        "backups": {},
    }

    # 0. 先校验全部待改写客户端的既有 JSON/TOML 语法，任何损坏配置立即报错停止绝不部分写入或覆盖
    json_precheck_paths: Dict[str, Path] = {
        "antigravity": home / ".gemini" / "config" / "mcp_config.json",
        "claude": home / ".claude.json",
        "cursor": home / ".cursor" / "mcp.json",
        "windsurf": home / ".codeium" / "windsurf" / "mcp_config.json",
    }
    for cname, jpath in json_precheck_paths.items():
        if cname in selected and jpath.is_file() and jpath.stat().st_size > 0:
            data_chk = _parse_json_config_object(jpath, jpath.read_text(encoding="utf-8"))
            if data_chk.get("mcpServers") is not None and not isinstance(data_chk.get("mcpServers"), dict):
                raise ValueError(f"Invalid JSON config at {jpath}: 'mcpServers' must be an object")
    if "codex" in selected:
        codex_pre = home / ".codex" / "config.toml"
        if codex_pre.is_file() and codex_pre.stat().st_size > 0:
            _validate_toml_text(codex_pre, codex_pre.read_text(encoding="utf-8"))

    # 1. 安装跨客户端 SKILL.md (~/.agents/skills/matrix-swarm/SKILL.md & ~/.gemini/config/skills/matrix-swarm/SKILL.md)
    if eff_skill_src and eff_skill_src.is_file():
        skill_body = eff_skill_src.read_text(encoding="utf-8")
        installed_skills: List[str] = []
        for skill_dest in (
            home / ".agents" / "skills" / "matrix-swarm" / "SKILL.md",
            home / ".gemini" / "config" / "skills" / "matrix-swarm" / "SKILL.md",
        ):
            if not skill_dest.is_file() or skill_dest.read_text(encoding="utf-8") != skill_body:
                _backup_if_exists(skill_dest)
                _atomic_write_text(skill_dest, skill_body)
            installed_skills.append(str(skill_dest))
        report["skill_installed"] = True
        report["skill_paths"] = installed_skills

    # 2. Antigravity (~/.gemini/config/mcp_config.json)
    if "antigravity" in selected:
        p, bak = _wire_json_mcp_client(
            home / ".gemini" / "config" / "mcp_config.json",
            cmd=cmd,
            args=args_fn("antigravity"),
            env_map=mcp_env,
            include_stdio_type=False,
        )
        report["antigravity_mcp"] = p
        report["clients"]["antigravity"] = p
        if bak:
            report["backups"]["antigravity"] = bak

    # 3. Claude Code (~/.claude.json，新建默认 0600)
    if "claude" in selected:
        p, bak = _wire_json_mcp_client(
            home / ".claude.json",
            cmd=cmd,
            args=args_fn("claude"),
            env_map=mcp_env,
            include_stdio_type=True,
            default_mode=0o600,
        )
        report["claude_mcp"] = p
        report["clients"]["claude"] = p
        if bak:
            report["backups"]["claude"] = bak

    # 4. Codex CLI (~/.codex/config.toml，新建默认 0600)
    if "codex" in selected:
        p, bak = _wire_codex_toml(
            home / ".codex" / "config.toml",
            cmd=cmd,
            args=args_fn("codex"),
            env_map=mcp_env,
            default_mode=0o600,
        )
        report["codex_mcp"] = p
        report["clients"]["codex"] = p
        if bak:
            report["backups"]["codex"] = bak

    # 5. Cursor (~/.cursor/mcp.json)
    if "cursor" in selected:
        p, bak = _wire_json_mcp_client(
            home / ".cursor" / "mcp.json",
            cmd=cmd,
            args=args_fn("cli"),
            env_map=mcp_env,
            include_stdio_type=False,
        )
        report["cursor_mcp"] = p
        report["clients"]["cursor"] = p
        if bak:
            report["backups"]["cursor"] = bak

    # 6. Windsurf (~/.codeium/windsurf/mcp_config.json)
    if "windsurf" in selected:
        p, bak = _wire_json_mcp_client(
            home / ".codeium" / "windsurf" / "mcp_config.json",
            cmd=cmd,
            args=args_fn("cli"),
            env_map=mcp_env,
            include_stdio_type=False,
        )
        report["windsurf_mcp"] = p
        report["clients"]["windsurf"] = p
        if bak:
            report["backups"]["windsurf"] = bak

    # 7. 初始化后台受管 Swarm Worker 专属隔离 CODEX_HOME，并为私有 Paseo 守护进程同步注入本地代理与 AGY 文件凭证环境
    try:
        ensure_swarm_codex_home, resolve_safe_loopback_proxy_controls = _import_sdk_helpers(swarm_script)
        active_proxy_kv, _dead_proxy_keys = resolve_safe_loopback_proxy_controls(dict(os.environ))
        has_active_proxy = bool(active_proxy_kv)
        proxy_export_keys = (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "no_proxy",
        )

        default_trusted = [str(p) for p in (home / "project", home / "projects", home / "work") if p.is_dir()]
        paseo_wt_dir = home / ".local" / "share" / "MatrixAIHub" / "paseo" / "home" / "worktrees"
        default_trusted.append(str(paseo_wt_dir))
        eff_sdk_script = swarm_script.resolve() if swarm_script is not None else (Path(__file__).resolve().parent / "sdk" / "matrix_swarm.py")
        iso_codex_home = ensure_swarm_codex_home(
            user_codex_home=home / ".codex",
            python_exe=eff_py,
            swarm_script=eff_sdk_script,
            trusted_paths=default_trusted,
        )
        if iso_codex_home:
            report["swarm_codex_home"] = iso_codex_home

        paseo_cfg_path = home / ".local" / "share" / "MatrixAIHub" / "paseo" / "home" / "config.json"
        if paseo_cfg_path.is_file() and not paseo_cfg_path.is_symlink():
            try:
                paseo_cfg = json.loads(paseo_cfg_path.read_text(encoding="utf-8"))
                if isinstance(paseo_cfg, dict):
                    agents_blk = paseo_cfg.setdefault("agents", {})
                    if isinstance(agents_blk, dict):
                        provs_blk = agents_blk.setdefault("providers", {})
                        if isinstance(provs_blk, dict):
                            cfg_dirty = False
                            for prov_name in ("antigravity", "claude", "codex"):
                                prov_obj = provs_blk.setdefault(prov_name, {})
                                if not isinstance(prov_obj, dict):
                                    continue
                                env_blk = prov_obj.setdefault("env", {})
                                if not isinstance(env_blk, dict):
                                    continue
                                if prov_name == "codex" and iso_codex_home:
                                    if env_blk.get("CODEX_HOME") != iso_codex_home:
                                        env_blk["CODEX_HOME"] = iso_codex_home
                                        cfg_dirty = True
                                    report["paseo_codex_home_configured"] = True
                                if prov_name == "antigravity":
                                    if "AGY_CLI_FORCE_FILE_TOKEN_STORAGE" not in env_blk:
                                        env_blk["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
                                        cfg_dirty = True
                                for pk in proxy_export_keys:
                                    if pk in active_proxy_kv:
                                        if env_blk.get(pk) != active_proxy_kv[pk]:
                                            env_blk[pk] = active_proxy_kv[pk]
                                            cfg_dirty = True
                                    elif pk in env_blk:
                                        env_blk.pop(pk, None)
                                        cfg_dirty = True
                            if cfg_dirty:
                                _atomic_write_text(
                                    paseo_cfg_path,
                                    json.dumps(paseo_cfg, indent=2, ensure_ascii=False) + "\n",
                                    private=True,
                                )
                            report["paseo_proxy_configured"] = bool(has_active_proxy)
            except (OSError, ValueError):
                pass

        if sys.platform.startswith("linux"):
            paseo_unit_path = home / ".config" / "systemd" / "user" / "matrix-paseo.service"
            dropin_path = home / ".config" / "systemd" / "user" / "matrix-paseo.service.d" / "10-matrix-proxy.conf"
            if paseo_unit_path.is_file() and not paseo_unit_path.is_symlink():
                if has_active_proxy and active_proxy_kv:
                    if dropin_path.is_symlink():
                        dropin_path.unlink()
                    env_lines = [
                        "# Managed by matrix-swarm wire — local proxy for matrix-paseo & ACP providers",
                        "[Service]",
                    ]
                    for pk, pval in active_proxy_kv.items():
                        systemd_escaped = pval.replace("\\", "\\\\").replace("%", "%%")
                        env_lines.append(f'Environment="{pk}={systemd_escaped}"')
                    _atomic_write_text(dropin_path, "\n".join(env_lines) + "\n")
                    report["systemd_paseo_proxy_dropin"] = str(dropin_path)
                elif dropin_path.exists() or dropin_path.is_symlink():
                    try:
                        dropin_path.unlink()
                    except OSError:
                        pass
                    report["systemd_paseo_proxy_dropin"] = None
    except Exception as exc_iso:
        report["swarm_codex_home_warning"] = str(exc_iso)

    # 8. 当以独立脚本方式指定 swarm_script 时，在 POSIX 建立 ~/.local/bin 快捷链接
    if not is_win and swarm_script is not None:
        bin_dir = home / ".local" / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        sdk_dir = swarm_script.parent
        for py_name, bin_name in (
            ("matrix_swarm.py", "matrix-swarm"),
            ("matrix_swarmd.py", "matrix-swarmd"),
            ("matrix_lease.py", "matrix-lease"),
        ):
            src_file = sdk_dir / py_name
            if not src_file.is_file():
                continue
            src_file.chmod(src_file.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            dst_link = bin_dir / bin_name
            if dst_link.is_symlink() or not dst_link.exists():
                if dst_link.is_symlink():
                    dst_link.unlink()
                dst_link.symlink_to(src_file.resolve())
            elif py_name != "matrix_lease.py":
                shutil.copy2(src_file, dst_link)
        report["local_bin_linked"] = True

    return report


def uninstall_node_mcp(
    *,
    home_dir: Optional[Path] = None,
    clients: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """无损卸载 5 大客户端的 matrix-swarm MCP 条目与托管 SKILL.md（解析失败报错停止、修改前必建 .bak、保留权限位与其他用户配置）。"""
    home = home_dir.expanduser() if home_dir is not None else Path.home()
    selected = tuple(
        c.strip().lower()
        for c in (clients if clients is not None else SUPPORTED_MCP_CLIENTS)
        if c and c.strip().lower() in SUPPORTED_MCP_CLIENTS
    )
    removed: Dict[str, str] = {}
    backups: Dict[str, str] = {}
    skipped: List[str] = []

    json_targets: Dict[str, Path] = {
        "claude": home / ".claude.json",
        "antigravity": home / ".gemini" / "config" / "mcp_config.json",
        "cursor": home / ".cursor" / "mcp.json",
        "windsurf": home / ".codeium" / "windsurf" / "mcp_config.json",
    }

    # 先对所有待卸载目标执行严格 JSON/TOML 语法预检，损坏文件立即报错停止绝不覆盖
    parsed_json_targets: Dict[str, Dict[str, Any]] = {}
    for cname, cfg_path in json_targets.items():
        if cname not in selected or not cfg_path.is_file() or cfg_path.stat().st_size <= 0:
            continue
        parsed_json_targets[cname] = _parse_json_config_object(cfg_path, cfg_path.read_text(encoding="utf-8"))

    codex_path = home / ".codex" / "config.toml"
    existing_codex_toml: Optional[str] = None
    if "codex" in selected and codex_path.is_file():
        existing_codex_toml = codex_path.read_text(encoding="utf-8")
        if existing_codex_toml.strip():
            _validate_toml_text(codex_path, existing_codex_toml)

    for cname, cfg_path in json_targets.items():
        if cname not in selected:
            continue
        if cname not in parsed_json_targets:
            skipped.append(cname)
            continue
        data = parsed_json_targets[cname]
        servers = data.get("mcpServers")
        if isinstance(servers, dict) and "matrix-swarm" in servers:
            bak = _backup_if_exists(cfg_path)
            if bak is not None:
                backups[cname] = str(bak)
            servers.pop("matrix-swarm", None)
            _atomic_write_text(cfg_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            removed[cname] = str(cfg_path)
        else:
            skipped.append(cname)

    if "codex" in selected:
        if existing_codex_toml is not None:
            new_text, codex_changed = _strip_codex_managed_toml_ex(existing_codex_toml)
            if codex_changed and new_text != existing_codex_toml:
                _assert_codex_non_managed_ast_unchanged(codex_path, existing_codex_toml, new_text)
                bak = _backup_if_exists(codex_path)
                if bak is not None:
                    backups["codex"] = str(bak)
                _atomic_write_text(codex_path, new_text)
                removed["codex"] = str(codex_path)
            else:
                skipped.append("codex")
        else:
            skipped.append("codex")

    removed_skills: List[str] = []
    skipped_skills: List[str] = []
    for skill_dest in (
        home / ".agents" / "skills" / "matrix-swarm" / "SKILL.md",
        home / ".gemini" / "config" / "skills" / "matrix-swarm" / "SKILL.md",
    ):
        if skill_dest.is_file():
            if not _is_managed_skill_file(skill_dest):
                skipped_skills.append(str(skill_dest))
                continue
            try:
                skill_dest.unlink()
                removed_skills.append(str(skill_dest))
                parent = skill_dest.parent
                if parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
            except OSError:
                pass

    return {
        "ok": True,
        "home": str(home),
        "removed_clients": removed,
        "backups": backups,
        "skipped_clients": skipped,
        "removed_skills": removed_skills,
        "skipped_skills": skipped_skills,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Wire or unwire Matrix Swarm MCP & Skill across 5 AI coding clients")
    parser.add_argument("--hub", "--hub-url", dest="hub_url", default=None, help="Optional MATRIX_HUB_URL injected into MCP env")
    parser.add_argument("--token", "--node-token", dest="node_token", default=None, help="Optional MATRIX_NODE_TOKEN injected into MCP env")
    parser.add_argument("--command", default=None, help="Override MCP launcher executable")
    parser.add_argument("--uninstall", action="store_true", help="Cleanly remove matrix-swarm MCP entries and SKILL.md")
    args = parser.parse_args(argv)

    try:
        if args.uninstall:
            res = uninstall_node_mcp()
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        python_exe = sys.executable or "python3"
        if sys.platform == "darwin" and "Xcode.app" in python_exe and Path("/usr/bin/python3").is_file():
            python_exe = "/usr/bin/python3"
        res = configure_node_mcp(
            python_exe=python_exe,
            command=args.command,
            hub_url=args.hub_url,
            node_token=args.node_token,
        )
    except ValueError as exc:
        sys.stderr.write(f"matrix-swarm wire error: {exc}\n")
        return 1
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
