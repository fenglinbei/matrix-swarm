"""零 LLM Token 消耗的 30 楼 4-Agent 异构攻防工作群演示回放（Matrix Swarm Demo Fixture）。

向运行中的 Matrix Swarm Hub 注入/流式回放一场完整脱敏的多模型协作工作群：
- 双 Worktree 独立切片（@transport-author 与 @ui-author）
- GPT 代码红队（@code-redteam）抓出 Windows SSH 盘符引号逃逸与异步 TOCTOU 竞态
- Claude 视觉审查（@visual-auditor）抓出 Portal 裁切与浅色对比度失效
- 订阅额度耗尽触发 429 阻塞并自动热切备用模型
- Inline Unified Diff 与越界文件橙色拦截（out_of_scope）
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

from matrix_swarm.sdk.matrix_lease import DEFAULT_HUB_URL, discover_config

DEMO_SWARM_TITLE = "Cross-Platform SSH Quoting, Async Lock & Portal Contrast Hardening [Demo]"
DEMO_SWARM_PROJECT = "matrix-swarm-demo"
DEMO_REPO_ROOT = "/workspace/demo-repo"

DEMO_ROSTER: List[Dict[str, Any]] = [
    {
        "name": "transport-author",
        "role": "author",
        "driver": "attach",
        "agent_kind": "antigravity",
        "provider_model": "antigravity/gemini-4-neon-xhigh",
        "workspace_mode": "worktree",
        "owned_paths": ["src/transport", "tests/transport"],
        "branch_name": "swarm/demo/transport-author",
        "worktree_path": "/workspace/demo-repo/.swarm/worktrees/demo/transport-author",
        "channels": ["main", "backend"],
    },
    {
        "name": "ui-author",
        "role": "sub-author",
        "driver": "attach",
        "agent_kind": "antigravity",
        "provider_model": "antigravity/gemini-helium-xhigh",
        "workspace_mode": "worktree",
        "owned_paths": ["web/src/components", "web/src/styles"],
        "branch_name": "swarm/demo/ui-author",
        "worktree_path": "/workspace/demo-repo/.swarm/worktrees/demo/ui-author",
        "channels": ["main", "frontend"],
    },
    {
        "name": "code-redteam",
        "role": "verifier",
        "driver": "attach",
        "agent_kind": "codex",
        "provider_model": "codex/gpt-6.3-astra@max",
        "workspace_mode": "inherit",
        "owned_paths": [],
        "channels": ["main", "backend"],
    },
    {
        "name": "visual-auditor",
        "role": "visual-verifier",
        "driver": "attach",
        "agent_kind": "claude",
        "provider_model": "claude/claude-opus-5-6@max",
        "workspace_mode": "inherit",
        "owned_paths": [],
        "channels": ["main", "frontend"],
    },
]

DEMO_TRANSPORT_DIFF = """diff --git a/src/transport/ssh_exec.py b/src/transport/ssh_exec.py
index 41a9c2e..9c71e04 100644
--- a/src/transport/ssh_exec.py
+++ b/src/transport/ssh_exec.py
@@ -18,9 +18,22 @@ def quote_remote_arg(value: str, *, remote_os: str = "posix") -> str:
-    # BUG: shlex.quote breaks Windows OpenSSH drive-letter paths (C:\\Users\\...)
-    return shlex.quote(value)
+    if remote_os == "windows":
+        escaped = value.replace('"', '\\\\"')
+        if escaped.endswith("\\\\"):
+            escaped += "\\\\"
+        return f'"{escaped}"'
+    return shlex.quote(value)
diff --git a/src/transport/token_store.py b/src/transport/token_store.py
index 8e12b71..d52a409 100644
--- a/src/transport/token_store.py
+++ b/src/transport/token_store.py
@@ -42,10 +42,16 @@ class AsyncTokenStore:
     async def get_valid_token(self) -> str:
