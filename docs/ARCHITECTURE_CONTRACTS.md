# Matrix Swarm Open-Source Architecture & Slice Contracts (v0.1.0)

This document defines the binding cross-slice contracts for the open-source `matrix-swarm` package (Apache-2.0). Every slice author and verifier must keep these interfaces strictly compatible.

---

## 1. Package & CLI Layout (`pyproject.toml`)

- **Distribution / PyPI Package**: `matrix-swarm` (`version = "0.1.0"`, `Apache-2.0`)
- **Console Scripts**:
  - `matrix-swarm = "matrix_swarm.cli:main"`
  - `matrix-swarmd = "matrix_swarm.sdk.matrix_swarmd:main"`
  - `matrix-lease = "matrix_swarm.sdk.matrix_lease:main"`
- **Default Runtime State Root**: `~/.matrix-swarm/` (overridable via `MATRIX_DATA_DIR` / `--data-dir`), containing:
  - `swarm.db` (SQLite WAL database)
  - `local-node-token` (`0o600`, auto-minted local node `mx_<32hex>` token for `matrix-swarm up`)
  - `admin-token` (`0o600`, auto-minted admin token when `MATRIX_AUTH_MODE=token` and `MATRIX_ADMIN_TOKEN` is unset)
  - `models.yaml` (optional user override automatically loaded from `<data_dir>/models.yaml` when `MATRIX_MODELS_CONFIG` is unset; falls back to bundled `matrix_swarm/hub/models.yaml`)
- **Bundled Frontend Static Assets**:
  - Built frontend assets from `web/dist` are copied into `matrix_swarm/_web_dist/` during wheel build (`scripts/build_wheel.sh`).
  - `matrix_swarm.hub.main._resolve_static_dir` checks `cfg.static_dir` first, then falls back automatically to `Path(__file__).resolve().parent.parent / "_web_dist"`, then `<repo_root>/web/dist`.

---

## 2. Pluggable 3-Tier Authentication & Localhost CSRF Defense (`matrix_swarm/hub/config.py` & `auth.py`)

`Settings.auth_mode: Literal["local", "token", "proxy"]` (`MATRIX_AUTH_MODE`, default `"local"`, unless `dev_bypass_auth` / `proxy_secret` legacy env vars explicitly request proxy compatibility):
- **Legacy env compatibility**: If `MATRIX_AUTH_MODE` is NOT explicitly set in env, and `MATRIX_PROXY_SECRET` is non-empty (or `Settings(proxy_secret=..., dev_bypass_auth=False)` is instantiated in existing unit tests), behave as `"proxy"` mode (unless `dev_bypass_auth=True` on loopback). When `matrix-swarm up` launches locally without `MATRIX_PROXY_SECRET`, set `MATRIX_AUTH_MODE=local`.
- **Mode 1 — `local` (Loopback Quickstart Default)**:
  - Refuses to bind non-loopback `--host` (e.g. `0.0.0.0`) in `matrix-swarm up` unless `--auth-mode token` or `--auth-mode proxy` is selected.
  - Only loopback clients (`127.0.0.1`, `::1`, or `testclient` when `dev_allow_testclient=True`) are accepted (`403` otherwise).
  - **Mandatory Localhost Cross-Site RCE / CSRF Guard**:
    - On Hub startup, generate `app.state.csrf_token = secrets.token_hex(24)` (or deterministic override in settings if needed).
    - Expose `GET /api/v1/auth/session` (always HTTP `200`, never `401`/`403`) returning:
      ```json
      {
        "authenticated": true,
        "auth_mode": "local",
        "user_email": "local@matrix.localhost",
        "auth_user": "local",
        "csrf_token": "<csrf_token>",
        "login_url": null
      }
      ```
      (Also validate `Origin` on `GET /api/v1/auth/session`: if an `Origin` header is present and its host+port does NOT match the request `Host` header, return HTTP `403` so a cross-origin evil site can never read `csrf_token` even if CORS were misconfigured; and do NOT enable permissive CORS!).
    - For every mutating `/api/*` request (`POST`, `PUT`, `PATCH`, `DELETE`) in `local` mode:
      - Allow non-browser local CLI / SDK calls that carry `Authorization: Bearer <local-node-token or admin-token>` OR `X-Matrix-CSRF: <csrf_token>`.
      - Reject (`403 CSRF validation failed`) any request that lacks a valid `X-Matrix-CSRF` header (except `testclient` when `settings.dev_allow_testclient=True` AND `not settings.enforce_csrf_in_tests`), AND reject (`403 Cross-origin request blocked`) whenever an `Origin` header is present whose `netloc` does not match request `Host` (or `Sec-Fetch-Site` is `"cross-site"`).
    - For `/api/ws` in `local` mode: if `Origin` header is present, its `netloc` MUST match `websocket.headers.get("host")` (`close(code=1008)` otherwise).
