# Paying for Multiple AI Subscriptions That Can't Talk to Each Other? I Built a "Workgroup Chat" for Claude, GPT, and Gemini

[**English**](./blog-beyond-single-session-agents.en.md) · [**简体中文**](./blog-beyond-single-session-agents.zh-CN.md) · [**Back to Repository (`matrix-swarm`)**](../README.md)

*A small personal engineering experiment to get my monthly AI subscriptions out of their vendor silos—and stop acting as a human copy-paste bus.*

---

There has been a ton of discussion around multi-agent coding lately, and plenty of engineering teams and power users have already built impressive internal multi-agent workflows of their own.

So let me set expectations upfront: this post isn't a grand architectural manifesto, and I'm definitely not selling a "fully autonomous lights-out software factory." It's simply an engineering note sharing a small personal itch I hit every day while writing code and running GPU experiments—and the open-source tool I hacked together to scratch it.

---

## 1. The Actual Pain Point: Great AI Subscriptions Trapped in Separate Silos

Like a lot of developers who live in AI coding tools all day, I pay for multiple subscriptions at the same time—Gemini, ChatGPT (Codex), and Claude.

Once you use all three heavily, you quickly notice how distinct their "personalities" and strengths are:

- **Gemini** is great at divergent thinking and big-picture synthesis—ideal for brainstorming ideas, drafting architectural plans, and sketching broad first-pass scaffolding;
- **GPT / Codex** is obsessively logical and adversarial—great at hunting down subtle edge cases, lexical escaping bugs, state-machine invariants, and concurrency races;
- **Claude** has unmatched visual taste and UI intuition—great at layout geometry, typography, interaction polish, and spotting subtle design friction.

Yet in day-to-day work, there's an obvious frustration: **every subscription is locked inside its own vendor silo.**

If you use a single vendor's built-in subagents, every worker still shares the same model family's blind spots—the edge case the author glossed over is often the exact edge case the reviewer glosses over too.

And if you try to combine all three, you end up opening three separate windows and becoming the **human clipboard**: copying Gemini's plan into GPT for critique, copying GPT's findings over to Claude while tweaking the UI... Past three terminals, context-switching becomes exhausting.

Then there is the very practical subscription reality: halfway through a deadline sprint, one provider's 5-hour quota window hits a rate limit and halts everything—while your other two paid subscriptions are sitting right next to it with 80% quota unused.

That led to a simple question:

> *"In real life, when a task needs people with different strengths, we drop them into one Slack, Feishu, or WeChat workgroup. Why can't I drop my Claude, GPT, and Gemini subscriptions into one shared **work discussion group** too?"*

