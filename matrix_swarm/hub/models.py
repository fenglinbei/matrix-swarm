from __future__ import annotations

import re
from typing import Any, Literal
from pydantic import BaseModel, Field, field_validator, model_validator


NodeRole = Literal["compute", "workstation", "cloud"]
NodeOS = Literal["linux", "macos", "windows"]
NodeArch = Literal["x86_64", "arm64"]
NodeStatus = Literal["online", "stale", "sleeping", "offline", "unknown"]
EventType = Literal["sleep", "shutdown", "wake"]
AlertSeverity = Literal["crit", "warn", "info"]
AlertStatus = Literal["firing", "acked", "resolved"]
WindowType = Literal["15m", "1h", "6h", "24h", "7d"]


class HostIps(BaseModel):
    lan: str | None = None
    tailscale: str | None = None
    public: str | None = None


class HostInfo(BaseModel):
    hostname: str
    os: NodeOS
    os_version: str = ""
    kernel: str = ""
    arch: str = "x86_64"
    cpu_model: str = ""
    cpu_cores_logical: int = 1
    uptime_sec: int = 0
    ips: HostIps = Field(default_factory=HostIps)


class CpuMetrics(BaseModel):
    usage_pct: float
    load_1: float = 0.0
    load_5: float = 0.0
    load_15: float = 0.0
    temp_c: float | None = None


class MemoryMetrics(BaseModel):
    total_bytes: int
    used_bytes: int
    cached_bytes: int = 0
    usage_pct: float
    swap_total_bytes: int = 0
    swap_used_bytes: int = 0
    pressure_level: Literal["nominal", "warn", "critical"] | None = None


class DiskMetric(BaseModel):
    mount: str
    fs: str = ""
    total_bytes: int
    used_bytes: int
    usage_pct: float
    inode_pct: float | None = None
    read_bps: float | None = None
    write_bps: float | None = None


class NetworkMetrics(BaseModel):
    rx_bytes_per_sec: float = 0.0
    tx_bytes_per_sec: float = 0.0
    tcp_connections: int | None = None
    process_count: int | None = None


class GpuProcess(BaseModel):
    pid: int
    name: str
    command: str = ""
    user: str = ""
    mem_mb: float = 0.0
    gpu_pct: float | None = None
    elapsed_sec: int | None = None
    cwd: str | None = None
    log_path: str | None = None
    log_tail: list[str] = Field(default_factory=list)

    @field_validator("command", "user", mode="before")
    @classmethod
    def _coerce_str(cls, value: Any) -> str:
        return "" if value is None else str(value)

    @field_validator("mem_mb", mode="before")
    @classmethod
    def _coerce_mem_mb(cls, value: Any) -> float:
        return 0.0 if value is None else float(value)

    @field_validator("log_tail", mode="before")
    @classmethod
    def _coerce_log_tail(cls, value: Any) -> list[str]:
        if value is None:
            return []
        return [str(item) for item in value]


class GpuMetric(BaseModel):
    index: int
    vendor: str = "nvidia"
    name: str
    util_pct: float = 0.0
    mem_used_mb: float = 0.0
    mem_total_mb: float = 0.0
    temp_c: float | None = None
    power_w: float | None = None
    power_limit_w: float | None = None
    fan_pct: float | None = None
    sm_clock_mhz: int | None = None
    mem_clock_mhz: int | None = None
    pcie_gen: int | None = None
    pcie_width: int | None = None
    ecc_errors: int | None = None
    processes: list[GpuProcess] = Field(default_factory=list)


class TempSensor(BaseModel):
    label: str
    temp_c: float
    crit_c: float | None = None


class FanSensor(BaseModel):
    label: str
    rpm: int


class SensorsMetrics(BaseModel):
    temperatures: list[TempSensor] = Field(default_factory=list)
    fans: list[FanSensor] = Field(default_factory=list)
    power_w: float | None = None
    thermal_state: Literal["Nominal", "Fair", "Serious", "Critical"] | None = None


class BatteryMetrics(BaseModel):
    present: bool = True
    percent: float
    status: str = "Unknown"
    ac_plugged: bool = True
    power_w: float | None = None
    time_remaining_min: int | None = None
    cycle_count: int | None = None
    health_pct: float | None = None
    design_wh: float | None = None
    full_wh: float | None = None


class AgentCapabilities(BaseModel):
    allow_process_control: bool = False
    allow_colab_control: bool = False


class MetricsPayload(BaseModel):
    agent_version: str = "0.1.0"
    timestamp: int
    host: HostInfo
    cpu: CpuMetrics
    memory: MemoryMetrics
    disks: list[DiskMetric] = Field(default_factory=list)
    network: NetworkMetrics = Field(default_factory=NetworkMetrics)
    gpus: list[GpuMetric] = Field(default_factory=list)
    sensors: SensorsMetrics | None = None
    battery: BatteryMetrics | None = None
    capabilities: AgentCapabilities | None = None


