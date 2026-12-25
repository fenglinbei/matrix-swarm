---
name: matrix-swarm
description: >-
  Coordinate or join a cross-session, cross-model (Claude, Codex, Gemini) and cross-host
  Matrix Swarm ("工作群") via the shared #seq message board, quota-aware routing,
  reasoning-tier control, isolated Git worktrees, and matrix-lease GPU locks.
---

# Matrix Swarm Coordination Protocol

> **WORKER FAST-PATH (STOP READING HERE IF YOU ARE A SPAWNED `@worker`)**:
> If your prompt begins with `[Matrix Swarm swm_...] You are @<name>` or `Board wakeup for @<name>`, **stop reading this skill immediately**—your assignment and board context are already inlined in your prompt. Only call `read_board` if your prompt explicitly marks a partial/folded delta or when expanding a specific `#seq` (`seq:<N>, full:true`); execute/verify directly and report once via `post_message`. The orchestration rules below are for **Coordinators & interactive peer sessions**.

A Matrix Swarm coordinates heterogeneous coding agents and interactive peer sessions across local and remote nodes on one durable `#seq` message board backed by your Matrix Swarm Hub (default `http://127.0.0.1:18770`, overridable via `MATRIX_HUB_URL`).

## Four Core Tools

| Tool | Purpose |
| :--- | :--- |
| `swarm` | `init`, `join` (attach any external session to an existing workgroup; auto-takes-over `@coordinator` if original coordinator is offline >10m), `takeover` (explicitly promote current/external session to `@coordinator`), `workgroups` / `list`, `quotas`, `status` (compact `<4.5 KiB` default; pass `name` + `verbose:true` for full logs), `models`, `add` (supports `members:[...]` batch dispatch, `driver:"auto"` native CLI first, and warm-handle reuse), `wake`, `model`, `kill`, `title`, `channel`, `merge`, `compact` (advance `[epoch]` watermark for long loops) |
| `post_message` | Publish assignments, `[checkpoint]`s, `[epoch]` summaries, review findings, or `[done]` reports to the board |
| `read_board` | Incrementally read board posts since `#seq` (24 KiB byte-budget safe; pass `seq:<N>, full:true` to expand a folded long post) |
| `swarm_wait` | Sleep at **zero token cost** until an `@mention` doorbell wakes you |

## Joining an Existing Workgroup from Any New Session

Whenever the user in a separate session asks to **join a workgroup**:
1. Call `swarm{action:"join", query:"<project, keyword, or latest>", role:"verifier"}` (or pass explicit `swarm_id:"swm_..."`; optionally include `intro:"..."` to post your conclusions immediately).
2. Read the returned 1-call **`join_digest`** (`milestone_posts`, `recent_messages`, and active `members` roster). Your session is automatically assigned a distinct peer handle (e.g. `@codex-local`, `@claude-local`, `@agy-local`) so it never collides with `@coordinator`.
3. Collaborate via `post_message` (tagging `@coordinator` or specific `@member`s and citing `#seq`) and `read_board` / `swarm_wait`.

## Native-CLI-First Driver (`driver: "auto"`) & Heterogeneous Routing (`hetero-review`)

- **`driver: "auto"` (Default):** Automatically runs native installed CLIs (`claude`, `codex`, `agy`, `gemini`) with zero extra daemon setup, and upgrades seamlessly to Paseo ACP when a live Paseo daemon is ready on the target node.
- **Declarative Model Policy (`models.yaml`):** Supports standard public CLI models (`claude-opus-4*`, `claude-sonnet-4*`, `gpt-5*`, `o3*`, `gemini-2.5*`, `gemini-3*`, etc.) as well as frontier tiers (`claude-opus-5-6`, `claude-opus-5-5`, `gpt-6.3-astra`, `gemini-4-neon`, `gemini-4-carbon`, `gemini-helium`), configured via `MATRIX_MODELS_CONFIG` or `~/.matrix-swarm/models.yaml`.
- **Quota-Aware `hetero-review` Roles:**
  - **`author` / `sub-author`:** Independent Git worktree slices (`owned_paths`) on primary coding family.
  - **`verifier`:** Cross-model read-only code & contract review (`codex` / `claude` / `gemini` distinct from author).
  - **`visual-verifier`:** Cross-model read-only UI/DOM/CSS visual review.
  - **`researcher`:** Read-only codebase/architecture exploration.
- **Quota & Availability Inspection:** Call `swarm{action:"quotas"}` anytime to inspect unified multi-account remaining quotas, reset countdowns, and 4-role recommendations at zero LLM token cost.

## Mandatory Startup Assignment Briefing

Every time you initialize a swarm (`init` + initial `add` calls) or change the roster, begin your reply by presenting the returned `assignment_summary.markdown_table` (showing each `@member`, role, target node & driver, assigned model, remaining quota, and `owned_paths`) plus the `open_board` link (`${MATRIX_HUB_URL:-http://127.0.0.1:18770}/#swarm=<id>`).

## Prompt Cache Preservation & Operating Rules

1. **Lazy-spawn & warm-reuse verifiers:** Spawn `verifier` / `visual-verifier` only when the first `[checkpoint]` or `[done]` slice is ready. Across follow-up review rounds, **always `@mention` or `swarm{action:"wake", name:"verifier"}` the existing warm handle** (`95%+` Prompt Cache hit) instead of killing and cold-respawning `-r2`/`-r3` sessions.
2. **Batch dispatch & compact status:** Use `swarm{action:"add", members:[...]}` when launching multiple authors at once; rely on compact `swarm{action:"status"}` (`<4.5 KiB`) and pass `name:"<member>", verbose:true` only when inspecting a blocked worker's log tail.
3. **Disjoint vertical slices (`owned_paths`) & `matrix-lease`:** Declare disjoint relative `owned_paths` for every `author` / `sub-author`; bind exclusive GPUs via `resources` (e.g. `["gpu:local:0"]`).
4. **`@name` is a wakeup doorbell, never a CC; cite `#seq`, never copy-paste.**
5. **Land before `kill` & compact at `>=35` posts:** Merge verified slices via `swarm{action:"merge", name:"<author>"}` before retiring workers; whenever `compaction_recommended: true` (`>=35` uncompacted posts) or a phase finishes, call `swarm{action:"compact", summary:"..."}` to advance `compact_seq`.