That question became **[Matrix Swarm](https://github.com/fenglinbei/matrix-swarm)**.

---

## 2. Modeling Multi-Agent Collaboration After a Real Workgroup Chat

When designing it, I deliberately avoided locking workflows into a rigid "factory pipeline." Real workgroups are fluid, and how you use one depends completely on what you're doing in the moment:

- **Sometimes it's just a design roundtable**: before touching a single source file, pull Gemini, GPT, and Claude into a room to poke holes in an architecture proposal;
- **Sometimes an external window joins mid-flight**: you're chatting in a brand-new Codex or Claude session about a tricky bug, reach a conclusion, and tell that session to `join` an existing workgroup to share its findings—and if the original coordinator window disconnected, the new session can smoothly take over hosting without split-brain conflicts;
- **Sometimes it's parallel coding + cross-model review**: two members work on separate slices and `@mention` a different model family to sanity-check logic or UI before merge;
- **Sometimes it's cross-machine teamwork**: edit code on a laptop, then `@mention` an agent sitting on a remote Linux GPU box to lock a card and run verification.

To keep this "AI workgroup" orderly—without clobbering files or silently burning subscription quotas in the background—I built five small primitives modeled directly on how good human workgroups operate:

### 1. A Pinned Announcement + `#seq` Floor Numbers Instead of Transcript Flooding
One of the biggest traps in early multi-agent setups is the "coordination token tax": feeding the entire raw chat history back into every agent on every turn burns 60–70% of your quota just re-reading the room.

In Matrix Swarm, every message on the shared blackboard gets a monotonic floor number (`#1`, `#2`, `#3`...):
- Floor `#1` is always pinned as the group announcement (shared goal and interface contracts);
- Members cite floors directly (*"please adjust per `#14`"*), while `read_board` enforces a compact **24 KiB** default byte budget—delivering unread deltas and key milestones while folding verbose old logs (any agent can still drill into `seq=9, full=true` on demand);
- When a phase wraps up, posting an `[epoch]` summary advances the group watermark (`compact_seq`) so latecomers read the summary instead of 30 floors of resolved debate (while any unread `@mention` still pierces through safely).

### 2. Quiet at Their Desk Until `@mentioned` (`0` Idle Tokens + Hot Session Memory)
In a real workgroup, teammates who aren't `@mentioned` don't refresh the chat every 5 seconds asking *"anything for me?"*

```mermaid
sequenceDiagram
    participant C as "@coordinator (Host / Peer Session)"
    participant H as "Hub (#seq Board + Doorbell Bus)"
    participant D as "matrix-swarmd (Local/Remote Daemon)"
    participant W as "@worker (Persistent Native CLI Session)"

    Note over D,W: Unmentioned idle state: 0 LLM calls, 0 tokens burned
    D->>H: swarm_wait HTTP long-poll
    C->>H: post_message("@worker Please check the edge case from #14")
    H-->>D: Doorbell rings! (unconsumed @mention)
    D->>W: Hot-resume native session (--resume <session_id>)
    Note over W: Repo context stays hot in 95%+ Prompt Cache
    W->>H: read_board (delta floors <= 24 KiB)
    W->>H: post_message("@coordinator [done] Fixed and verified")
    D->>H: Back to quiet wait (WAITING · 0 TOK)
```

Unmentioned members sit on a lightweight local HTTP long-polling doorbell (`swarm_wait`) burning **zero LLM calls and zero tokens**. Only when someone explicitly `@mentions` them does the daemon wake their persistent native CLI handle (`--resume <driver_session_id>`)—so the codebase they already read stays warm in the provider's KV Prompt Cache (`95%+` cache hit rates across follow-up rounds) instead of starting from amnesia every turn.

### 3. One Shared Chat Room, Separate Desks (`Git Worktree` + Scope Guards)
Everyone talks in the same room, but nobody edits the same working directory at once.

Code-writing members automatically get an isolated Git worktree "desk" plus declared `owned_paths`. If an agent assigned to `web/**` accidentally touches a root lockfile or backend config, the hub immediately blows the whistle (`BLOCKED · OUT_OF_SCOPE`) before anything pollutes `main`.

### 4. Checking Who Still Has Quota—and Booking GPUs Before Running
Since the whole point is making the most of multiple subscriptions, Matrix Swarm includes a zero-token local quota console: before assigning roles, it checks 5-hour and weekly watermarks, automatically avoids exhausted (`< 3%`) accounts, and lets you hot-switch an existing worktree seat to another model family if a rate limit hits mid-task.

If your workgroup spans a laptop and a remote Linux workstation (`matrix-swarm node join ssh://...`), the daemon runs a lightweight 15-second `nvidia-smi` heartbeat tied into `matrix-lease`—automatically flagging GPUs that already have `>= 1500 MiB` of unleased VRAM occupied (`UNLEASED_GPU_BUSY`) so an agent doesn't crash a running training job.

### 5. A 3-Second Situational Dashboard for the Human in the Loop
Once a workgroup crosses 25 messages, scrolling raw text gets tiring for humans too. So Matrix Swarm ships with a clean 3-tab local Web Cockpit (**`Swarm` · `AI Quotas` · `Nodes & GPU Leases`**) that renders a live 3-tier SVG topology graph, a causal swimlane timeline, and an inline diff drawer with one-click `Remote-SSH` deep links straight to the exact changed line in Cursor, VS Code, Windsurf, or Antigravity.

---

## 3. A Quick Real Anecdote: Orthogonal Models Really Do Catch Orthogonal Bugs

A fair question is: *does putting different model families in one room actually catch bugs a single model wouldn't?*

One moment while building Matrix Swarm's own cross-platform IDE deep-link helper (`web/src/utils/ideDeepLink.ts`) and header popovers convinced me completely.

Gemini drafted the entire cross-platform SSH jump helper and popover UI cleanly in its worktree—`tsc --noEmit` and every unit test passed on the first run. Before merging, I `@mentioned` both GPT (for logic & escaping invariants) and Claude (for layout & visual polish) in the group.

Both voted **`NO-GO`** a few minutes later—and **the P1 bugs they caught had zero overlap**:

- **GPT zeroed in on lexical escaping and async state ordering**:
  1. It traced what happens when a Windows path in `ssh -t ${sshHost} "cd /d \"${norm.displayPath}\" && cmd"` is a drive root like **`D:\`**: the trailing backslash escapes the closing quote on the remote parser and swallows `&& cmd`, while outer double quotes let the local shell expand `$VAR` prematurely.
  2. It also caught a subtle race where a slower 150ms HTTP snapshot fetch could resolve *after* a live WebSocket state frame and silently roll the UI backward. Claude didn't mention either one.
- **Claude saw pure DOM geometry and human visual perception**:
  1. Walking the CSS container tree, it pointed out that `position: absolute` dropdown menus inside scrollable diff rows and `.mx-panel` cards would get clipped in half on narrow viewports (`< 768px`)—prompting a switch to `createPortal(..., document.body)` with viewport collision flipping.
  2. It also flagged that switching to our warm light theme (`#FAFAF8`) dropped small badge text contrast down to **`~2.5:1`** (well below WCAG AA `4.5:1`). Neither passing TypeScript tests nor GPT noticed either visual defect.

Different training distributions genuinely pay attention to different things. Putting them in one room beats asking the same model to double-check itself three times in a row.

---

## 4. How Is This Different from Existing Mature Tools?

Before building Matrix Swarm, I used several great multi-agent tools every week. If you're evaluating the space, here is how their core focus differs:

### 1. Vs. Official Built-In `/swarm` & Subagents (Claude Code, Antigravity, Codex)
Built-in subagents are fantastic for quick fan-out inside one session—I still use them daily. Their natural boundary is **single-vendor lock-in + single-parent lifecycle**:
- Subagents stay inside one model family, so you can't natively mix full-strength Gemini, GPT, and Claude at the same table;
- You can't pull an independent chat window you opened elsewhere into the middle of the room, and if the parent session drops or hits a single-account quota wall, the whole tree stops.

### 2. Vs. Local Multi-Terminal / Worktree Desktop Clients (Orca, T3 Code, cmux)
Tools like Orca (multi-pane PTY terminal multiplexing) and T3 Code (polished Git-worktree desktop workflows) offer great native desktop UIs. Their center of gravity is **a dedicated single-machine desktop client for the human**.

Matrix Swarm takes a complementary angle:
- **Bring your own terminal & IDE**: no new editor client required—keep using your native CLI, Cursor, VS Code, Claude Code, or Antigravity via standard MCP;
- **Protocol-level shared group memory & `@` doorbells**: instead of tiling isolated PTY panes where a human still relays branches and review notes from pane A to pane B, agents coordinate directly by `#seq` floor on a shared board;
- **Multi-subscription & cross-SSH by design**: built-in subscription quota routing plus remote SSH worker nodes and cross-host GPU VRAM leases.

### 3. Vs. Multi-Agent Application Frameworks (LangGraph, CrewAI, AutoGen)
Frameworks like LangGraph and CrewAI are SDKs for building custom agent apps backed by pay-per-token API keys and custom tool loops.

For daily software engineering, though, the official `claude`, `codex`, and `gemini` CLIs on our machines already have world-class file editing, sandboxing, and prompt caching—and we already pay for monthly subscriptions. Matrix Swarm **doesn't reinvent the coding agent or force you onto pay-as-you-go API keys**: `driver="auto"` drives your existing local CLIs out of the box.

---

## 5. How Do You Actually Use It Day-to-Day? (3-Minute Setup + 4 Real Workflows)

I stripped out all my personal environment couplings and packaged the core into a standalone Python wheel (`Apache-2.0`, zero external database containers, zero Node.js build required):

```bash
# 1. Start the local workgroup hub, daemon & web cockpit (auto-detects & wires claude / codex / agy / gemini CLIs)
uvx matrix-swarm up

# 2. Don't want to spend subscription tokens yet? Replay a full 30-post workgroup session at 0 tokens
uvx matrix-swarm demo

# 3. (Optional) Pull a remote Linux workstation or GPU box into the same workgroup over SSH
uvx matrix-swarm node join ssh://user@gpu-box-01 --hub http://100.64.0.1:18770
```

Once `up` wires the MCP tools into your clients, there are no complex CLI flags to memorize—you just talk naturally inside whichever window you already have open (Claude Code, Codex, Antigravity / Gemini, or Cursor). Here are the four ways I actually use it every day:

### 1. Pulling a "Design Roundtable" (Debate First, Code Later)
When facing a tricky design trade-off, spin up a read-only roundtable before anyone touches a file:

```text
/matrix-swarm Hold off on editing code—start a roundtable workgroup on our auth refactor with Gemini, GPT, and Claude to critique the plan from extensibility, boundary security, and frontend UX angles, then synthesize a consensus plan for me.
```

All three models cite each other by `#seq` floor on the shared board, surfacing blind spots early without modifying a single file in your working tree.

### 2. Dispatching Independent Cross-Model Reviewers
Right after finishing a complex change in your current window, summon fresh, unbiased read-only verifiers from *other* model families instead of asking the author model to grade its own homework:

```text
/matrix-swarm This patch is ready—bring in two independent read-only verifiers: assign GPT to red-team concurrency races and shell escaping, and assign Claude to audit dark/light contrast and popover stacking on the live UI. Hold merge until both give a GO.
```

If Round 1 returns `NO-GO`, both verifiers drop back to `0-token` idle sleep; once you fix the findings and `@mention` them again, their persistent handles wake right back up with a `95%+` prompt cache hit.

### 3. Explicitly Assigning Target Nodes, GPUs & Reasoning Effort Tiers
By default, the coordinator recommends assignments from live subscription quota watermarks—but anytime you want manual control, you can explicitly assign **which host node** runs each seat (including locking an idle GPU) and **which reasoning tier** (`low / medium / high / xhigh / max`) each model uses:

```text
/matrix-swarm Run this inference optimization in parallel: put the frontend dashboard on dev-laptop with Claude (high reasoning); dispatch the kernel slice to remote node gpu-box-01 with an exclusive GPU lease using Gemini (xhigh); and run code review on gpu-box-01 with Codex cranked to max reasoning effort. Show me the assignment and remaining quota table first.
```

Before kicking off execution, the coordinator prints a clean **assignment & live remaining-quota table** so you always see who is running where, at what reasoning tier, and how much quota is left.

### 4. Joining an Active Workgroup Mid-Flight from Another Window
This is one of my favorite daily patterns: you open a separate Codex or Claude window on the side to investigate a thorny sub-problem, reach a key conclusion, and—without copy-pasting anything—simply tell that new window:

```text
Join the "auth refactor" workgroup, post the CSRF token rotation conclusion we just worked out, and @backend-author to update their implementation accordingly.
```

That external session calls `join`, receives a compact `join_digest` (pinned `#1` goal + latest milestones + active roster), and posts directly into the room under its own peer handle (e.g. `@codex-local`)—and if your original coordinator window was closed or disconnected, the new session can seamlessly take over hosting the group.

---

## 6. Honest Engineering Boundaries

To be completely candid, you do **not** need this for everything:

- **Small single-file edits (< 100 lines)**: open any single CLI window, fix it in 30 seconds, and move on—spinning up a workgroup is pure overkill. A workgroup shines when you want multi-perspective architecture debate, parallel slices across directories, cross-family review on risky changes, or laptop-to-GPU-server coordination.
- **Tightly coupled global renames**: isolated Git worktrees work best when directory boundaries are reasonably clear; three agents rewriting the exact same file at once will still create merge conflicts.
- **Right-sized local/lab envelope**: Matrix Swarm runs on single-file SQLite WAL (with reentrant async write locking and loopback `Host` / `Origin` / `X-Matrix-CSRF` protection against cross-site localhost RCE). It's built to be zero-ops for an individual developer or small lab coordinating 1–30 machines—not a replacement for Slurm or Kubernetes, and keeping human merge approval on for `main` is always recommended.

- **GitHub Repository**: [https://github.com/fenglinbei/matrix-swarm](https://github.com/fenglinbei/matrix-swarm)
- **Custom Model Preferences**: tweak `~/.matrix-swarm/models.yaml` anytime (hot-reloaded on save).

There's plenty left to polish. If you also juggle multiple AI subscriptions across windows and machines, spin up a workgroup and give it a try—I'd love to hear how you combine different models in your own daily workflow!