class EventPayload(BaseModel):
    event: EventType
    reason: str | None = None
    timestamp: int | None = None


class AlertEventSummary(BaseModel):
    id: int
    node_id: str
    node_name: str
    slot_code: str
    rule_id: str
    metric: str
    severity: AlertSeverity
    status: AlertStatus
    message: str
    current_value: float | None = None
    threshold_value: float | None = None
    started_at: int
    resolved_at: int | None = None
    acked_at: int | None = None
    silenced_until: int | None = None


class OverviewNode(BaseModel):
    id: str
    slot_code: str
    display_name: str
    role: NodeRole
    os: NodeOS
    arch: str
    hostname: str | None = None
    ip: str | None = None
    agent_version: str | None = None
    status: NodeStatus
    last_seen_at: int | None = None
    last_event: str | None = None
    last_event_at: int | None = None
    sleep_alert_hours: float | None = None
    token_prefix: str
    metrics: dict[str, Any] | None = None
    sparkline_cpu: list[float] = Field(default_factory=list)
    gpu_heatmap: list[list[float | None]] = Field(default_factory=list)
    disk_forecast_days: dict[str, float | None] = Field(default_factory=dict)
    active_alerts: list[AlertEventSummary] = Field(default_factory=list)
    active_runs: list[dict[str, Any]] = Field(default_factory=list)


class ClusterSummary(BaseModel):
    total_nodes: int
    online_nodes: int
    sleeping_nodes: int
    offline_nodes: int
    stale_nodes: int
    total_gpus: int
    avg_gpu_util_pct: float
    vram_used_gb: float
    vram_total_gb: float
    avg_cpu_pct: float
    cpu_sparkline: list[float] = Field(default_factory=list)
    mem_used_gb: float
    mem_total_gb: float
    peak_temp_c: float | None = None
    peak_temp_node: str | None = None
    peak_temp_source: str | None = None
    active_crit_alerts: int
    active_warn_alerts: int
    colab_ccu_balance: float | None = None
    colab_active_sessions: int = 0
    active_runs_count: int = 0
    active_swarms_count: int = 0
    working_swarm_agents_count: int = 0
    blocked_swarm_alerts_count: int = 0


class OverviewResponse(BaseModel):
    server_time: int
    user_email: str
    latest_agent_version: str
    cluster: ClusterSummary
    nodes: list[OverviewNode]


class MetricPoint(BaseModel):
    ts: int
    cpu_pct: float
    cpu_min: float | None = None
    cpu_max: float | None = None
    load_1: float = 0.0
    mem_used_bytes: int = 0
    mem_cached_bytes: int = 0
    mem_total_bytes: int = 0
    swap_used_bytes: int = 0
    net_rx_bps: float = 0.0
    net_tx_bps: float = 0.0
    cpu_temp_c: float | None = None
    gpu_utils: list[float] = Field(default_factory=list)
    gpu_vram_gb: list[float] = Field(default_factory=list)
    gpu_temps: list[float | None] = Field(default_factory=list)
    battery_pct: float | None = None
    battery_charging: bool | None = None
    power_w: float | None = None


class StatusInterval(BaseModel):
    status: str
    start_ts: int
    end_ts: int


class NodeMetricsResponse(BaseModel):
    node_id: str
    window: WindowType
    resolution: Literal["raw", "1m"]
    points: list[MetricPoint]
    intervals: list[StatusInterval]
    disk_forecast_days: dict[str, float | None]


class NodeCreateRequest(BaseModel):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    display_name: str = Field(min_length=1, max_length=64)
    role: NodeRole
    os: NodeOS
    arch: NodeArch = "x86_64"
    sleep_alert_hours: float | None = None


class NodeUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=64)
    role: NodeRole | None = None
    os: NodeOS | None = None
    arch: NodeArch | None = None
    sleep_alert_hours: float | None = None


class SilenceRequest(BaseModel):
    minutes: int = Field(default=60, ge=1, le=10080)


class AlertRuleItem(BaseModel):
    id: str
    metric: str
    scope_node_id: str | None = None
    warn_enter: float | None = None
    warn_exit: float | None = None
    crit_enter: float | None = None
    crit_exit: float | None = None
    duration_sec: int = 0
    cooldown_sec: int = 600
    enabled: bool = True


class RulesUpdateRequest(BaseModel):
    rules: list[AlertRuleItem]


WebhookPreset = Literal["generic", "custom", "feishu", "dingtalk", "telegram", "bark"]


class WebhookCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    preset: WebhookPreset = "generic"
    url: str = Field(min_length=1)
    method: Literal["POST", "PUT", "GET"] = "POST"
    headers: dict[str, str] = Field(default_factory=dict)
    body_template: str = ""
    enabled: bool = True
    notify_on_recovery: bool = True

    @field_validator("preset", mode="before")
    @classmethod
    def _normalize_preset(cls, value: Any) -> Any:
        return "generic" if value == "custom" else value


class WebhookUpdateRequest(BaseModel):
    name: str | None = None
    preset: WebhookPreset | None = None
    url: str | None = None
    method: Literal["POST", "PUT", "GET"] | None = None
    headers: dict[str, str] | None = None
    body_template: str | None = None
    enabled: bool | None = None
    notify_on_recovery: bool | None = None

    @field_validator("preset", mode="before")
    @classmethod
    def _normalize_preset(cls, value: Any) -> Any:
        return "generic" if value == "custom" else value


class WebhookTestRequest(BaseModel):
    url: str | None = None
    method: Literal["POST", "PUT", "GET"] | None = None
    headers: dict[str, str] | None = None
    body_template: str | None = None
    preset: WebhookPreset | None = None

    @field_validator("preset", mode="before")
    @classmethod
    def _normalize_preset(cls, value: Any) -> Any:
        return "generic" if value == "custom" else value


RunStatus = Literal["running", "completed", "failed", "stopped"]
RunSource = Literal["native", "gpu-cluster", "colab", "discovered"]
CommandStatus = Literal["pending", "running", "succeeded", "failed", "expired"]


class RunUpsertPayload(BaseModel):
    run_key: str = Field(min_length=1, max_length=256)
    project: str = ""
    series: str = ""
    run_id: str = ""
    title: str | None = None
    status: RunStatus = "running"
    step: int = 0
    total_steps: int | None = None
    epoch: float | None = None
    summary: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
    pid: int | None = None
    command: str | None = None
    cwd: str | None = None
    log_path: str | None = None
    ts: int | None = None


class RunMetricPointIn(BaseModel):
    step: int = 0
    epoch: float | None = None
    ts: int | None = None
    metrics: dict[str, float | int] = Field(default_factory=dict)


class RunMetricsIngestPayload(BaseModel):
    run_key: str = Field(min_length=1, max_length=256)
    points: list[RunMetricPointIn] = Field(default_factory=list)


class RunLogLineIn(BaseModel):
    ts: int | None = None
    stream: Literal["stdout", "stderr"] | str = "stdout"
    line: str


class RunLogsIngestPayload(BaseModel):
    run_key: str = Field(min_length=1, max_length=256)
    lines: list[RunLogLineIn] = Field(default_factory=list)


class CommandResultPayload(BaseModel):
    status: Literal["succeeded", "failed"]
    exit_code: int | None = None
    message: str = ""
    output: str = ""
    data: dict[str, Any] = Field(default_factory=dict)


class ColabUpRequest(BaseModel):
    name: str | None = Field(default=None, max_length=64)
    gpu: str = Field(default="H100,G4,A100", min_length=1, max_length=128)
    high_mem: bool = False
    min_ccu: float | None = Field(default=None, ge=0.0, le=100000.0)


class JnuQueueActionRequest(BaseModel):
    queue_id: str = Field(min_length=1, max_length=128)
    action: str = Field(min_length=1, max_length=64)


class JnuJobActionRequest(BaseModel):
    job_id: str = Field(min_length=1, max_length=128)
    action: str = Field(min_length=1, max_length=64)


class KillGpuProcessRequest(BaseModel):
    pid: int = Field(gt=1, le=4_194_304)
    expected_name: str = Field(min_length=1, max_length=128)
    signal: Literal["SIGTERM", "SIGKILL"] = "SIGTERM"

AgentKind = Literal["antigravity", "claude", "codex", "human", "cli"]
LeaseStatus = Literal["active", "released", "expired", "force_released"]

_RESOURCE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9:._-]{1,127}$")
_SAFE_NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def infer_target_node_from_key(resource_key: str) -> str:
    """从标准化资源键（如 gpu:local:0 / custom:node-a:slot1 / host:node-a:ram）推断目标节点 ID。"""
    parts = resource_key.split(":")
    if len(parts) >= 2 and _SAFE_NODE_ID_RE.fullmatch(parts[1]):
        return parts[1]
    return ""


