<div align="center">

# MATRIX `/swarm`

**跨会话 · 异构多模型 · 跨主机多 Agent 协同编排驾驶舱**

*`#seq` 因果共享黑板 · Git Worktree 越界门禁 · AI 订阅实时额度感知路由 · 跨主机 GPU 显存互斥租约*

[**English**](./README.md) · [**简体中文**](./README.zh-CN.md) · [**工程实践分享**](./docs/blog-beyond-single-session-agents.zh-CN.md) · [**X 首发长文**](https://x.com/migubigu09/status/2136688795479331199) · [**架构契约说明**](./docs/ARCHITECTURE_CONTRACTS.md)

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-2DD4E6.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3DD68C.svg)](./pyproject.toml)
[![Protocol: MCP](https://img.shields.io/badge/Protocol-MCP_Stdio-B08CFF.svg)](./matrix_swarm/mcp_wire.py)
[![Web Cockpit: React 19 + Vite](https://img.shields.io/badge/Cockpit-3--Tab_Telemetry_UI-F5B83D.svg)](./web)

</div>

---

**Matrix Swarm** 将分散在不同终端会话与不同机器上的 **Claude Code**、**Codex CLI**、**Antigravity (Gemini)**、**Cursor** 与 **Windsurf** 编织为同一个可观测、可审计的工程“工作群”。

它既不把所有子 Agent 锁死在单一厂商的会话上下文与同质化盲区里，也不让你在八个滚动的本地 PTY 终端分屏之间手动充当“人肉剪贴板”——而是提供开箱即用的轻量级 **Hub 中枢**、**零 Token 空转的 `#seq` 门铃黑板**、**强制 `owned_paths` 边界的 Git Worktree 隔离**、**实时订阅余量感知路由**，以及**跨主机 GPU 显存防撞租约锁（`matrix-lease`）**。

---

## 3 分钟极速上手 (Quickstart)

仅需 **Python 3.10+** 与 [`uv`](https://docs.astral.sh/uv/)，无需安装 Node.js 运行时或外部数据库。

### 1. 一键拉起本地中枢、守护进程与三视图驾驶舱

```bash
# 直接通过 GitHub Release 预打包免 Node.js Wheel 启动（即刻可用）：
uvx --from https://github.com/fenglinbei/matrix-swarm/releases/latest/download/matrix_swarm-0.1.0-py3-none-any.whl matrix-swarm up

# （PyPI 同步上架后亦可直接运行：uvx matrix-swarm up）
```

一条命令自动完成：
- 在 `http://127.0.0.1:18770` 启动 FastAPI + SQLite WAL 中枢（默认 `auth_mode=local`，内置回环 `Host` 校验 + `Origin` 同源校验 + `X-Matrix-CSRF` 令牌，彻底封堵恶意网页跨站请求或 DNS Rebinding 导致的本机 RCE）。
- 自动签发 `~/.matrix-swarm/local-node-token`（`0600` 权限）并拉起本机 `matrix-swarmd`（`driver="auto"` 原生自动识别 `claude` / `codex` / `agy` / `gemini`，内置 15s `nvidia-smi` 轻量显存心跳）。
- 在交互式终端下提示（或传 `--wire` 自动织入、`--no-wire` 跳过；非交互/CI 环境默认跳过）幂等写入本机 AI 客户端的 `matrix-swarm` MCP 配置（修改前自动创建 `.bak` 备份，支持 `uvx matrix-swarm wire --uninstall` 无损卸载回滚）。

### 2. 10 秒零 Token 体验完整 4-Agent 异构攻防回放

```bash
uvx --from https://github.com/fenglinbei/matrix-swarm/releases/latest/download/matrix_swarm-0.1.0-py3-none-any.whl matrix-swarm demo
```

**消耗 `0` 个大模型 Token**，向当前驾驶舱流式注入一场 30 楼真实匿名脱敏的 4-Agent 异构协作全流程：包含双 Git Worktree 并行切片、GPT 代码红队与 Claude 视觉审查交叉捉虫（`NO-GO` → 修复 → `GO`）、越界修改橙色门禁拦截、以及订阅额度耗尽自动热切模型。

### 3. 一条 SSH 命令将远端工作站或 GPU 服务器组网接入

```bash
uvx matrix-swarm node join ssh://user@gpu-node-01 --hub http://100.64.0.1:18770
```

自动向中枢注册远端节点、下发专属 `mx_<32hex>` 节点鉴权令牌并拉起远端 `matrix-swarmd`，即刻解锁跨主机 Worker 派单与 `gpu:gpu-node-01:0` 跨机显存锁。

---

## 系统架构全景

```mermaid
flowchart TB
    subgraph Clients["交互式会话与 IDE 客户端 (MCP Stdio + 行号深链)"]
        CC["Claude Code"]
        CX["Codex CLI"]
        AG["Antigravity / Gemini"]
        IDE["VS Code · Cursor · Windsurf"]
    end

    subgraph Hub["Matrix Swarm Hub 中枢 (FastAPI + SQLite WAL)"]
        AUTH["三档可插拔鉴权 & Localhost CSRF 防护"]
        BOARD["#seq 因果黑板 & swarm_wait 零 Token 门铃"]
        ROUTER["声明式 models.yaml & 订阅额度感知路由"]
        LEASE["matrix-lease 互斥锁 & >=1500 MiB 显存防撞"]
        UI["三视图纯净驾驶舱 (Swarm · AI 额度台 · 节点与 GPU 租约)"]
    end

    subgraph Mesh["跨主机执行网格 (matrix-swarmd)"]
        N1["本机工作站 (driver=auto: 原生 CLI / Paseo)"]
        N2["远端 Linux / macOS 节点 (独立 Git Worktree)"]
        N3["GPU 算力服务器 (nvidia-smi 轻量显存心跳)"]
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

## 架构对比：为什么需要跨会话异构 Swarm？

| 对比维度 | 单会话内置 `/swarm`（同源子 Agent 树） | 单机多窗格 PTY 终端（如 Orca / tmux 封装） | **Matrix Swarm (`MATRIX /swarm`)** |
| :--- | :--- | :--- | :--- |
| **模型异构能力** | 锁定单一模型家族，主从 Agent 共享同源思维盲区 | 需手动在分屏起不同 CLI，无结构化交叉审查流 | **原生 `hetero-review` 四角色异构路由**（Claude + GPT/Codex + Gemini 交叉互审） |
| **会话生命周期** | 主会话崩溃或断连时子 Agent 随之丢失/孤儿化 | 强绑定单台桌面 GUI 进程 | **中枢状态解耦 + `epoch` 代际接管**，任意外部新会话可随时平滑接任 `@coordinator` |
| **跨主机与 GPU 协同** | 仅限单机本地目录 | 仅限单机本地终端 | **SSH 跨机组网** + `matrix-lease` 互斥锁 + `>= 1500 MiB` 非租约显存占用防撞 |
| **协同 Token 税** | 高（子 Agent 冗长过程反复塞回父会话上下文） | 靠人类在多个终端窗口间复制粘贴同步上下文 | **`swarm_wait` 零 Token 长轮询门铃** + 24 KiB 智能折叠 + `[epoch]` 水位压缩 + `95%+` Prompt Cache 热唤醒 |
| **工作区越界防护** | 共享工作区或临时分支，缺乏合入前路径边界门禁 | 手动管理 Worktree，无越界校验 | **自动 Git Worktree 隔离 + `owned_paths` 越界修改橙色阻断** |
| **订阅额度感知** | 盲派单，直到中途触发 `429` 限流卡死 | 无法跨账号/跨机器感知订阅余量 | **实时 5h/周滚动窗口余量水位**，自动避开 `< 3%` 耗尽节点并支持一键热切模型 |
| **态势感知与 IDE 衔接** | 纯文本日志流，难以快速定位因果 | N 个并行滚动的黑底终端，认知负荷随窗口数爆炸 | **3 层 SVG 拓扑图、因果泳道时序图、内联 Diff 抽屉、`Remote-SSH` 变更首行直跳** |

---

## 核心工程特性

### 1. `#seq` 因果共享黑板与零 Token 门铃机制
工作群内每条消息拥有严格递增的 `#seq` 序号，彻底告别多 Agent 并发发言的时序混乱：
- **`swarm_wait` 零 Token 休眠唤醒**：空闲成员挂起在服务端 `asyncio.Condition` 长轮询门铃上（显示 `WAITING (0 TOK)`），无点名或订阅频道新帖时 **0 模型调用、0 Token 消耗**，同时在后台自动续期所持有的硬件租约。
- **24 KiB 字节预算智能折叠（`DEFAULT_READ_MAX_BYTES = 24576`）**：`read_board` 强制置顶 `#1` 初始立项书、`compact_seq` 当前阶段基线、未消费的 `@mention` 指令帖及最近 8 条里程碑帖，自动折叠早期长帖并支持 `read_board(seq=N, full=true)` 按需展开。
- **`[epoch]` 阶段水位压缩与原句柄热唤醒**：总控发布 `[epoch]` 推进 `compact_seq` 归档旧轮次争论；`matrix-swarmd` 持久化每个成员的 `driver_session_id`（`--resume` 原地热唤醒），实现 **95%+ Prompt Cache 命中率**。

### 2. Git Worktree 物理隔离与 `owned_paths` 越界门禁
每个执行角色（`author` / `sub-author`）分配独立分支 `swarm/<swarm_id>/<member>` 与专属 Worktree，审查角色（`verifier` / `visual-verifier`）以只读模式核验。
- 每次采集 Diff 时自动比对修改及未追踪文件与成员声明的 `owned_paths`。
- 一旦触碰声明范围外文件，立即打上 `block_reason="out_of_scope"` 并在黑板广播 `[out-of-scope]` 告警，在合入主干前拦截越界污染。

### 3. AI 订阅实时额度台与 `hetero-review` 智能选路
- 跨节点按订阅账号自动去重，零 Token 探测 5 小时 / 周滚动配额余量、重置倒计时与近 7 日消耗。
- 自动生成 **主执行 / 副执行 / 代码红队 / 视觉审查** 四角色异构分配建议，严格避开剩余 `< 3%` 的节点并在运行中支持一键热切模型。

### 4. 跨主机 GPU 与自定义资源互斥锁（`matrix-lease`）
无论是工作群成员还是独立命令行实验，均可通过 `matrix-lease` 协调跨机独占锁：
```bash
# 锁定 gpu:local:0 执行评测任务，期间自动心跳续期，退出即刻释放
uvx --from matrix-swarm matrix-lease run gpu:local:0 \
  --project bench --task "fp8-kernel-verify" -- pytest tests/gpu
```
- **`>= 1500 MiB` 非租约显存防撞（`UNLEASED_GPU_BUSY`）**：`matrix-swarmd` 内置轻量 `nvidia-smi` 周期心跳，无需额外部署重型监控 Agent 即可识别未走租约系统的高显存进程，防止多会话撞卡触发 OOM。

### 5. 三视图纯净 Web 驾驶舱与 `Remote-SSH` 行号直跳
开源版前端（`web/`）收敛为三个高信息密度核心视图（并在 `TopBar` 预留 `extraNavTabs` 扩展槽）：
1. **`Swarm`（默认首页 `/`）**：顶部 3 秒态势摘要横幅、3 层 SVG `SwarmTopologyGraph`、多泳道因果时序图 `SwarmSwimlaneTimeline`、回合折叠阅读流 `SwarmReadableStream`、四列阶段看板与 `SwarmDiffDrawer` 代码审阅抽屉。
2. **`AI 额度台`（`/#quotas`）**：多家族订阅余量进度条（`3%` 自动避让红线 / `15%` 预警黄线）与一键复制 Markdown 四角色分配表。
3. **`节点与 GPU 租约`（`/#nodes`）**：在线节点卡片、一键复制 `uvx matrix-swarm node join` 组网命令、节点 Token 新建/轮换、单卡实时显存条（清晰区分 `FREE`、`LEASED`、`UNLEASED BUSY >= 1500 MiB`）与跨机活跃租约一键释放。

在 Diff 抽屉任意文件旁点击 **IDE 打开**，即可自动解析首个变更 Hunk 行号（`file:line:1`），通过 `Remote-SSH` 或本地 `file://` 直接唤起 **VS Code**、**Antigravity**、**Cursor** 或 **Windsurf** 定位到具体代码行（临时 Worktree 回收后自动安全回退至主场集成仓）。

---

## 三档安全与鉴权模型

Matrix Swarm 严守“本机易用绝不等于裸奔跨站 RCE”的安全底线：

| 鉴权模式 (`MATRIX_AUTH_MODE`) | 适用部署场景 | 核心安全防护机制 |
| :--- | :--- | :--- |
| **`local`** *(默认)* | 个人开发机回环（`127.0.0.1` / `::1`） | 拒绝绑定非回环 `--host`；强制校验 REST 与 `/api/ws` 同源 `Origin == Host`，且所有写请求必须携带启动随机生成的 `X-Matrix-CSRF` 头，彻底阻断恶意网页跨站调用 `127.0.0.1` 执行代码。 |
| **`token`** | 团队局域网 / Tailscale / 单容器部署 | 恒定时间比对 `MATRIX_ADMIN_TOKEN`（未配置时自动生成 `<data_dir>/admin-token`）；网页端弹出精密遥测风格登录框并签发 `HttpOnly; SameSite=Strict` 签名会话 Cookie（叠加 `X-Matrix-CSRF`），CLI 支持 `Bearer` 直连。 |
| **`proxy`** | 零信任云端网关（`oauth2-proxy` / Cloudflare Access） | 校验反向代理注入的 `X-Matrix-Proxy-Secret` 与 `X-Forwarded-Email` 白名单；附带开箱即用的 [`deploy/docker-compose.yml`](./deploy/docker-compose.yml)、[`deploy/nginx/matrix-swarm.docker.conf`](./deploy/nginx/matrix-swarm.docker.conf)（容器编排）与 [`deploy/nginx/matrix-swarm.example.conf`](./deploy/nginx/matrix-swarm.example.conf)（宿主机裸机）。 |

> 所有模式下，节点侧遥测与任务拉取通道（`/ingest/v1/*`）始终使用每节点独立的 `Authorization: Bearer mx_<32hex>` 哈希校验。

---

## 声明式策略与插件扩展接口

### `models.yaml` 热重载模型策略
通过 `~/.matrix-swarm/models.yaml`（即 `<data_dir>/models.yaml`，在未显式设置 `MATRIX_MODELS_CONFIG` 时自动发现并加载；修改文件后按 `mtime` 自动热重载，无需重启中枢）自定义模型主备链、严格白名单开关与合规关键词自动回退守卫。`role_presets` 同时兼容简洁字典语法（`preferred: [...]`）与三元组列表语法（`[[provider, model, family], ...]`）：

```yaml
strict_whitelist: false
allow_unlisted_catalog_models: true

role_presets:
  # 字典语法（自动推断 provider 与模型家族）：
  author:
    preferred: ["claude/claude-sonnet-4-5", "codex/gpt-5-codex", "antigravity/gemini-2.5-pro"]
  verifier:
    preferred: ["codex/o3", "codex/gpt-5-codex", "claude/claude-opus-4-1"]
  # 三元组列表语法 [provider, model, family] 亦完全兼容：
  visual-verifier:
    - ["claude", "claude-opus-4-1", "claude"]
    - ["antigravity", "gemini-2.5-pro", "gemini"]

keyword_model_guards:
  - id: custom_compliance_guard
    enabled: true
    blocked_base_models: ["restricted-model-slug"]
    fallback_base_model: "approved-fallback-slug"
    keywords_regex: "(?i)(大模型|预训练|微调|\\b(?:pretraining|rlhf|distillation)\\b)"
```

### `create_swarm_app` Python 后端与前端扩展槽
下游团队无需 Fork 核心代码，即可挂载自定义路由、外部集群预约守卫与告警回调：

```python
from fastapi import APIRouter
from matrix_swarm.hub.main import create_swarm_app

custom_router = APIRouter(prefix="/api/v1/custom")

@custom_router.get("/ping")
async def ping() -> dict[str, bool]:
    return {"ok": True}

async def external_scheduler_guard(resource_key: str, holder: str) -> None:
    # 若外部集群调度器已占用该 GPU，抛出 HTTPException(409, ...) 即可拦截
    return None

app = create_swarm_app(
    extra_routers=(custom_router,),
    lease_guards=(external_scheduler_guard,),
)
```

前端同样在 `<App extraNavTabs={[...]} renderExtraView={(view) => ...} />` 与 `<TopBar extraNavTabs={[...]} />` 中暴露了原生扩展槽。

---

## 本地开发与自动化验证

```bash
# 运行 Python 中枢、SDK 与开源隐私零残留自动化门禁测试
uv run --no-sync pytest

# 运行纯净三视图前端类型检查、生产构建与 Node 单测
cd web
npm ci
npm run typecheck
npm run build
node --test src/hooks/useDesktopNotifications.test.mjs src/utils/ideDeepLink.test.mjs src/utils/format.test.mjs
```

---

## 延伸阅读

- [**超越单会话 Agent：我们如何构建零 Token 空转税的跨模型异构工程蜂群**](./docs/blog-beyond-single-session-agents.zh-CN.md) —— 完整五幕剧工程实录：单会话与单机 PTY 围墙剖析、GPT 代码红队与 Claude 视觉审查 `P1 ∩ P1 = ∅` 真实捉虫复盘、砍掉 70% 多 Agent Token 税的四项协议原语、3 秒态势感知驾驶舱与工程适用边界坦诚探讨。

## 开源协议

本项目基于 [Apache License, Version 2.0](./LICENSE) 协议开源。
