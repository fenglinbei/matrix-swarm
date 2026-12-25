import type { AiQuotaRoleRecommendation } from '../components/quotas/types';

export type {
  AiQuotaAccountCard,
  AiQuotaAlertLevel,
  AiQuotaAlternative,
  AiQuotaAvoidedNode,
  AiQuotaBalance,
  AiQuotaDailyPoint,
  AiQuotaFamily,
  AiQuotaNodeBinding,
  AiQuotaOverviewResponse,
  AiQuotaOverviewSummary,
  AiQuotaRefreshResponse,
  AiQuotaRoleRecommendation,
  AiQuotaState,
  AiQuotaWindow,
} from '../components/quotas/types';

export type NodeRole = 'compute' | 'workstation' | 'cloud';
export type NodeOs = 'linux' | 'macos' | 'windows';
export type NodeArch = 'x86_64' | 'arm64' | 'aarch64';
export type NodeStatus = 'online' | 'stale' | 'sleeping' | 'offline' | 'unknown';
export type AlertSeverity = 'crit' | 'warn' | 'info';
export type AlertStatus = 'firing' | 'acked' | 'resolved';
export type MetricsWindow = '15m' | '1h' | '6h' | '24h' | '7d';

export type AuthMode = 'local' | 'token' | 'proxy';

export interface AuthSessionResponse {
  authenticated: boolean;
  auth_mode: AuthMode;
  user_email: string;
  auth_user?: string | null;
  csrf_token?: string | null;
  login_url?: string | null;
}

export interface HostIps {
  lan?: string | null;
  tailscale?: string | null;
  public?: string | null;
}

export interface HostInfo {
  hostname: string;
  os: NodeOs;
  os_version?: string | null;
  kernel?: string | null;
  arch: string;
  cpu_model?: string | null;
  cpu_cores_logical?: number | null;
  uptime_sec?: number | null;
  ips?: HostIps | null;
}

export interface CpuMetrics {
  usage_pct: number;
  load_1?: number | null;
  load_5?: number | null;
  load_15?: number | null;
  temp_c?: number | null;
}

export interface MemoryMetrics {
  total_bytes: number;
  used_bytes: number;
  cached_bytes?: number | null;
  usage_pct: number;
  swap_total_bytes?: number | null;
  swap_used_bytes?: number | null;
  pressure_level?: 'nominal' | 'warn' | 'critical' | null;
}

export interface DiskMetrics {
  mount: string;
  fs?: string | null;
  total_bytes: number;
  used_bytes: number;
  usage_pct: number;
  inode_pct?: number | null;
  read_bps?: number | null;
  write_bps?: number | null;
}

export interface NetworkMetrics {
  rx_bytes_per_sec: number;
  tx_bytes_per_sec: number;
  tcp_connections?: number | null;
  process_count?: number | null;
}

export interface GpuProcess {
  pid: number;
  name: string;
  command: string;
  user: string;
  mem_mb: number;
  gpu_pct?: number | null;
  elapsed_sec?: number | null;
  cwd?: string | null;
  log_path?: string | null;
  log_tail?: string[];
}

export interface GpuMetrics {
  index: number;
  vendor: string;
  name: string;
  util_pct: number;
  mem_used_mb: number;
  mem_total_mb: number;
  temp_c?: number | null;
  power_w?: number | null;
  power_limit_w?: number | null;
  fan_pct?: number | null;
  sm_clock_mhz?: number | null;
  mem_clock_mhz?: number | null;
  pcie_gen?: number | null;
  pcie_width?: number | null;
  ecc_errors?: number | null;
  processes?: GpuProcess[];
}

export interface SensorTemp {
  label: string;
  temp_c: number;
  crit_c?: number | null;
}

export interface SensorFan {
  label: string;
  rpm: number;
}

export interface SensorsMetrics {
  temperatures?: SensorTemp[];
  fans?: SensorFan[];
  power_w?: number | null;
  thermal_state?: 'Nominal' | 'Fair' | 'Serious' | 'Critical' | null;
}