class LeaseAcquireRequest(BaseModel):
    resource_key: str = Field(min_length=2, max_length=128)
    target_node: str | None = Field(default=None, max_length=64)
    holder: str = Field(min_length=1, max_length=128)
    agent_kind: AgentKind = "cli"
    project: str = Field(default="", max_length=128)
    task: str = Field(default="", max_length=512)
    pid: int | None = Field(default=None, ge=1, le=4_194_304)
    ttl_sec: int = Field(default=1800, ge=60, le=86400)
    allow_shared_gpu: bool = False
    meta: dict[str, Any] = Field(default_factory=dict)

    @field_validator("resource_key")
    @classmethod
    def _validate_resource_key(cls, v: str) -> str:
        s = v.strip()
        if not _RESOURCE_KEY_RE.fullmatch(s):
            raise ValueError(
                "resource_key 仅允许小写字母、数字及 : . _ -，且长度需在 2..128 之间"
            )
        return s

    @field_validator("holder")
    @classmethod
    def _validate_holder(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("holder 不能为空")
        return s


class LeaseRenewRequest(BaseModel):
    holder: str | None = Field(default=None, max_length=128)
    ttl_sec: int | None = Field(default=None, ge=60, le=86400)


class LeaseReleaseRequest(BaseModel):
    holder: str | None = Field(default=None, max_length=128)
    force: bool = False
    reason: str = Field(default="", max_length=256)


class LeaseRecord(BaseModel):
    lease_id: str
    resource_key: str
    target_node: str
    caller_node: str
    holder: str
    agent_kind: AgentKind
    project: str
    task: str
    pid: int | None = None
    status: LeaseStatus
    ttl_sec: int
    acquired_at: int
    heartbeat_at: int
    expires_at: int
    released_at: int | None = None
    remaining_sec: int = 0
    meta: dict[str, Any] = Field(default_factory=dict)


class LeaseOverviewResponse(BaseModel):
    server_time: int
    active_leases: list[LeaseRecord]
    nodes: list[dict[str, Any]]
    colab_summary: dict[str, Any] = Field(default_factory=dict)
    external_reservations: dict[str, Any] = Field(default_factory=dict)


ProxyBillingMode = Literal["bidirectional", "unidirectional"]
ProxyQuotaStatus = Literal["ok", "warn", "crit", "nodata"]


class ProxyDailyPointIn(BaseModel):
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    rx_bytes: int = Field(ge=0)
    tx_bytes: int = Field(ge=0)


class ProxyClientBytesIn(BaseModel):
    uplink_bytes: int = Field(default=0, ge=0)
    downlink_bytes: int = Field(default=0, ge=0)


class ProxyTrafficIngestPayload(BaseModel):
    timestamp: int | None = None
    interface: str = ""
    vnstat_updated_at: int | None = None
    total_rx_bytes: int = Field(default=0, ge=0)
    total_tx_bytes: int = Field(default=0, ge=0)
    daily: list[ProxyDailyPointIn] = Field(default_factory=list)
    clients_daily: dict[str, dict[str, ProxyClientBytesIn]] = Field(default_factory=dict)
    xray_meta: dict[str, Any] = Field(default_factory=dict)


class ProxyQuotaUpdateRequest(BaseModel):
    label: str | None = Field(default=None, max_length=64)
    provider: str | None = Field(default=None, max_length=64)
    monthly_quota_bytes: int | None = Field(default=None, gt=0)
    monthly_quota_gb: float | None = Field(default=None, gt=0)
    billing_mode: ProxyBillingMode | None = None
    reset_day: int | None = Field(default=None, ge=1, le=28)
    cycle_start_date: str | None = None
    warn_pct: float | None = Field(default=None, ge=1.0, le=100.0)
    crit_pct: float | None = Field(default=None, ge=1.0, le=100.0)
    enabled: bool | None = None


class ProxyDailyUsageItem(BaseModel):
    date: str
    rx_bytes: int
    tx_bytes: int
    billed_bytes: int


class ProxyClientUsageItem(BaseModel):
    client: str
    uplink_bytes: int
    downlink_bytes: int
    total_bytes: int
    share_pct: float


class ProxyVpsQuotaItem(BaseModel):
    node_id: str
    slot_code: str
    display_name: str
    label: str
    provider: str
    interface: str
    enabled: bool
    billing_mode: ProxyBillingMode
    monthly_quota_bytes: int
    reset_day: int
    cycle_start_date: str
    cycle_start: str
    cycle_end: str
    effective_start: str
    cycle_total_days: int
    elapsed_days: float
    days_remaining: float
    rx_bytes: int
    tx_bytes: int
    used_bytes: int
    remaining_bytes: int
    usage_pct: float
    daily_avg_bytes: float
    projected_cycle_bytes: int
    projected_days_left: float | None = None
    will_exceed_cycle: bool
    warn_pct: float
    crit_pct: float
    status: ProxyQuotaStatus
    stale: bool
    reported_at: int | None = None
    vnstat_updated_at: int | None = None
    lifetime_rx_bytes: int = 0
    lifetime_tx_bytes: int = 0
    clients_total_bytes: int = 0
    clients: list[ProxyClientUsageItem] = Field(default_factory=list)
    daily_history: list[ProxyDailyUsageItem] = Field(default_factory=list)
    xray_meta: dict[str, Any] = Field(default_factory=dict)


class ProxySubscriptionItem(BaseModel):
    sub_id: str
    name: str
    role: str
    provider: str
    host_masked: str
    upload_bytes: int
    download_bytes: int
    used_bytes: int
    total_bytes: int
    remaining_bytes: int
    usage_pct: float
    expire_ts: int | None = None
    days_to_expire: float | None = None
    reset_day: int | None = None
    days_to_reset: float | None = None
    warn_pct: float
    crit_pct: float
    status: ProxyQuotaStatus
    ok: bool
    error: str | None = None
    fetched_at: int


class ProxyOverviewSummary(BaseModel):
    primary_node_id: str | None = None
    primary_label: str | None = None
    primary_used_bytes: int = 0
    primary_quota_bytes: int = 0
    primary_usage_pct: float | None = None
    primary_daily_avg_bytes: float = 0.0
    primary_days_remaining: float | None = None
    primary_projected_days_left: float | None = None
    primary_status: ProxyQuotaStatus = "nodata"
    alert_level: Literal["ok", "warn", "crit"] = "ok"
    standby_count: int = 0
    standby_ok_count: int = 0
    standby_remaining_bytes: int = 0
    standby_total_bytes: int = 0


class ProxyOverviewResponse(BaseModel):
    server_time: int
    summary: ProxyOverviewSummary
    vps_quotas: list[ProxyVpsQuotaItem]
    subscriptions: list[ProxySubscriptionItem]
    subs_configured: bool = False


SwarmStatus = Literal["active", "paused", "completed", "archived"]
SwarmMergePolicy = Literal["coordinator", "human_approve"]
SwarmModelRouting = Literal["hetero-review", "uniform", "manual"]
SwarmModelFamily = Literal["gemini", "claude", "codex", "other"]
SwarmMemberState = Literal[
    "spawning", "waiting", "working", "blocked", "stopped", "merging", "killed"
]
SwarmMemberDriver = Literal["auto", "attach", "paseo", "cli", "agy_ls", "web"]
SwarmDriver = SwarmMemberDriver
SwarmMemberRole = Literal[
    "coordinator",
    "author",
    "sub-author",
    "verifier",
    "visual-verifier",
    "researcher",
]
SwarmWorkspaceMode = Literal["inherit", "worktree", "branch"]
SwarmBlockReason = Literal["quota", "decision", "merge_review", "out_of_scope", "error"]
SwarmTaskAction = Literal[
    "spawn_worker",
    "wake_worker",
    "stop_worker",
    "kill_worker",
    "switch_model",
    "refresh_diff",
    "merge_slice",
]
SwarmTaskStatus = Literal["queued", "running", "succeeded", "failed", "expired"]
SwarmCatalogStatus = Literal["available", "quota_exhausted", "unavailable"]

_SWARM_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")


def validate_swarm_identifier(value: str, field_label: str = "name") -> str:
    cleaned = value.strip()
    if not _SWARM_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            f"{field_label} 必须匹配 ^[a-z0-9][a-z0-9_-]{{0,23}}$（小写字母/数字开头，最多 24 字符）"
        )
    return cleaned


