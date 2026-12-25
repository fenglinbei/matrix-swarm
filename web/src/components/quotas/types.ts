// AI subscription quota console — wire contract for /api/v1/quotas/*.
// Timestamps are unix seconds; percentages are 0-100.

export type AiQuotaAlertLevel = 'ok' | 'warn' | 'crit' | 'nodata';

export type AiQuotaState = 'ready' | 'low_quota' | 'exhausted' | 'paused' | 'stale' | 'unknown';

export type AiQuotaFamily = 'gemini' | 'claude' | 'codex' | 'other';

export interface AiQuotaWindow {
  id: string;
  label: string;
  short_label: string;
  window_mins: number | null;
  remaining_pct: number | null;
  used_pct: number | null;
  reset_at: number | null;
  disabled: boolean;
  group_name: string;
}

export interface AiQuotaBalance {
  id: string;
  label: string;
  remaining: number;
  unit: string;
}

export interface AiQuotaDailyPoint {
  day: string;
  tokens: number;
}

export interface AiQuotaNodeBinding {
  node_id: string;
  provider: string;
  account_id: string;
  paseo_ready: boolean;
  cli_ready: boolean;
  daemon_online: boolean;
  node_online: boolean;
  node_state: string;
  note: string | null;
  updated_at: number;
}

export interface AiQuotaAccountCard {
  account_id: string;
  provider: string;
  family: AiQuotaFamily;
  label: string;
  plan: string;
  state: AiQuotaState;
  alert_level: AiQuotaAlertLevel;
  effective_remaining_pct: number | null;
  nearest_reset_at: number | null;
  windows: AiQuotaWindow[];
  balances: AiQuotaBalance[];
  daily: AiQuotaDailyPoint[];
  lifetime_tokens: number | null;
  default_enabled: boolean;
  bound_nodes: AiQuotaNodeBinding[];
  source: string;
  checked_at: number;
  updated_at: number;
}

export interface AiQuotaAvoidedNode {
  node_id: string;
  reason: string;
  remaining_pct: number | null;
}

export interface AiQuotaAlternative {
  node_id: string;
  provider_model: string;
  reasoning_effort?: string | null;
  driver: string;
  account_label: string | null;
  remaining_pct: number | null;
}

export interface AiQuotaRoleRecommendation {
  role: string;
  role_label: string;
  recommended_node: string | null;
  recommended_model: string;
  reasoning_effort?: string | null;
  recommended_driver: string;
  account_label: string | null;
  remaining_pct: number | null;
  nearest_reset_at: number | null;
  reason: string;
  avoided_nodes: AiQuotaAvoidedNode[];
  alternatives: AiQuotaAlternative[];
}

export interface AiQuotaOverviewSummary {
  total_accounts: number;
  enabled_accounts: number;
  ready_accounts: number;
  low_quota_accounts: number;
  exhausted_accounts: number;
  paused_accounts: number;
  min_core_remaining_pct: number | null;
  alert_level: AiQuotaAlertLevel;
  last_synced_at: number | null;
}

export interface AiQuotaOverviewResponse {
  server_time: number;
  summary: AiQuotaOverviewSummary;
  accounts: AiQuotaAccountCard[];
  node_bindings: AiQuotaNodeBinding[];
  recommendations: AiQuotaRoleRecommendation[];
  recommendations_markdown: string;
}

export interface AiQuotaRefreshResponse {
  ok: boolean;
  dispatched_nodes: string[];
  server_time: number;
}