export interface BatteryMetrics {
  present: boolean;
  percent: number;
  status: string;
  ac_plugged?: boolean | null;
  power_w?: number | null;
  time_remaining_min?: number | null;
  cycle_count?: number | null;
  health_pct?: number | null;
  design_wh?: number | null;
  full_wh?: number | null;
}

export interface MetricsPayload {
  agent_version?: string;
  timestamp: number;
  host?: HostInfo | null;
  cpu: CpuMetrics;
  memory: MemoryMetrics;
  disks?: DiskMetrics[];
  network?: NetworkMetrics | null;
  gpus?: GpuMetrics[];
  sensors?: SensorsMetrics | null;
  battery?: BatteryMetrics | null;
}

export interface AlertEvent {
  id: string | number;
  node_id: string;
  node_name?: string | null;
  slot_code?: string | null;
  rule_id?: string | number | null;
  metric: string;
  severity: AlertSeverity;
  status: AlertStatus;
  message: string;
  current_value?: number | null;
  threshold_value?: number | null;
  started_at: number;
  resolved_at?: number | null;
  acked_at?: number | null;
  silenced_until?: number | null;
}

export interface OverviewNode {
  id: string;
  slot_code: string;
  display_name: string;
  role: NodeRole;
  os: NodeOs;
  arch: string;
  hostname?: string | null;
  ip?: string | null;
  agent_version?: string | null;
  status: NodeStatus;
  last_seen_at?: number | null;
  last_event?: string | null;
  last_event_at?: number | null;
  sleep_alert_hours?: number | null;
  token_prefix?: string | null;
  metrics?: MetricsPayload | null;
  sparkline_cpu?: number[];
  gpu_heatmap?: Array<Array<number | null>>;
  disk_forecast_days?: Record<string, number | null>;
  active_alerts?: AlertEvent[];
}

export interface ClusterSummary {
  total_nodes: number;
  online_nodes: number;
  sleeping_nodes: number;
  offline_nodes: number;
  stale_nodes: number;
  total_gpus: number;
  avg_gpu_util_pct: number | null;
  vram_used_gb: number | null;
  vram_total_gb: number | null;
  avg_cpu_pct: number | null;
  cpu_sparkline: number[];
  mem_used_gb: number | null;
  mem_total_gb: number | null;
  peak_temp_c: number | null;
  peak_temp_node: string | null;
  peak_temp_source: string | null;
  active_crit_alerts: number;
  active_warn_alerts: number;
  active_swarms_count?: number;
  working_swarm_agents_count?: number;
  blocked_swarm_alerts_count?: number;
}

export interface OverviewResponse {
  server_time: number;
  user_email: string;
  latest_agent_version: string;
  cluster: ClusterSummary;
  nodes: OverviewNode[];
}

export interface MetricPoint {
  ts: number;
  cpu_pct: number | null;
  cpu_min?: number | null;
  cpu_max?: number | null;
  load_1?: number | null;
  mem_used_bytes?: number | null;
  mem_cached_bytes?: number | null;
  mem_total_bytes?: number | null;
  swap_used_bytes?: number | null;
  net_rx_bps?: number | null;
  net_tx_bps?: number | null;
  cpu_temp_c?: number | null;
  gpu_utils?: Array<number | null>;
  gpu_vram_gb?: Array<number | null>;
  gpu_temps?: Array<number | null>;
  battery_pct?: number | null;
  battery_charging?: boolean | null;
  power_w?: number | null;
}

export interface StatusInterval {
  status: string;
  start_ts: number;
  end_ts: number;
}

export interface NodeMetricsResponse {
  node_id: string;
  window: MetricsWindow;
  resolution: string;
  points: MetricPoint[];
  intervals: StatusInterval[];
  disk_forecast_days?: Record<string, number | null>;
}

export interface CreateNodePayload {
  id: string;
  display_name: string;
  role: NodeRole;
  os: NodeOs;
  arch: string;
  sleep_alert_hours?: number | null;
}

export interface CreateNodeResponse {
  node: OverviewNode;
  token: string;
}

export interface RotateTokenResponse {
  node_id: string;
  token: string;
  token_prefix: string;
}