def normalize_swarm_owned_path(raw: str) -> str:
    s = raw.strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = s.rstrip("/")
    if s == "" and raw.strip() in (".", "./"):
        return "."
    if not s or s.startswith("/") or re.match(r"^[A-Za-z]:", s):
        raise ValueError(f"owned_paths 仅允许仓库相对路径: {raw!r}")
    parts = s.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"owned_paths 禁止包含 '..' 或空段: {raw!r}")
    return "/".join(parts)


class NodeModelCatalogItemIn(BaseModel):
    provider: str = Field(min_length=1, max_length=64)
    family: SwarmModelFamily | None = None
    driver: SwarmMemberDriver = "paseo"
    default_model: str = Field(default="", max_length=128)
    models: list[str] = Field(default_factory=list)
    status: SwarmCatalogStatus = "available"
    quota_note: str | None = Field(default=None, max_length=256)


class NodeModelCatalogSyncRequest(BaseModel):
    node_id: str | None = Field(default=None, max_length=64)
    replace_all: bool = False
    items: list[NodeModelCatalogItemIn] = Field(default_factory=list)


class SwarmCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    project: str = Field(min_length=1, max_length=128)
    repo_root: str = Field(default="", max_length=512)
    home_node: str | None = Field(default=None, max_length=64)
    base_branch: str = Field(default="", max_length=128)
    base_commit: str = Field(default="", max_length=64)
    merge_policy: SwarmMergePolicy = "coordinator"
    model_routing: SwarmModelRouting = "hetero-review"
    coordinator_agent_kind: AgentKind = "antigravity"
    coordinator_driver: SwarmMemberDriver = "attach"
    coordinator_model: str = Field(default="", max_length=128)


class SwarmUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    status: SwarmStatus | None = None
    merge_policy: SwarmMergePolicy | None = None
    model_routing: SwarmModelRouting | None = None
    coordinator_epoch: int | None = Field(default=None, ge=1)


class SwarmChannelOpRequest(BaseModel):
    op: Literal["create", "subscribe", "unsubscribe", "archive", "list"]
    channel: str | None = Field(default=None, max_length=24)
    topic: str = Field(default="", max_length=256)
    name: str | None = Field(default=None, max_length=24)
    actor: str = Field(default="coordinator", max_length=24)
    coordinator_epoch: int | None = Field(default=None, ge=1)

    @field_validator("channel")
    @classmethod
    def _check_channel(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        return validate_swarm_identifier(v, "channel")


class SwarmMemberBatchItem(BaseModel):
    name: str = Field(min_length=1, max_length=24)
    node_id: str | None = Field(default=None, max_length=64)
    role: SwarmMemberRole = "author"
    driver: SwarmMemberDriver = "auto"
    agent_kind: AgentKind | None = None
    provider_model: str = Field(default="", max_length=128)
    reasoning_effort: str | None = Field(default=None, max_length=24)
    workspace_mode: SwarmWorkspaceMode | None = None
    worktree_path: str | None = Field(default=None, max_length=512)
    branch_name: str | None = Field(default=None, max_length=160)
    owned_paths: list[str] = Field(default_factory=list)
    resources: list[str] = Field(default_factory=list)
    lease_ttl_sec: int = Field(default=1800, ge=60, le=86400)
    allow_shared_gpu: bool = False
    channels: list[str] = Field(default_factory=list)
    brief: str = Field(default="", max_length=32768)
    fork_from: str | None = Field(default=None, max_length=24)
    n: int = Field(default=1, ge=1, le=16)
    tasks: list[str] = Field(default_factory=list)
    rejoin: bool = False
    reuse_existing: bool = True
    cold_spawn: bool = False
    timeout_sec: float | None = Field(default=None, gt=0, le=86400)
    max_timeout_sec: float | None = Field(default=None, gt=0, le=86400)
    idle_timeout_sec: float | None = Field(default=None, gt=0, le=86400)
    force: bool = False

    @field_validator("name")
    @classmethod
    def _check_batch_name(cls, v: str) -> str:
        cleaned = validate_swarm_identifier(v, "member name")
        if cleaned == "all":
            raise ValueError("成员名称不能使用保留字 'all'")
        return cleaned

    @field_validator("owned_paths")
    @classmethod
    def _check_batch_paths(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        for item in values:
            norm = normalize_swarm_owned_path(item)
            if norm not in out:
                out.append(norm)
        return out

    @field_validator("channels")
    @classmethod
    def _check_batch_channels(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        for ch in values:
            norm = validate_swarm_identifier(ch, "channel")
            if norm not in out:
                out.append(norm)
        return out


class SwarmMemberAddRequest(BaseModel):
    name: str = Field(default="", max_length=24)
    node_id: str | None = Field(default=None, max_length=64)
    role: SwarmMemberRole = "author"
    driver: SwarmMemberDriver = "auto"
    agent_kind: AgentKind | None = None
    provider_model: str = Field(default="", max_length=128)
    reasoning_effort: str | None = Field(default=None, max_length=24)
    workspace_mode: SwarmWorkspaceMode = "inherit"
    worktree_path: str | None = Field(default=None, max_length=512)
    branch_name: str | None = Field(default=None, max_length=160)
    owned_paths: list[str] = Field(default_factory=list)
    resources: list[str] = Field(default_factory=list)
    lease_ttl_sec: int = Field(default=1800, ge=60, le=86400)
    allow_shared_gpu: bool = False
    channels: list[str] = Field(default_factory=list)
    brief: str = Field(default="", max_length=32768)
    fork_from: str | None = Field(default=None, max_length=24)
    n: int = Field(default=1, ge=1, le=16)
    tasks: list[str] = Field(default_factory=list)
    rejoin: bool = False
    reuse_existing: bool = True
    cold_spawn: bool = False
    timeout_sec: float | None = Field(default=None, gt=0, le=86400)
    max_timeout_sec: float | None = Field(default=None, gt=0, le=86400)
    idle_timeout_sec: float | None = Field(default=None, gt=0, le=86400)
    compact_response: bool = False
    members: list[SwarmMemberBatchItem] = Field(default_factory=list, max_length=16)
    force: bool = False
    preferred_node: str | None = Field(default=None, max_length=64)
    added_by: str = Field(default="coordinator", max_length=24)
    coordinator_epoch: int | None = Field(default=None, ge=1)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not v:
            return ""
        cleaned = validate_swarm_identifier(v, "member name")
        if cleaned == "all":
            raise ValueError("成员名称不能使用保留字 'all'")
        return cleaned

    @model_validator(mode="after")
    def _validate_single_or_batch(self) -> SwarmMemberAddRequest:
        if not self.members and not self.name:
            raise ValueError("必须提供成员 name 或非空 members 批量列表")
        return self

    @field_validator("owned_paths")
    @classmethod
    def _check_paths(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        for item in values:
            norm = normalize_swarm_owned_path(item)
            if norm not in out:
                out.append(norm)
        return out

    @field_validator("channels")
    @classmethod
    def _check_channels(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        for ch in values:
            norm = validate_swarm_identifier(ch, "channel")
            if norm not in out:
                out.append(norm)
        return out


class SwarmMemberUpdateRequest(BaseModel):
    action: Literal["update", "model", "kill"] = "update"
    state: SwarmMemberState | None = None
    block_reason: SwarmBlockReason | None = None
    clear_block: bool = False
    provider_model: str | None = Field(default=None, max_length=128)
    reasoning_effort: str | None = Field(default=None, max_length=24)
    agent_kind: AgentKind | None = None
    driver: SwarmMemberDriver | None = None
    driver_session_id: str | None = Field(default=None, max_length=256)
    worktree_path: str | None = Field(default=None, max_length=512)
    branch_name: str | None = Field(default=None, max_length=160)
    head_commit: str | None = Field(default=None, max_length=64)
    merged_commit: str | None = Field(default=None, max_length=64)
    last_seen_seq: int | None = Field(default=None, ge=0)
    force: bool = False
    reason: str = Field(default="", max_length=256)
    task_id: str | None = Field(default=None, max_length=64)
    actor: str = Field(default="", max_length=64)
    coordinator_epoch: int | None = Field(default=None, ge=1)


class SwarmMemberActionRequest(BaseModel):
    action: Literal[
        "wake",
        "stop",
        "kill",
        "switch_model",
        "refresh_diff",
        "approve_merge",
        "clear_block",
    ]
    provider_model: str | None = Field(default=None, max_length=128)
    reasoning_effort: str | None = Field(default=None, max_length=24)
    prompt: str = Field(default="", max_length=16384)
    timeout_sec: float | None = Field(default=None, gt=0, le=86400)
    max_timeout_sec: float | None = Field(default=None, gt=0, le=86400)
    idle_timeout_sec: float | None = Field(default=None, gt=0, le=86400)
    force: bool = False
    reason: str = Field(default="", max_length=256)
    coordinator_epoch: int | None = Field(default=None, ge=1)


class SwarmPostRequest(BaseModel):
    author: str = Field(default="coordinator", min_length=1, max_length=64)
    channel: str = Field(default="main", min_length=1, max_length=24)
    text: str = Field(min_length=1, max_length=32768)
    kind: Literal[
        "post", "brief", "checkpoint", "done", "stall", "alert", "decision", "epoch", "system"
    ] = "post"
    meta: dict[str, Any] = Field(default_factory=dict)
    coordinator_epoch: int | None = Field(default=None, ge=1)
    task_id: str | None = Field(default=None, max_length=64)

    @field_validator("channel")
    @classmethod
    def _check_post_channel(cls, v: str) -> str:
        return validate_swarm_identifier(v, "channel")


class SwarmWaitRequest(BaseModel):
    member_name: str = Field(default="coordinator", min_length=1, max_length=24)
    since: int = Field(default=0, ge=0)
    mentions_only: bool = True
    channel: str | None = Field(default=None, max_length=24)
    timeout_sec: float = Field(default=25.0, ge=0.0, le=25.0)
    max_bytes: int = Field(default=24576, ge=1024, le=524288)
    full: bool = False
    coordinator_epoch: int | None = Field(default=None, ge=1)


class SwarmCompactRequest(BaseModel):
    summary: str = Field(min_length=1, max_length=16384)
    channel: str = Field(default="main", min_length=1, max_length=24)
    author: str = Field(default="coordinator", min_length=1, max_length=64)
    coordinator_epoch: int | None = Field(default=None, ge=1)

    @field_validator("channel")
    @classmethod
    def _check_compact_channel(cls, v: str) -> str:
        return validate_swarm_identifier(v, "channel")


SwarmTakeoverMode = Literal["auto", "never", "takeover"]


class SwarmWorkgroupJoinRequest(BaseModel):
    swarm_id: str | None = Field(default=None, max_length=64)
    query: str = Field(default="", max_length=200)
    project: str = Field(default="", max_length=128)
    repo_root: str = Field(default="", max_length=512)
    name: str | None = Field(default=None, max_length=64)
    from_member: str | None = Field(default=None, max_length=24)
    claim_epoch: int | None = Field(default=None, ge=1)
    role: SwarmMemberRole = "verifier"
    agent_kind: AgentKind = "codex"
    provider_model: str = Field(default="", max_length=128)
    owned_paths: list[str] = Field(default_factory=list)
    channels: list[str] = Field(default_factory=list)
    intro: str = Field(default="", max_length=8192)
    announce: bool = True
    as_coordinator: bool = False
    takeover_mode: SwarmTakeoverMode = "auto"
    takeover: bool | None = None
    force: bool = False


class SwarmCoordinatorTakeoverRequest(BaseModel):
    from_member: str | None = Field(default=None, max_length=24)
    node_id: str | None = Field(default=None, max_length=64)
    agent_kind: AgentKind = "codex"
    provider_model: str = Field(default="", max_length=128)
    force: bool = False
    reason: str = Field(default="", max_length=256)


class SwarmArtifactPushRequest(BaseModel):
    task_id: str | None = Field(default=None, max_length=64)
    head_commit: str | None = Field(default=None, max_length=64)
    branch_name: str | None = Field(default=None, max_length=160)
    worktree_path: str | None = Field(default=None, max_length=512)
    changed_files: list[str] = Field(default_factory=list)
    diff_stat: dict[str, Any] = Field(default_factory=dict)
    diff_patch: str = Field(default="", max_length=65536)
    log_tail: list[str] = Field(default_factory=list)
    state: SwarmMemberState | None = None
    block_reason: SwarmBlockReason | None = None


class SwarmDaemonPollRequest(BaseModel):
    timeout_sec: float = Field(default=20.0, ge=0.0, le=25.0)
    active_members: list[dict[str, Any]] = Field(default_factory=list)
    catalog: list[NodeModelCatalogItemIn] | None = None
    paseo_ready: bool | None = None
    local_repos: list[str] | None = None
    daemon_version: str = Field(default="", max_length=64)


AiQuotaState = Literal["ready", "low_quota", "exhausted", "paused", "stale", "unknown"]
AiQuotaAlertLevel = Literal["ok", "warn", "crit", "nodata"]


class AiQuotaWindowIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=128)
    short_label: str = Field(default="", max_length=32)
    window_mins: int | None = Field(default=None, ge=0, le=525600)
    remaining_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    used_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    reset_at: int | None = None
    disabled: bool = False
    group_name: str = Field(default="", max_length=128)


class AiQuotaBalanceIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=128)
    remaining: float = 0.0
    unit: str = Field(default="credits", max_length=32)


class AiQuotaDailyPointIn(BaseModel):
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    tokens: int = Field(default=0, ge=0)


class AiQuotaNodeAccountItemIn(BaseModel):
    account_id: str = Field(default="", max_length=128)
    provider: str = Field(min_length=1, max_length=64)
    node_id: str = Field(default="", max_length=64)
    label: str = Field(default="", max_length=128)
    plan: str = Field(default="", max_length=64)
    state: str = Field(default="ready", max_length=32)
    windows: list[AiQuotaWindowIn] = Field(default_factory=list)
    balances: list[AiQuotaBalanceIn] = Field(default_factory=list)
    daily: list[AiQuotaDailyPointIn] = Field(default_factory=list)
    lifetime_tokens: int | None = Field(default=None, ge=0)
    default_enabled: bool = True
    paseo_ready: bool | None = None
    cli_ready: bool = True
    source: str = Field(default="local", max_length=64)
    note: str | None = Field(default=None, max_length=256)
    checked_at: int | None = None


class AiQuotaSyncRequest(BaseModel):
    items: list[AiQuotaNodeAccountItemIn] = Field(default_factory=list)
    source: str = Field(default="daemon", max_length=64)


class SwarmTaskProgressRequest(BaseModel):
    state: Literal["spawning", "working", "stopping", "killing"] = "working"
    driver: SwarmMemberDriver | None = None
    driver_session_id: str | None = Field(default=None, max_length=256)
    worktree_path: str | None = Field(default=None, max_length=512)
    branch_name: str | None = Field(default=None, max_length=160)
    head_commit: str | None = Field(default=None, max_length=64)


class SwarmTaskResultRequest(BaseModel):
    status: Literal["succeeded", "failed"]
    message: str = Field(default="", max_length=1024)
    driver: SwarmMemberDriver | None = None
    driver_session_id: str | None = Field(default=None, max_length=256)
    worktree_path: str | None = Field(default=None, max_length=512)
    branch_name: str | None = Field(default=None, max_length=160)
    head_commit: str | None = Field(default=None, max_length=64)
    merged_commit: str | None = Field(default=None, max_length=64)
    last_seen_seq: int | None = Field(default=None, ge=0)
    member_state: SwarmMemberState | None = None
    block_reason: SwarmBlockReason | None = None
    data: dict[str, Any] = Field(default_factory=dict)