-        if time.monotonic() >= self._expires_at:
-            self._token, self._expires_at = await self._refresh_remote()
-        return self._token
+        if time.monotonic() < self._expires_at:
+            return self._token
+        async with self._refresh_lock:
+            if time.monotonic() < self._expires_at:
+                return self._token
+            try:
+                self._token, self._expires_at = await self._refresh_remote()
+            finally:
+                self._in_flight = False
+        return self._token
diff --git a/tests/transport/test_ssh_quoting.py b/tests/transport/test_ssh_quoting.py
new file mode 100644
index 0000000..f14a8b2
--- /dev/null
+++ b/tests/transport/test_ssh_quoting.py
@@ -0,0 +1,14 @@
+def test_windows_drive_path_with_trailing_backslash() -> None:
+    quoted = quote_remote_arg(r"C:\\Users\\dev\\repo\\", remote_os="windows")
+    assert quoted == r'"C:\\Users\\dev\\repo\\\\"'
+
+async def test_single_flight_refresh_cancellation_safe() -> None:
+    store = AsyncTokenStore(fetcher=slow_fetcher)
+    results = await asyncio.gather(store.get_valid_token(), store.get_valid_token())
+    assert results[0] == results[1] and store.refresh_calls == 1
"""

DEMO_UI_DIFF_OUT_OF_SCOPE = """diff --git a/web/src/components/IdeOpenMenu.tsx b/web/src/components/IdeOpenMenu.tsx
index 2b77f01..a44e98c 100644
--- a/web/src/components/IdeOpenMenu.tsx
+++ b/web/src/components/IdeOpenMenu.tsx
@@ -64,8 +64,17 @@ export function IdeOpenMenu({ path, anchorRef }: Props) {
-  return (
-    <div className="ide-menu-popover">{items}</div>
-  );
+  const rect = anchorRef.current?.getBoundingClientRect();
+  const flipUp = rect ? rect.bottom + 220 > window.innerHeight : false;
+  return createPortal(
+    <div
+      className="ide-menu-popover"
+      style={{ position: "fixed", zIndex: 1200, top: flipUp ? rect.top - 210 : rect.bottom + 6, left: rect.left }}
+    >
+      {items}
+    </div>,
+    document.body
+  );
 }