export type AgentKind = 'antigravity' | 'claude' | 'codex' | 'human' | 'cli';
export type LeaseStatus = 'active' | 'released' | 'expired' | 'force_released';

export interface LeaseRecord {
  lease_id: string;
  resource_key: string;
  target_node: string;
  caller_node: string;
  holder: string;
  agent_kind: AgentKind | string;
  project: string;
  task: string;
  pid?: number | null;
  status: LeaseStatus | string;
  ttl_sec: number;
  acquired_at: number;
  heartbeat_at: number;
  expires_at: number;
  released_at?: number | null;
  remaining_sec: number;
  meta?: Record<string, unknown>;
}

export interface LeaseListResponse {
  server_time: number;
  leases: LeaseRecord[];
}

export type GpuLeaseAvailability =
  | 'FREE'
  | 'LEASED'
  | 'UNLEASED_BUSY'
  | 'BOOKED_EXTERNAL'
  | 'OFFLINE';

export interface LeaseOverviewGpu {
  index: number;
  resource_key: string;
  name?: string | null;
  util_pct?: number | null;
  mem_used_mb: number;
  mem_total_mb: number;
  processes?: GpuProcess[];
  lease?: LeaseRecord | null;
  availability: GpuLeaseAvailability | string;
}

export interface LeaseOverviewNode {
  id: string;
  slot_code: string;
  display_name: string;
  role: NodeRole;
  status: NodeStatus;
  last_seen_at?: number | null;
  cpu_pct?: number | null;
  mem_used_gb?: number | null;
  mem_total_gb?: number | null;
  gpus: LeaseOverviewGpu[];
  node_leases: LeaseRecord[];
}

export interface LeaseOverviewResponse {
  server_time: number;
  active_leases: LeaseRecord[];
  nodes: LeaseOverviewNode[];
}

export type SwarmStatus = 'active' | 'paused' | 'completed' | 'archived';
export type SwarmMergePolicy = 'coordinator' | 'human_approve';
export type SwarmModelRouting = 'hetero-review' | 'uniform' | 'manual';
export type SwarmModelFamily = 'gemini' | 'claude' | 'codex' | 'other';
export type SwarmMemberState =
  | 'spawning'
  | 'waiting'
  | 'working'
  | 'blocked'
  | 'stopped'
  | 'merging'
  | 'killed';
export type SwarmMemberDriver = 'auto' | 'attach' | 'paseo' | 'cli' | 'agy_ls' | 'web';
export type SwarmMemberRole =
  | 'coordinator'
  | 'author'
  | 'sub-author'
  | 'verifier'
  | 'visual-verifier'
  | 'researcher';
export type SwarmWorkspaceMode = 'inherit' | 'worktree' | 'branch';
export type SwarmBlockReason =
  | 'quota'
  | 'decision'
  | 'merge_review'
  | 'out_of_scope'
  | 'error'
  | null;

export interface NodeModelCatalogItem {
  node_id: string;
  provider: string;
  family: SwarmModelFamily;
  driver: SwarmMemberDriver;
  default_model: string;
  models: string[];
  status: 'available' | 'quota_exhausted' | 'unavailable';
  quota_note?: string | null;
  updated_at: number;
}

export interface SwarmSummary {
  swarm_id: string;
  title: string;
  project: string;
  repo_root: string;
  home_node: string;
  base_branch: string;
  base_commit: string;
  merge_policy: SwarmMergePolicy;
  model_routing: SwarmModelRouting;
  status: SwarmStatus;
  head_seq: number;
  compact_seq?: number;
  coordinator_epoch?: number;
  last_activity_at: number;
  last_stall_seq: number;
  created_by: string;
  created_at: number;
  closed_at?: number | null;
  member_count?: number;
  working_count?: number;
  blocked_count?: number;
}

export interface SwarmChannel {
  swarm_id: string;
  channel: string;
  topic: string;
  archived: boolean;
  created_by: string;
  created_at: number;
  subscribers?: string[];
  subscriber_count?: number;
}