- **Mode 2 — `token` (Team LAN / Tailscale Mode)**:
  - Uses `MATRIX_ADMIN_TOKEN` (or auto-generated `<data_dir>/admin-token`).
  - `POST /api/v1/auth/login` accepts `{"token": "..."}` (verifying `Origin` matches `Host` if `Origin` present), sets `HttpOnly; SameSite=Strict` signed cookie `mx_session`, and returns `{"ok": true, "csrf_token": app.state.csrf_token}`.
  - `POST /api/v1/auth/logout` clears `mx_session`.
  - Requests to `/api/*` authenticate via EITHER `Authorization: Bearer <admin_token>` OR valid `mx_session` cookie (cookie-authenticated mutating requests MUST also supply `X-Matrix-CSRF` + matching `Origin`!). Unauthenticated `/api/*` returns `401 Unauthorized` (so Web UI shows the Token Login dialog).
- **Mode 3 — `proxy` (Zero-Trust Cloud `oauth2-proxy` / Cloudflare Access Mode)**:
  - Preserves existing `X-Matrix-Proxy-Secret` + `X-Forwarded-Email` against `MATRIX_ALLOWED_EMAILS` (`403` when missing/invalid).
- **Node Ingest Auth (`/ingest/v1/*`)**:
  - Always authenticates via `Authorization: Bearer mx_<32hex>` against `nodes.token_hash` across all 3 modes.

---

## 3. Declarative `models.yaml` (`matrix_swarm/hub/model_policy.py` & `models.yaml`)

- **Config Discovery & Per-Path Cache Isolation**: Resolves in priority order `MATRIX_MODELS_CONFIG` > `<settings.data_dir>/models.yaml` (default `~/.matrix-swarm/models.yaml`) > bundled `matrix_swarm/hub/models.yaml`, caching policy state per resolved path with `mtime`-based hot reload without restarting the Hub.
- **Dual `role_presets` Syntax Compatibility**: Accepts both explicit tuple lists `[[provider, model, family], ...]` and `{preferred: ["provider/model", ...]}` dictionary syntax (automatically inferring provider and model family).
- **Open-Source Default Philosophy (Inclusive + Smart `hetero-review`)**:
  - Recognizes BOTH public/standard CLI model slugs (`claude-opus-4*`, `claude-sonnet-4*`, `claude-opus-5*`, `gpt-5*`, `gpt-6*`, `o3*`, `o4*`, `gemini-2.5*`, `gemini-3*`, `gemini-4*`, `gemini-helium*`) AND custom user-configured models in `models.yaml` (`allow_unlisted_catalog_models: true` by default in `models.yaml`, with `strict_whitelist: false` default and `strict_whitelist: true` toggleable for enterprise/lab lock-down!).
  - Supports `disallowed_models` regex/list and `keyword_model_guards` list in `models.yaml`:
    ```yaml
    keyword_model_guards:
      - id: opus56_llm_research_guard
        enabled: true
        blocked_base_models: ["claude-opus-5-6"]
        fallback_base_model: "claude-opus-5-5"
        warning: "⚠️ Compliance guard: Tasks involving LLM pretraining/architecture/alignment research automatically avoid claude-opus-5-6 and fall back to claude-opus-5-5 / codex / gemini."
        keywords_regex: "(?i)(大模型|预训练|分词器|微调|模型蒸馏|强化学习对齐|\\b(?:llm|llms|pretrain|pretraining|tokenizer|scaling\\s+laws?|rlhf|grpo|dpo|sft|fine-tun(?:e|ing)|distillation|transformer\\s+architecture|moe\\s+routing|alignment\\s+research)\\b)"
    ```
  - Preserves backward compatibility with existing Python function signatures imported by `swarm.py` and `ai_quotas.py` (`ROLE_MODEL_PRESETS`, `CORE_MODEL_PROVIDERS`, `ModelPolicyError`, `resolve_explicit_model_spec`, `filter_and_expand_catalog_models`, `catalog_supports_model`, `detect_llm_research_keyword`, `OPUS56_LLM_RESEARCH_WARNING`, etc.).

---

## 4. Hub Plugin Hooks, Clean Dynamic Nodes & SQLite Safety (`create_swarm_app`)

- `create_swarm_app(settings=None, *, enable_background_tasks=True, extra_routers=(), lease_guards=(), alert_sink=None) -> FastAPI` (aliased as `create_app` for backward compatibility).
- **Zero `SEED_NODES`**: `SEED_NODES = []` in `db.py`! No hardcoded hostnames are seeded into fresh databases.
  - When `settings.auto_bootstrap_local_node` is `True` (used by `matrix-swarm up`), `init_db` ensures a local node record (`id=settings.local_node_id` default `"local"`, `display_name=settings.local_node_name` default `socket.gethostname()`, `role="workstation"`) exists and persists its plaintext token in `<data_dir>/local-node-token` (`0o600`).