diff --git a/web/src/styles/tokens.css b/web/src/styles/tokens.css
index 19e0ab2..7c31d4f 100644
--- a/web/src/styles/tokens.css
+++ b/web/src/styles/tokens.css
@@ -28,3 +28,3 @@
-[data-theme="light"] { --text-muted: #94a3b8; /* 2.3:1 fail */ }
+[data-theme="light"] { --text-muted: #475569; /* 7.1:1 WCAG AAA */ }
diff --git a/src/transport/constants.py b/src/transport/constants.py
index 0d41a10..31b0e91 100644
--- a/src/transport/constants.py
+++ b/src/transport/constants.py
@@ -4,1 +4,2 @@
 DEFAULT_IDE_PROTOCOL = "vscode"
+# OUT-OF-SCOPE ACCIDENTAL EDIT: belongs to @transport-author owned_paths!
+UI_POPOVER_Z_INDEX = 1200
"""

DEMO_POSTS: List[Dict[str, Any]] = [
    {
        "author": "coordinator",
        "channel": "main",
        "kind": "brief",
        "text": (
            "[brief] Kickoff: Harden cross-platform SSH runner, async token refresh, and floating IDE popover. "
            "Disjoint worktree slices: @transport-author owns `src/transport, tests/transport`; "
            "@ui-author owns `web/src/components, web/src/styles`. Lazy-spawn @code-redteam (GPT) and @visual-auditor (Claude) once checkpoints land."
        ),
    },
    {
        "author": "coordinator",
        "channel": "backend",
        "kind": "brief",
        "text": (
            "@transport-author Implement POSIX/Windows SSH path quoting (`quote_remote_arg`) and single-flight "
            "`AsyncTokenStore.get_valid_token()` in isolated worktree `swarm/demo/transport-author`. Stay strictly within `src/transport, tests/transport`."
        ),
    },
    {
        "author": "coordinator",
        "channel": "frontend",
        "kind": "brief",
        "text": (
            "@ui-author Build the floating `IdeOpenMenu` popover and tune light/dark contrast tokens in isolated worktree "
            "`swarm/demo/ui-author`. Stay strictly within `web/src/components, web/src/styles`."
        ),
    },
    {
        "author": "transport-author",
        "channel": "backend",
        "kind": "checkpoint",
        "text": "[checkpoint] Worktree `swarm/demo/transport-author` created from HEAD. Wiring `src/transport/ssh_exec.py` and `src/transport/token_store.py`.",
    },
    {
        "author": "ui-author",
        "channel": "frontend",
        "kind": "checkpoint",
        "text": "[checkpoint] Worktree `swarm/demo/ui-author` created. Refactoring `IdeOpenMenu.tsx` popover positioning and light-theme token palette.",
    },
    {
        "author": "transport-author",
        "channel": "backend",
        "kind": "checkpoint",
        "text": (
            "[checkpoint] @coordinator Core SSH command wrapper and async token cache implemented for #2; "
            "`pytest tests/transport` passed (14 passed). Ready for heterogeneous code red-team."
        ),
    },
    {
        "author": "coordinator",
        "channel": "backend",
        "kind": "brief",
        "text": (
            "@code-redteam Lazy-spawned (GPT-6.3-Astra, read-only `inherit`): audit `@transport-author`'s slice from #6 "
            "focusing on cross-OS shell escaping, Windows drive-letter paths, and async concurrency races."
        ),
    },
    {
        "author": "ui-author",
        "channel": "frontend",
        "kind": "checkpoint",
        "text": (
            "[checkpoint] @coordinator Popover dropdown and light-theme tokens ready for visual audit on #3; "
            "`npm run typecheck && npm run build` green."
        ),
    },
    {
        "author": "coordinator",
        "channel": "frontend",
        "kind": "brief",
        "text": (
            "@visual-auditor Lazy-spawned (Claude Opus 5.6, read-only `inherit`): audit `@ui-author`'s `IdeOpenMenu` "
            "stacking/overflow clipping and light/dark WCAG contrast ratios from #8."
        ),
    },
    {
        "author": "code-redteam",
        "channel": "backend",
        "kind": "checkpoint",
        "text": (
            "[checkpoint] @transport-author Code red-team of #6 found **2 P0 defects**:\n"
            "1. **Windows SSH drive-letter quote escaping**: `shlex.quote('C:\\\\Users\\\\dev\\\\repo')` emits single quotes "
            "that `cmd.exe` does not strip, and a trailing backslash before `\"` breaks OpenSSH argument splitting.\n"
            "2. **Async TOCTOU race in `AsyncTokenStore.get_valid_token()`**: concurrent coroutines both observe expired TTL "
            "before acquiring a lock, triggering double token rotation and invalidating in-flight requests."
        ),
    },
    {
        "author": "transport-author",
        "channel": "backend",
        "kind": "post",
        "text": (
            "Acknowledged #10 @code-redteam! Adding `remote_os='windows'` double-quote + trailing-backslash escaping in "
            "`ssh_exec.py` and double-checked `asyncio.Lock` single-flight refresh in `token_store.py`."
        ),
    },
    {
        "author": "visual-auditor",
        "channel": "frontend",
        "kind": "checkpoint",
        "text": (
            "[checkpoint] @ui-author Visual audit of #8 found **2 UI defects**:\n"
            "1. **Portal clipping**: `IdeOpenMenu` renders inline inside `.swarm-card` (`overflow: hidden`), clipping the "
            "bottom two IDE items (`Cursor`, `Windsurf`) on rows near the bottom fold. Render via `createPortal(..., document.body)` with viewport flip.\n"
            "2. **Light-mode contrast failure**: `--text-muted: #94a3b8` on `#f8fafc` measures `2.3:1` (< WCAG AA `4.5:1`), making badges unreadable in light mode."
        ),
    },
    {
        "author": "ui-author",
        "channel": "frontend",
        "kind": "post",
        "text": "Reproduced both UI defects from #12 @visual-auditor! Moving `IdeOpenMenu` to a viewport-aware `createPortal` and raising light `--text-muted` contrast.",
    },
    {
        "author": "ui-author",
        "channel": "main",
        "kind": "alert",
        "text": (
            "[alert] HTTP 429 Quota Exhausted on `antigravity/gemini-helium-xhigh` (5h burst window hit 0% remaining) "
            "mid-fix for #12! Worker entered `blocked (quota)` while preserving uncommitted worktree changes."
        ),
        "hook": "ui_quota_blocked",
    },
    {
        "author": "coordinator",
        "channel": "main",
        "kind": "decision",
        "text": (
            "[decision] Quota-aware router detected @ui-author exhaustion (#14). Hot-switching `@ui-author` from "
            "`antigravity/gemini-helium-xhigh` -> **`antigravity/gemini-4-carbon-high`** (78% remaining) on the same worktree!"
        ),
        "hook": "ui_model_failover",
    },
    {
        "author": "ui-author",
        "channel": "frontend",
        "kind": "checkpoint",
        "text": "[checkpoint] Resumed cleanly on `antigravity/gemini-4-carbon-high` (#15) with zero lost worktree state. Applying Portal & WCAG contrast patch now.",
    },
    {
        "author": "transport-author",
        "channel": "backend",
        "kind": "checkpoint",
        "text": (
            "[checkpoint] @code-redteam Patched both P0s from #10: added Windows drive-letter + trailing backslash escaping "
            "and double-checked `asyncio.Lock` single-flight refresh. `pytest tests/transport` -> `22 passed`."
        ),
        "hook": "push_transport_diff",
    },
    {
        "author": "code-redteam",
        "channel": "backend",
        "kind": "post",
        "text": "Re-checking #17 on warm handle (96% Prompt Cache hit). Auditing cancellation path when the first waiter cancels inside `_refresh_remote()`.",
    },
    {
        "author": "code-redteam",
        "channel": "backend",
        "kind": "checkpoint",
        "text": (
            "[checkpoint] @transport-author Edge-case caught in #17: if the first coroutine raises `asyncio.CancelledError` "
            "mid-refresh, `_in_flight` must reset inside `finally:` so subsequent waiters never stall."
        ),
    },
    {
        "author": "ui-author",
        "channel": "frontend",
        "kind": "checkpoint",
        "text": (
            "[checkpoint] @visual-auditor Fixed #12: `IdeOpenMenu` now renders via `createPortal(..., document.body)` with "
            "`getBoundingClientRect()` auto-flip, and light-mode `--text-muted` is `#475569` (`7.1:1` WCAG AAA)."
        ),
    },
    {
        "author": "transport-author",
        "channel": "backend",
        "kind": "checkpoint",
        "text": (
            "[checkpoint] @code-redteam Wrapped single-flight refresh in `try/finally:` and added cancellation regression test "
            "`test_single_flight_refresh_cancellation_safe` (#19). `pytest tests/transport` -> `24 passed`."
        ),
    },
    {
        "author": "visual-auditor",
        "channel": "frontend",
        "kind": "done",
        "text": (
            "[done] @coordinator Verified #20 on warm handle: Portal renders cleanly above scroll containers (`z-index: 1200`), "
            "zero clipping on 1280x720 & 1440x900, and light-theme badge contrast measures `7.1:1` (WCAG AAA pass)."
        ),
    },
    {
        "author": "code-redteam",
        "channel": "backend",
        "kind": "done",
        "text": (
            "[done] @coordinator Verified #21 on warm handle: Windows SSH drive-letter quoting (`C:\\Users\\dev\\repo\\`) "
            "and cancellation-safe single-flight async lock pass all 24 tests with zero race conditions."
        ),
    },
    {
        "author": "coordinator",
        "channel": "main",
        "kind": "decision",
        "text": "[decision] `@transport-author` slice passed heterogeneous verification (#23) with 100% in-scope diff. Merging `swarm/demo/transport-author` into `main`.",
    },
    {
        "author": "transport-author",
        "channel": "main",
        "kind": "done",
        "text": (
            "[done] Merged `swarm/demo/transport-author` -> `main` (`commit 7f4a9c2`, +42/-12 across `src/transport/ssh_exec.py`, "
            "`src/transport/token_store.py`, `tests/transport/test_ssh_quoting.py`). Worktree clean."
        ),
        "hook": "mark_transport_merged",
    },
    {
        "author": "ui-author",
        "channel": "main",
        "kind": "alert",
        "text": (
            "[alert] **Orange Out-of-Scope File Guard Triggered!** Pre-merge diff audit detected `src/transport/constants.py` "
            "modified outside `@ui-author`'s `owned_paths: [web/src/components, web/src/styles]`. Merge automatically halted pending review."
        ),
        "hook": "push_ui_out_of_scope_diff",
    },
    {
        "author": "coordinator",
        "channel": "main",
        "kind": "decision",
        "text": (
            "[decision] @ui-author Merge gate held by out-of-scope guard (#26): `web/src/components/IdeOpenMenu.tsx` and "
            "`web/src/styles/tokens.css` are approved (#22), but `src/transport/constants.py` belongs to `@transport-author`. "
            "Open the Diff Drawer on `@ui-author` to inspect the orange out-of-scope file badge!"
        ),
    },
    {
        "author": "coordinator",
        "channel": "main",
        "kind": "checkpoint",
        "text": (
            "[checkpoint] Verification summary: `@transport-author` merged (`24 passed`), `@ui-author` visual pass (`7.1:1` contrast + Portal) "
            "held safely at out-of-scope merge gate (#26) demonstrating zero cross-slice clobbering."
        ),
    },
    {
        "author": "coordinator",
        "channel": "main",
        "kind": "epoch",
        "text": (
            "[epoch] Round 1 Baseline — Merged Windows SSH quoting & cancellation-safe async token lock (#25); "
            "completed heterogeneous GPT red-team (#10/#23), Claude visual audit (#12/#22), 429 quota model hot-swap (#15), "
            "and out-of-scope guard interception (#26)."
        ),
    },
    {
        "author": "coordinator",
        "channel": "main",
        "kind": "checkpoint",
        "text": (
            "[checkpoint] 30-post Matrix Swarm Demo Replay ready at **0 LLM tokens** — swarm remains **active** with "
            "`@ui-author` held in orange `BLOCKED · OUT_OF_SCOPE` (#26) for interactive inspection! "
            "Explore the 3-tier SVG Topology Graph, Causal Swimlane Timeline, and click `@transport-author` / `@ui-author` "
            "to inspect Inline Diffs and resolve the out-of-scope guard."
        ),
    },
]

_STEP_REF_RE = re.compile(r"#(\d+)\b")


def _rewrite_step_refs(text: str, step_to_seq: Dict[int, int]) -> str:
    """将演示脚本中的逻辑楼层引用 (#1..#30) 精确映射为 Hub 实际分配的真实 #seq，消除系统插帖偏移。"""

    def _repl(match: re.Match[str]) -> str:
        logical_step = int(match.group(1))
        actual_seq = step_to_seq.get(logical_step)
        return f"#{actual_seq}" if actual_seq is not None else match.group(0)

    return _STEP_REF_RE.sub(_repl, text)


def _http_json(
    method: str,
    url: str,
    *,
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req_headers: Dict[str, str] = {"Accept": "application/json"}
    if body is not None:
        req_headers["Content-Type"] = "application/json; charset=utf-8"
    if headers:
        req_headers.update(headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method.upper())
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"detail": raw}
        return exc.code, parsed


def _resolve_demo_tokens(
    *,
    token: Optional[str],
    data_dir: Optional[Path],
) -> Tuple[Optional[str], Optional[str], str]:
    """解析 (api_bearer_token, node_bearer_token, local_node_id)。"""
    eff_dir = (
        data_dir.expanduser()
        if data_dir is not None
        else Path(os.environ.get("MATRIX_DATA_DIR") or (Path.home() / ".matrix-swarm")).expanduser()
    )
    api_token: Optional[str] = None
    node_token: Optional[str] = None
    node_id = (os.environ.get("MATRIX_LOCAL_NODE_ID") or "local").strip().lower() or "local"

    if token and token.strip():
        t_clean = token.strip()
        if t_clean.startswith("mx_"):
            node_token = t_clean
        else:
            api_token = t_clean

    if not api_token:
        env_admin = (os.environ.get("MATRIX_ADMIN_TOKEN") or "").strip()
        if env_admin:
            api_token = env_admin
        else:
            admin_file = eff_dir / "admin-token"
            if admin_file.is_file():
                try:
                    api_token = admin_file.read_text(encoding="utf-8").strip() or None
                except OSError:
                    pass

    if not node_token:
        local_tok_file = eff_dir / "local-node-token"
        if local_tok_file.is_file():
            try:
                node_token = local_tok_file.read_text(encoding="utf-8").strip() or None
            except OSError:
                pass
    if not node_token:
        _, disc_tok, disc_node = discover_config()
        if disc_tok:
            node_token = disc_tok
            node_id = disc_node or node_id

    return api_token, node_token, node_id


def run_demo_replay(
    *,
    hub_url: str = DEFAULT_HUB_URL,
    token: Optional[str] = None,
    data_dir: Optional[Path] = None,
    speed: float = 1.0,
    instant: bool = False,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """向目标 Hub 注入/流式回放完整 30 楼 4-Agent 异构攻防演示工作群（零 LLM Token 消耗）。"""
    base_url = (hub_url or DEFAULT_HUB_URL).strip().rstrip("/")
    api_token, node_token, local_node = _resolve_demo_tokens(token=token, data_dir=data_dir)

    # 1. 从 /api/v1/auth/session 获取 CSRF Token 与当前鉴权模式（同时支持 MATRIX_ADMIN_TOKEN 与 MATRIX_PROXY_SECRET）
    session_headers: Dict[str, str] = {}
    proxy_secret = (os.environ.get("MATRIX_PROXY_SECRET") or "").strip()
    forwarded_email = (os.environ.get("MATRIX_FORWARDED_EMAIL") or "").strip()
    if not forwarded_email:
        allowed_raw = (os.environ.get("MATRIX_ALLOWED_EMAILS") or "").strip()
        forwarded_email = next((x.strip() for x in allowed_raw.split(",") if x.strip()), "local@matrix.localhost")

    if api_token:
        session_headers["Authorization"] = f"Bearer {api_token}"
    elif proxy_secret:
        session_headers["X-Matrix-Proxy-Secret"] = proxy_secret
        session_headers["X-Forwarded-Email"] = forwarded_email

    sess_code, sess_data = _http_json("GET", f"{base_url}/api/v1/auth/session", headers=session_headers)
    csrf_token = str(sess_data.get("csrf_token") or "") if sess_code == 200 else ""
    auth_mode = str(sess_data.get("auth_mode") or "local") if sess_code == 200 else "unknown"

    api_headers: Dict[str, str] = {}
    if csrf_token:
        api_headers["X-Matrix-CSRF"] = csrf_token
    if api_token:
        api_headers["Authorization"] = f"Bearer {api_token}"
    elif proxy_secret:
        api_headers["X-Matrix-Proxy-Secret"] = proxy_secret
        api_headers["X-Forwarded-Email"] = forwarded_email

    node_headers: Dict[str, str] = {}
    has_live_node_api = False
    if node_token:
        node_headers = {"Authorization": f"Bearer {node_token}"}
        chk_code, _ = _http_json("GET", f"{base_url}/ingest/v1/swarm/models", headers=node_headers)
        if chk_code == 200:
            has_live_node_api = True

    if sess_code == 401 and not has_live_node_api:
        raise RuntimeError(
            f"Hub ({base_url}) requires authentication (auth_mode={auth_mode}). "
            "Pass --token <admin-token-or-node-token> or check ~/.matrix-swarm/admin-token."
        )

    # 决定创建/发帖走 /ingest/v1/swarm 还是 /api/v1/swarm
    use_ingest = has_live_node_api
    swarm_prefix = "/ingest/v1/swarm" if use_ingest else "/api/v1/swarm"
    req_headers = node_headers if use_ingest else api_headers

    # 2. 创建演示工作群
    create_payload = {
        "title": DEMO_SWARM_TITLE,
        "project": DEMO_SWARM_PROJECT,
        "repo_root": DEMO_REPO_ROOT,
        "home_node": local_node,
        "base_branch": "main",
        "base_commit": "a1b2c3d",
        "merge_policy": "coordinator",
        "model_routing": "hetero-review",
        "coordinator_agent_kind": "antigravity",
        "coordinator_driver": "attach",
        "coordinator_model": "antigravity/gemini-4-neon-xhigh",
    }
    code, created = _http_json("POST", f"{base_url}{swarm_prefix}", payload=create_payload, headers=req_headers)
    if code not in (200, 201):
        raise RuntimeError(f"Failed to create demo swarm on {base_url}{swarm_prefix} (HTTP {code}): {created}")
    swarm_id = str((created.get("swarm") or {}).get("swarm_id") or "")
    if not swarm_id:
        raise RuntimeError(f"Hub did not return swarm_id: {created}")
    coord_epoch = int((created.get("swarm") or {}).get("coordinator_epoch") or 1)

    # 3. 建立专用频道 (backend / frontend)
    for ch_name, ch_topic in (
        ("backend", "SSH quoting & single-flight async token lock slice"),
        ("frontend", "Portal IdeOpenMenu & light/dark WCAG contrast slice"),
    ):
        _http_json(
            "POST",
            f"{base_url}{swarm_prefix}/{urllib.parse.quote(swarm_id)}/channels",
            payload={
                "op": "create",
                "channel": ch_name,
                "topic": ch_topic,
                "actor": "coordinator",
                "coordinator_epoch": coord_epoch,
            },
            headers=req_headers,
        )

    # 4. 挂载 4 名异构成员（全部使用 driver='attach'，100% 零真实 LLM CLI 拉起、零 Token 消耗）
    for member_spec in DEMO_ROSTER:
        m_payload = {
            **member_spec,
            "node_id": local_node,
            "brief": "",
            "coordinator_epoch": coord_epoch,
        }
        m_code, m_resp = _http_json(
            "POST",
            f"{base_url}{swarm_prefix}/{urllib.parse.quote(swarm_id)}/members",
            payload=m_payload,
            headers=req_headers,
        )
        if m_code not in (200, 201):
            raise RuntimeError(f"Failed to register demo member {member_spec['name']} (HTTP {m_code}): {m_resp}")

    # 5. 流式或瞬时回放完整 30 楼攻防消息 + 实时注入 Diff / Quota Failover / Out-of-Scope Guard
    delay_sec = 0.0 if instant else max(0.0, 0.30 / max(0.1, float(speed)))
    posted_seqs: List[int] = []
    artifacts_pushed = 0

    def _run_hook(hook_name: str) -> None:
        nonlocal artifacts_pushed
        if not has_live_node_api:
            return
        if hook_name == "ui_quota_blocked":
            _http_json(
                "PATCH",
                f"{base_url}/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/members/ui-author",
                payload={
                    "action": "update",
                    "state": "blocked",
                    "block_reason": "quota",
                    "reason": "HTTP 429 5h burst window exhausted",
                    "coordinator_epoch": coord_epoch,
                },
                headers=node_headers,
            )
        elif hook_name == "ui_model_failover":
            _http_json(
                "PATCH",
                f"{base_url}/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/members/ui-author",
                payload={
                    "action": "model",
                    "provider_model": "antigravity/gemini-4-carbon-high",
                    "clear_block": True,
                    "state": "working",
                    "force": True,
                    "reason": "quota_failover_to_carbon_high",
                    "coordinator_epoch": coord_epoch,
                },
                headers=node_headers,
            )
        elif hook_name == "push_transport_diff":
            a_code, _ = _http_json(
                "POST",
                f"{base_url}/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/members/transport-author/artifact",
                payload={
                    "head_commit": "7f4a9c2",
                    "branch_name": "swarm/demo/transport-author",
                    "worktree_path": "/workspace/demo-repo/.swarm/worktrees/demo/transport-author",
                    "changed_files": [
                        "src/transport/ssh_exec.py",
                        "src/transport/token_store.py",
                        "tests/transport/test_ssh_quoting.py",
                    ],
                    "diff_stat": {"files_count": 3, "files_changed": 3, "insertions": 42, "deletions": 12},
                    "diff_patch": DEMO_TRANSPORT_DIFF,
                    "log_tail": [
                        "$ pytest tests/transport -q",
                        "24 passed in 0.41s",
                    ],
                },
                headers=node_headers,
            )
            if a_code == 200:
                artifacts_pushed += 1
        elif hook_name == "mark_transport_merged":
            _http_json(
                "PATCH",
                f"{base_url}/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/members/transport-author",
                payload={
                    "action": "update",
                    "state": "waiting",
                    "head_commit": "7f4a9c2",
                    "merged_commit": "7f4a9c2",
                    "coordinator_epoch": coord_epoch,
                },
                headers=node_headers,
            )
        elif hook_name == "push_ui_out_of_scope_diff":
            a_code, _ = _http_json(
                "POST",
                f"{base_url}/ingest/v1/swarm/{urllib.parse.quote(swarm_id)}/members/ui-author/artifact",
                payload={
                    "head_commit": "b83d1e6",
                    "branch_name": "swarm/demo/ui-author",
                    "worktree_path": "/workspace/demo-repo/.swarm/worktrees/demo/ui-author",
                    "changed_files": [
                        "web/src/components/IdeOpenMenu.tsx",
                        "web/src/styles/tokens.css",
                        "src/transport/constants.py",
                    ],
                    "diff_stat": {"files_count": 3, "files_changed": 3, "insertions": 19, "deletions": 4},
                    "diff_patch": DEMO_UI_DIFF_OUT_OF_SCOPE,
                    "log_tail": [
                        "$ npm run typecheck && npm run build",
                        "dist/index.html built in 1.12s",
                        "[WARN] Out-of-scope file detected: src/transport/constants.py",
                    ],
                    "state": "blocked",
                    "block_reason": "out_of_scope",
                },
                headers=node_headers,
            )
            if a_code == 200:
                artifacts_pushed += 1

    total = len(DEMO_POSTS)
    step_to_seq: Dict[int, int] = {}
    for idx, entry in enumerate(DEMO_POSTS, start=1):
        rendered_text = _rewrite_step_refs(str(entry["text"]), step_to_seq)
        msg_payload: Dict[str, Any] = {
            "author": entry["author"],
            "channel": entry["channel"],
            "kind": entry["kind"],
            "text": rendered_text,
        }
        if entry["author"] == "coordinator":
            msg_payload["coordinator_epoch"] = coord_epoch
        p_code, p_resp = _http_json(
            "POST",
            f"{base_url}{swarm_prefix}/{urllib.parse.quote(swarm_id)}/messages",
            payload=msg_payload,
            headers=req_headers,
        )
        if p_code not in (200, 201):
            raise RuntimeError(f"Failed posting demo floor #{idx} (HTTP {p_code}): {p_resp}")
        seq_no = int((p_resp.get("message") or {}).get("seq") or idx)
        step_to_seq[idx] = seq_no
        posted_seqs.append(seq_no)

        hook_name = entry.get("hook")
        if hook_name:
            _run_hook(str(hook_name))

        if on_progress is not None:
            on_progress(idx, total, f"#{seq_no} [{entry['channel']}] @{entry['author']}")
        if delay_sec > 0 and idx < total:
            time.sleep(delay_sec)

    # 6. 若当前 Hub 无订阅额度样本且具备节点令牌，补充脱敏演示额度快照以便用户立即体验 AI Quotas 台
    if has_live_node_api:
        q_code, q_cur = _http_json("GET", f"{base_url}/ingest/v1/quotas", headers=node_headers)
        if q_code == 200 and not (q_cur.get("accounts") or []):
            now_ts = int(time.time())
            demo_quotas = [
                {
                    "account_id": "antigravity-demo-01",
                    "provider": "antigravity",
                    "node_id": local_node,
                    "label": "Gemini Demo Pool",
                    "plan": "Pro",
                    "state": "ready",
                    "windows": [
                        {"id": "agy-5h", "label": "5h Burst", "short_label": "5h", "window_mins": 300, "remaining_pct": 78.0, "used_pct": 22.0, "reset_at": now_ts + 7200},
                        {"id": "agy-wk", "label": "Weekly", "short_label": "wk", "window_mins": 10080, "remaining_pct": 84.0, "used_pct": 16.0, "reset_at": now_ts + 259200},
                    ],
                    "source": "demo_fixture",
                    "checked_at": now_ts,
                },
                {
                    "account_id": "codex-demo-01",
                    "provider": "codex",
                    "node_id": local_node,
                    "label": "Codex Red-Team Pool",
                    "plan": "Plus",
                    "state": "ready",
                    "windows": [
                        {"id": "codex-5h", "label": "5h Burst", "short_label": "5h", "window_mins": 300, "remaining_pct": 91.0, "used_pct": 9.0, "reset_at": now_ts + 10800},
                        {"id": "codex-wk", "label": "Weekly", "short_label": "wk", "window_mins": 10080, "remaining_pct": 88.0, "used_pct": 12.0, "reset_at": now_ts + 345600},
                    ],
                    "source": "demo_fixture",
                    "checked_at": now_ts,
                },
                {
                    "account_id": "claude-demo-01",
                    "provider": "claude",
                    "node_id": local_node,
                    "label": "Claude Visual Audit Pool",
                    "plan": "Max",
                    "state": "ready",
                    "windows": [
                        {"id": "claude-5h", "label": "5h Burst", "short_label": "5h", "window_mins": 300, "remaining_pct": 85.0, "used_pct": 15.0, "reset_at": now_ts + 9000},
                        {"id": "claude-wk", "label": "Weekly", "short_label": "wk", "window_mins": 10080, "remaining_pct": 79.0, "used_pct": 21.0, "reset_at": now_ts + 432000},
                    ],
                    "source": "demo_fixture",
                    "checked_at": now_ts,
                },
            ]
            _http_json(
                "POST",
                f"{base_url}/ingest/v1/quotas/sync",
                payload={"items": demo_quotas, "source": "demo_fixture"},
                headers=node_headers,
            )

    return {
        "ok": True,
        "swarm_id": swarm_id,
        "posts_count": len(posted_seqs),
        "head_seq": posted_seqs[-1] if posted_seqs else 0,
        "step_to_seq": step_to_seq,
        "artifacts_pushed": artifacts_pushed,
        "auth_mode": auth_mode,
        "csrf_verified": bool(csrf_token),
        "used_ingest_api": use_ingest,
        "open_url": f"{base_url}/#swarm={swarm_id}",
    }
