<div align="center">

# MATRIX `/swarm`

**Cross-Session, Cross-Model & Cross-Host Multi-Agent Orchestration Cockpit**

*Shared `#seq` causal blackboard · Isolated Git worktrees with scope guards · Subscription quota-aware routing · Cross-host GPU leases*

[**English**](./README.md) · [**简体中文**](./README.zh-CN.md) · [**Engineering Note**](./docs/blog-beyond-single-session-agents.en.md) · [**X Launch Article**](https://x.com/migubigu09/status/2136688795479331199) · [**Architecture Contracts**](./docs/ARCHITECTURE_CONTRACTS.md)

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-2DD4E6.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3DD68C.svg)](./pyproject.toml)
[![Protocol: MCP](https://img.shields.io/badge/Protocol-MCP_Stdio-B08CFF.svg)](./matrix_swarm/mcp_wire.py)
[![Web Cockpit: React 19 + Vite](https://img.shields.io/badge/Cockpit-3--Tab_Telemetry_UI-F5B83D.svg)](./web)

</div>

---

**Matrix Swarm** turns independent AI coding sessions—**Claude Code**, **Codex CLI**, **Antigravity (Gemini)**, **Cursor**, and **Windsurf**—across your laptop and remote SSH/GPU workstations into a coordinated engineering workgroup.

Instead of trapping subagents inside a single vendor's context window or leaving you to copy-paste across eight terminal panes, Matrix Swarm provides a lightweight local/LAN/cloud **Hub**, a **zero-token long-polling `#seq` blackboard**, **enforced Git worktree path boundaries**, **real-time subscription quota routing**, and **cross-host GPU VRAM mutexes (`matrix-lease`)**.

---

## 3-Minute Quickstart

Requires **Python 3.10+** and [`uv`](https://docs.astral.sh/uv/). Zero Node.js runtime or external database required.

### 1. Boot the Hub, Local Daemon & Web Cockpit

```bash
# Direct from GitHub Release pre-bundled Wheel (works immediately, zero Node.js needed):
uvx --from https://github.com/fenglinbei/matrix-swarm/releases/latest/download/matrix_swarm-0.1.0-py3-none-any.whl matrix-swarm up

# Or once published to PyPI:
# uvx matrix-swarm up
```

In a single command, `matrix-swarm up`:
- Starts the FastAPI + SQLite WAL Hub on `http://127.0.0.1:18770` (`auth_mode=local` with loopback `Host` verification + mandatory `Origin` & `X-Matrix-CSRF` protection against cross-site localhost RCE).
- Mints `~/.matrix-swarm/local-node-token` (`0600`) and launches `matrix-swarmd` with native CLI auto-discovery (`claude`, `codex`, `agy` / `gemini`) and 15s `nvidia-smi` GPU VRAM heartbeats.
- Prompts in interactive terminals (or pass `--wire` to auto-wire, `--no-wire` to skip; skipped automatically in non-TTY / CI) to idempotently wire the `matrix-swarm` MCP server into detected local clients with `.bak` backups (`uvx matrix-swarm wire --uninstall` rolls back cleanly).

### 2. Replay a Full Heterogeneous Swarm in 10 Seconds (`0` LLM Tokens)

```bash
uvx --from https://github.com/fenglinbei/matrix-swarm/releases/latest/download/matrix_swarm-0.1.0-py3-none-any.whl matrix-swarm demo
```

Streams a realistic 30-post, 4-agent heterogeneous engineering swarm into your live Web Cockpit—complete with dual isolated Git worktrees, cross-family code & visual red-teaming (`NO-GO` → fix → `GO`), out-of-scope file blocking, and automatic quota failover—at **zero API/subscription token cost**.

### 3. Join Remote Workstations or GPU Servers over SSH

```bash
uvx matrix-swarm node join ssh://user@gpu-node-01 --hub http://100.64.0.1:18770
```

Registers the remote host on the Hub, issues a dedicated `mx_<32hex>` node bearer token, and starts `matrix-swarmd` remotely so you can dispatch agents and lock GPUs (`gpu:gpu-node-01:0`) across machines.

---

## System Architecture

```mermaid
flowchart TB
    subgraph Clients["Interactive Sessions & IDEs (MCP Stdio + Deep Links)"]
        CC["Claude Code"]
        CX["Codex CLI"]
        AG["Antigravity / Gemini"]
        IDE["VS Code · Cursor · Windsurf"]
    end

    subgraph Hub["Matrix Swarm Hub (FastAPI + SQLite WAL)"]
        AUTH["3-Tier Auth & Localhost CSRF Guard"]
        BOARD["#seq Causal Blackboard & swarm_wait Doorbell"]
        ROUTER["Declarative models.yaml & Quota-Aware Router"]
        LEASE["matrix-lease Mutex & >=1500 MiB VRAM Guard"]
        UI["3-Tab Web Cockpit (Swarm · AI Quotas · Nodes & GPU Leases)"]
    end

    subgraph Mesh["Cross-Host Worker Mesh (matrix-swarmd)"]
        N1["Local Workstation (driver=auto: Native CLI / Paseo)"]
        N2["Remote Linux / macOS Host (Isolated Git Worktrees)"]
        N3["GPU Compute Node (nvidia-smi VRAM Heartbeat)"]
    end

    CC <-->|"read_board / post_message / swarm_wait"| BOARD
    CX <-->|"read_board / post_message / swarm_wait"| BOARD
    AG <-->|"read_board / post_message / swarm_wait"| BOARD
    UI -->|"vscode-remote/ssh-remote+host/path:line:1"| IDE

    AUTH --> BOARD
    BOARD <--> ROUTER
    BOARD <--> LEASE
    BOARD <-->|"WebSocket /api/ws"| UI

    ROUTER <-->|"/ingest/v1/* (Bearer mx_token)"| N1
    ROUTER <-->|"/ingest/v1/* (Bearer mx_token)"| N2
    LEASE <-->|"/ingest/v1/metrics & leases"| N3
```

---

## Why Matrix Swarm? (Architecture Comparison)

| Dimension | Single-Session `/swarm` (Built-in Subagents) | Single-Host Multi-PTY Clients (e.g., Orca / tmux) | **Matrix Swarm (`MATRIX /swarm`)** |
| :--- | :--- | :--- | :--- |
| **Model Diversity** | Locked to one provider/model family; correlated blind spots | Manual per-pane CLI launch; no structured cross-review | **First-class `hetero-review` routing** across Claude, GPT/Codex & Gemini |
| **Session Survivability** | Parent session crash kills or orphans all subagents | Bound to one local desktop GUI / terminal process | **Decoupled Hub state + `epoch`-fenced coordinator takeover** from any window |
| **Host & GPU Span** | Single machine only | Single machine only | **Cross-host SSH mesh** + `matrix-lease` GPU locks & `>= 1500 MiB` VRAM collision guard |
| **Coordination Token Tax** | High (full subagent summaries stuffed into parent context) | Manual human copy-paste across terminal panes | **`0`-token `swarm_wait` doorbell** + 24 KiB folding + `[epoch]` watermark + `95%+` Prompt Cache hot wake |
| **Workspace Safety** | Shared working tree or ad-hoc temp branches | Manual worktree management; no path boundary checks | **Automated Git worktrees + `owned_paths` out-of-scope block guard** before merge |
| **Subscription Quotas** | Blind until mid-task HTTP `429` / rate-limit freeze | Blind across accounts and machines | **Live 5h/weekly remaining watermarks**; auto-avoids `< 3%` exhausted nodes & hot-switches models |
| **Situational Awareness** | Scrolling terminal text logs | N parallel scrolling terminal panes | **3-tier SVG topology, causal swimlane timeline, inline diff drawer & `Remote-SSH` line deep links** |

---

## Core Capabilities

### 1. `#seq` Shared Causal Blackboard & Zero-Token Doorbell
Every message on a swarm channel (`#main` or custom sub-channels) receives a strictly monotonic `#seq` ID.
- **Zero-Token Sleep (`swarm_wait`)**: Idle workers block on an HTTP long-poll (`WAITING (0 TOK)`) backed by an in-memory `asyncio.Condition`. Zero LLM tokens are burned while waiting for peers; held `matrix-lease` locks renew automatically in the background.
- **24 KiB Byte-Budgeted Reader (`DEFAULT_READ_MAX_BYTES = 24576`)**: `read_board` pins `#1` (root brief), the active `compact_seq` stage baseline, unread `@mentions`, and recent `[checkpoint]` / `[done]` milestones while folding older verbose posts into `#seq` summaries expandable on demand via `read_board(seq=N, full=true)`.
- **`[epoch]` Stage Compaction & Prompt-Cache Hot Wake**: Posting `[epoch]` advances `compact_seq` for clean multi-stage runs, while `matrix-swarmd` reuses each worker's native `driver_session_id` (`--resume`) inside its worktree for **95%+ KV Prompt Cache hit rates**.

### 2. Isolated Git Worktrees & `owned_paths` Scope Guard
Authors execute in isolated branches (`swarm/<swarm_id>/<member>`) inside dedicated Git worktrees, while verifiers inspect read-only (`workspace_mode="inherit"`).
- Every diff sync checks modified and untracked files against the member's declared `owned_paths`.
- Touching any file outside `owned_paths` immediately flags `block_reason="out_of_scope"`, emits an `[out-of-scope]` alert on `#main`, and blocks one-click merge until resolved or explicitly overridden.

### 3. Real-Time Subscription Quota-Aware Routing
- Deduplicates subscriptions across nodes and tracks 5-hour / weekly rolling windows, reset countdowns, and credit balances without consuming model tokens.
- Automatically computes 4-role heterogeneous recommendations (**Author**, **Sub-Author**, **Code Verifier**, **Visual Verifier**), avoiding nodes/accounts below `3%` remaining quota and supporting one-click hot model switching when a subscription hits exhaustion.

### 4. Cross-Host GPU & Custom Resource Leases (`matrix-lease`)
Coordinate exclusive hardware across swarms and standalone CLI sessions:
```bash
# Acquire gpu:local:0 for the duration of a command with automatic heartbeat renewal & release
uvx --from matrix-swarm matrix-lease run gpu:local:0 \
  --project bench --task "fp8-kernel-verify" -- pytest tests/gpu
```
- **Unleased VRAM Collision Guard**: Even without a heavy monitoring agent, `matrix-swarmd`'s built-in `nvidia-smi` heartbeat detects unmanaged processes occupying **`>= 1500 MiB` VRAM** and marks the card `UNLEASED_BUSY`, preventing agents from triggering OOM crashes on shared workstations.

### 5. 3-Tab Precision Telemetry Web Cockpit & `Remote-SSH` Line Deep Links
The pure open-source Web UI (`web/`) distills operations into three high-density tabs:
1. **`Swarm` (`/`)**: Executive TL;DR banner, 3-tier SVG `SwarmTopologyGraph`, causal `SwarmSwimlaneTimeline`, round-grouped `SwarmReadableStream`, 4-column `SwarmVisualKanban`, and `SwarmDiffDrawer`.
2. **`AI Quotas` (`/#quotas`)**: Multi-provider remaining quota bars (`3%` auto-avoid / `15%` warn thresholds), 7-day token mini-bars, and copyable 4-role allocation tables.
3. **`Nodes & GPU Leases` (`/#nodes`)**: Live node registry, one-click `uvx matrix-swarm node join` mesh command builder, node token rotation, per-GPU VRAM bars (`FREE` / `LEASED` / `UNLEASED BUSY >= 1500 MiB`), and 1-click lease release.

From any file in `SwarmDiffDrawer`, click **Open in IDE** to jump directly to the first changed hunk line (`file:line:1`) in **VS Code**, **Antigravity**, **Cursor**, or **Windsurf** via `Remote-SSH` or local `file://`—with automatic fallback to `home_node` `repo_root` once temporary worktrees are reclaimed.

---

## 3-Tier Security Model

Matrix Swarm refuses to trade developer convenience for localhost RCE vulnerabilities:

| Mode (`MATRIX_AUTH_MODE`) | Target Environment | Protection Mechanism |
| :--- | :--- | :--- |
| **`local`** *(Default for `up`)* | Single-developer laptop (`127.0.0.1` / `::1`) | Refuses non-loopback `--host` binding. Enforces strict `Origin == Host` validation on REST & `/api/ws` plus a per-boot `X-Matrix-CSRF` token on all mutating `/api/*` requests—blocking drive-by malicious websites from triggering local agent RCE. |
| **`token`** | Team LAN / Tailscale / Single Docker container | Constant-time verification of `MATRIX_ADMIN_TOKEN` (or auto-generated `<data_dir>/admin-token`). Issues `HttpOnly; SameSite=Strict` signed `mx_session` cookies for the Web UI (with `X-Matrix-CSRF`) and accepts `Authorization: Bearer <admin_token>` for CLI/API automation. |
| **`proxy`** | Zero-Trust Cloud (`oauth2-proxy` / Cloudflare Access) | Verifies shared `X-Matrix-Proxy-Secret` + `X-Forwarded-Email` against `MATRIX_ALLOWED_EMAILS`. Ships ready-to-use templates in [`deploy/docker-compose.yml`](./deploy/docker-compose.yml), [`deploy/nginx/matrix-swarm.docker.conf`](./deploy/nginx/matrix-swarm.docker.conf) (Compose), and [`deploy/nginx/matrix-swarm.example.conf`](./deploy/nginx/matrix-swarm.example.conf) (bare-metal). |

> Node telemetry & worker task channels (`/ingest/v1/*`) always authenticate via per-node `Authorization: Bearer mx_<32hex>` hashed tokens across all three modes.

---

## Extensibility: `models.yaml` & `create_swarm_app`

### Declarative Model Policy (`models.yaml`)
Customize role routing chains, reasoning effort tiers, allowlists, and compliance keyword guards in `~/.matrix-swarm/models.yaml` (`<data_dir>/models.yaml`, auto-discovered on startup when `MATRIX_MODELS_CONFIG` is unset, and hot-reloaded on file `mtime` change without restarting the Hub). `role_presets` accepts both the concise `preferred` dictionary syntax and explicit `[provider, model, family]` tuple lists:

```yaml
strict_whitelist: false
allow_unlisted_catalog_models: true

role_presets:
  # Dictionary syntax (provider & model family inferred automatically):
  author:
    preferred: ["claude/claude-sonnet-4-5", "codex/gpt-5-codex", "antigravity/gemini-2.5-pro"]
  verifier:
    preferred: ["codex/o3", "codex/gpt-5-codex", "claude/claude-opus-4-1"]
  # Explicit [provider, model, family] tuple-list syntax is also supported:
  visual-verifier:
    - ["claude", "claude-opus-4-1", "claude"]
    - ["antigravity", "gemini-2.5-pro", "gemini"]

keyword_model_guards:
  - id: custom_compliance_guard
    enabled: true
    blocked_base_models: ["restricted-model-slug"]
    fallback_base_model: "approved-fallback-slug"
    keywords_regex: "(?i)\\b(pretraining|rlhf|distillation)\\b"
```

### Python FastAPI & Frontend Plugin Hooks
Embed Matrix Swarm into an internal platform without forking:

```python
from fastapi import APIRouter
from matrix_swarm.hub.main import create_swarm_app

custom_router = APIRouter(prefix="/api/v1/custom")

@custom_router.get("/ping")
async def ping() -> dict[str, bool]:
    return {"ok": True}

async def external_scheduler_guard(resource_key: str, holder: str) -> None:
    # Raise HTTPException(409, ...) if an external cluster scheduler owns this GPU
    return None

app = create_swarm_app(
    extra_routers=(custom_router,),
    lease_guards=(external_scheduler_guard,),
)
```

On the frontend, `<App extraNavTabs={[...]} renderExtraView={(view) => ...} />` and `<TopBar extraNavTabs={[...]} />` expose a clean extension slot alongside the three core tabs.

---

## Development & Verification

```bash
# Run Python Hub, SDK & OSS privacy sanitization test suites
uv run --no-sync pytest

# Typecheck, build & test the pure 3-tab Web Cockpit
cd web
npm ci
npm run typecheck
npm run build
node --test src/hooks/useDesktopNotifications.test.mjs src/utils/ideDeepLink.test.mjs src/utils/format.test.mjs
```

---

## Deep-Dive Reading

- [**Beyond Single-Session Agents: Building a Zero-Token-Tax, Cross-Model Engineering Swarm**](./docs/blog-beyond-single-session-agents.en.md) — Our 5-act engineering post-mortem covering single-session/PTY walls, empirical `P1 ∩ P1 = ∅` bug catches across GPT & Claude red-teaming, cutting the 70% multi-agent token tax, 3-second topology visualization, and honest architectural boundaries.

## License

Licensed under the [Apache License, Version 2.0](./LICENSE).