- **SQLite Orphan-Transaction Prevention**:
  - In `ReentrantAsyncLock` / `acquire_db_write_lock(db)`: when exiting the outermost lock (`depth == 1`) with an exception (`exc_type is not None`), if `db.in_transaction` is `True`, automatically `await db.rollback()` before releasing the lock so an exception never leaves `app.state.db` holding a stale SQLite write transaction!
  - All background loops in `rollup.py` (`check_heartbeats_once`, `rollup_1m_once`, `prune_old_data_once`) acquire `acquire_db_write_lock(db)` around DB mutations.

---

## 5. Native-CLI-First `driver="auto"`, GPU VRAM Heartbeat & Unified CLI

- **`driver="auto"` Default**:
  - Accepted in `SwarmDriver = Literal["auto", "cli", "paseo", "attach", "agy_ls"]` (default `"auto"`).
  - Hub & `matrix_swarmd.py` resolve `"auto"` to `"paseo"` ONLY when `paseo` is live/ready on that node (`paseo_ready=True`), and otherwise resolve seamlessly to native `"cli"` (`DirectCliWorkerDriver`: `claude`, `codex`, `agy` / `gemini`), requiring zero Paseo installation!
- **Lightweight `nvidia-smi` GPU VRAM Heartbeat in `matrix_swarmd.py`**:
  - Periodically (~15s) probes `nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw --format=csv,noheader,nounits` (if `nvidia-smi` exists on `PATH`; zero error if absent) along with lightweight CPU/RAM stats and posts to `/ingest/v1/metrics`, enabling `matrix-lease` `>= 1500 MiB` unleased-VRAM protection and Web GPU bars without any Rust agent.
- **Pooled MCP `coordinator_epoch` Fix in `matrix_swarm/sdk/matrix_swarm.py`**:
  - `SwarmMcpSession` stores `self._epochs_by_swarm: Dict[str, int]` keyed by `swarm_id`, and `_coord_epoch_kwargs(swarm_id=sid, for_author=...)` ONLY attaches an epoch cached for that exact `sid` (never leaking a stale epoch across pooled MCP stdio workers when switching swarms).
- **Unified CLI (`matrix_swarm/cli.py`)**:
  - `matrix-swarm up [--host 127.0.0.1] [--port 18770] [--data-dir ~/.matrix-swarm] [--auth-mode local|token|proxy] [--wire|--no-wire] [--no-open] [--headless-check]` (in an interactive TTY without `--no-wire`, prompts to wire local MCP clients; `--wire` enables non-interactive auto-wiring; `--no-wire` or non-TTY / `--headless-check` skips wiring safely; passes local node token to `matrix_swarmd` via `MATRIX_NODE_TOKEN` env rather than process `argv`)
  - `matrix-swarm demo [--hub http://127.0.0.1:18770] [--speed 1.0|--instant]` (seeds a rich 30-post anonymized 4-agent heterogeneous review swarm + inline diff + out-of-scope guard + quota failover at zero LLM token cost!)
  - `matrix-swarm wire [--hub ...] [--uninstall]` (idempotently wires/unwires Claude Code, Codex, Antigravity, Cursor `~/.cursor/mcp.json`, and Windsurf `~/.codeium/windsurf/mcp_config.json` with backups)
  - `matrix-swarm node join <ssh-target> --hub <url> [--node-id <id>]`
  - `matrix-swarm mcp ...` (delegates directly to zero-dep `matrix_swarm.sdk.matrix_swarm`)
  - `matrix-swarm lease ...` (delegates to `matrix_swarm.sdk.matrix_lease`)

---

## 6. Pure 3-Tab Web Cockpit (`web/`)

- **3 Primary Views (`ActiveView = 'swarm' | 'quotas' | 'nodes' | string`)**:
  1. **`Swarm`** (default landing view `/`): Full `SwarmView` with 3-tier SVG `SwarmTopologyGraph`, causal `SwarmSwimlaneTimeline`, 3-second `SwarmReadableStream`, `SwarmDiffDrawer`, `IdeOpenMenu` (`VS Code`, `Antigravity`, `Cursor`, `Windsurf`), and external session `join` modal.
  2. **`AI Quotas`**: `QuotaConsoleView` (multi-provider 5h/weekly remaining watermarks, reset countdowns, 4-role `hetero-review` allocation cards; stripped of private proxy/Colab cards).
  3. **`Nodes & GPU Leases`** (`NodesLeasesView.tsx`): Registered nodes, copyable `matrix-swarm node join` command, node token creation/rotation, live per-GPU VRAM bars (`FREE` / `LEASED` / `UNLEASED BUSY`), and active `matrix-lease` locks table with 1-click release.
- **Extension Slot**: `TopBar` accepts optional `extraNavTabs?: Array<{ id: string; label: string; badge?: React.ReactNode }>` so downstream deployments can mount custom tabs cleanly.
- **CSRF + Token Auth Client (`web/src/api/client.ts`)**:
  - Fetches `/api/v1/auth/session` on boot, stores `csrf_token`, attaches `X-Matrix-CSRF` automatically to all `POST`/`PUT`/`PATCH`/`DELETE` calls, and renders a clean Token Login modal when `auth_mode === 'token'` and `authenticated === false`.