export interface SwarmDiffFileStat {
  path: string;
  additions: number;
  deletions: number;
  untracked?: boolean;
}

export interface SwarmDiffStat {
  files_count?: number;
  insertions?: number;
  deletions?: number;
  files?: SwarmDiffFileStat[];
  changed_files?: string[];
  diff_truncated?: boolean;
  oversize_files?: string[];
  sensitive_redacted?: string[];
}

export interface SwarmMember {
  swarm_id: string;
  name: string;
  node_id: string;
  agent_kind: string;
  driver: SwarmMemberDriver;
  provider_model: string;
  model_family: SwarmModelFamily;
  role: SwarmMemberRole;
  workspace_mode: SwarmWorkspaceMode;
  worktree_path?: string | null;
  branch_name?: string | null;
  base_commit?: string | null;
  head_commit?: string | null;
  merged_commit?: string | null;
  owned_paths: string[];
  channels: string[];
  lease_ids: string[];
  driver_session_id?: string | null;
  state: SwarmMemberState;
  block_reason?: SwarmBlockReason;
  last_seen_seq: number;
  heartbeat_at: number;
  diff_stat: SwarmDiffStat;
  has_diff: boolean;
  diff_patch?: string;
  out_of_scope_files: string[];
  log_tail: string[];
  added_by: string;
  created_at: number;
  updated_at: number;
}

export interface SwarmMessage {
  swarm_id: string;
  seq: number;
  channel: string;
  author: string;
  kind: string;
  tag?: string | null;
  mentions: string[];
  refs: number[];
  body: string;
  meta: Record<string, unknown>;
  created_at: number;
}

export interface SwarmTaskItem {
  task_id: string;
  swarm_id: string;
  target_node: string;
  member_name: string;
  action: string;
  params: Record<string, unknown>;
  status: string;
  result: Record<string, unknown>;
  created_at: number;
  started_at?: number | null;
  finished_at?: number | null;
  expires_at: number;
}

export interface SwarmCoordinatorPresence {
  epoch: number;
  status: 'listening' | 'recent' | 'pending_attach' | 'stale' | string;
  is_online: boolean;
  listening: boolean;
  pending_attach?: boolean;
  pending_from?: string | null;
  heartbeat_at: number;
  idle_sec: number;
  active_ttl_sec: number;
  node_id: string;
  agent_kind: string;
  provider_model: string;
}

export interface SwarmDetailResponse {
  swarm: SwarmSummary;
  coordinator_presence?: SwarmCoordinatorPresence;
  channels: SwarmChannel[];
  members: SwarmMember[];
  messages: SwarmMessage[];
  tasks: SwarmTaskItem[];
  available_models: NodeModelCatalogItem[];
  quota_recommendations?: AiQuotaRoleRecommendation[];
  assignment_summary?: Record<string, unknown>;
}

export interface SwarmListResponse {
  server_time: number;
  swarms: SwarmSummary[];
}

export interface SwarmEventFrame {
  type: 'swarm_event';
  event:
    | 'post'
    | 'member_state'
    | 'artifact'
    | 'swarm_status'
    | 'task_update'
    | 'catalog_update'
    | 'quota_update';
  swarm_id: string;
  server_time: number;
  data: {
    message?: SwarmMessage;
    member?: SwarmMember;
    swarm?: SwarmSummary;
    coordinator_presence?: SwarmCoordinatorPresence;
    task?: SwarmTaskItem;
    models?: NodeModelCatalogItem[];
    node_id?: string;
    swarm_completed?: boolean;
    entered_merge_review?: boolean;
    source_seq?: number;
    [key: string]: unknown;
  };
}

export type WsServerFrame =
  | { type: 'snapshot'; data: OverviewResponse }
  | { type: 'metrics_tick'; node_id: string; server_time: number; node: OverviewNode; cluster: ClusterSummary }
  | { type: 'node_status'; node_id: string; status: NodeStatus; server_time: number; cluster: ClusterSummary }
  | { type: 'alert_event'; alert: AlertEvent; cluster: ClusterSummary }
  | SwarmEventFrame
  | { type: 'pong'; ts: number; server_time: number };
