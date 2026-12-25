import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowRight,
  Bot,
  Clipboard,
  Coins,
  Cpu,
  Gauge,
  RefreshCw,
  ShieldAlert,
  Users,
} from 'lucide-react';
import { api } from '../../api/client';
import type { OverviewNode } from '../../types/telemetry';
import { EM_DASH, THIN_SPACE, formatDateTimeShort, formatRelativeAge } from '../../utils/format';
import type {
  AiQuotaAccountCard,
  AiQuotaAlertLevel,
  AiQuotaDailyPoint,
  AiQuotaFamily,
  AiQuotaNodeBinding,
  AiQuotaOverviewResponse,
  AiQuotaOverviewSummary,
  AiQuotaRefreshResponse,
  AiQuotaRoleRecommendation,
  AiQuotaState,
  AiQuotaWindow,
} from './types';

type ToastTone = 'info' | 'ok' | 'warn' | 'crit';
type NavTarget = 'swarm' | 'nodes';

export interface QuotaConsoleViewProps {
  nodes: OverviewNode[];
  onNavigateView?: (view: NavTarget) => void;
  onToast: (msg: string, tone?: ToastTone) => void;
  onSummaryChange?: (summary: AiQuotaOverviewSummary) => void;
  fetchOverview?: () => Promise<AiQuotaOverviewResponse>;
  triggerRefresh?: () => Promise<AiQuotaRefreshResponse>;
}

/* ------------------------------------------------------------------ */
/* Defaults & helpers                                                  */
/* ------------------------------------------------------------------ */

const POLL_INTERVAL_MS = 60_000;
const REFETCH_DELAYS_MS = [2_000, 5_000];
const CLOCK_TICK_MS = 15_000;
/** Below this remaining % a node/account is auto-avoided by swarm routing. */
const AVOID_PCT = 3;
const WARN_PCT = 15;

async function defaultFetchOverview(): Promise<AiQuotaOverviewResponse> {
  return api.getAiQuotaOverview();
}

async function defaultTriggerRefresh(): Promise<AiQuotaRefreshResponse> {
  return api.refreshAiQuotas();
}

function errMsg(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

function isNum(v: number | null | undefined): v is number {
  return v != null && !Number.isNaN(v);
}

function fmtPct(v: number | null | undefined, digits = 1): string {
  if (!isNum(v)) return EM_DASH;
  return `${v.toFixed(v >= 99.95 || v === 0 ? 0 : digits)}%`;
}

/** High-contrast WCAG AA text colour for a *remaining* percentage (higher is better). */
function remainingColor(pct: number | null | undefined): string {
  if (!isNum(pct)) return 'var(--mx-text-tertiary)';
  if (pct < AVOID_PCT) return 'var(--mx-crit-text)';
  if (pct < WARN_PCT) return 'var(--mx-warn-text)';
  return 'var(--mx-ok-text)';
}

/** Graphical bar fill colour for a *remaining* percentage. */
function remainingBarColor(pct: number | null | undefined): string {
  if (!isNum(pct)) return 'var(--mx-text-tertiary)';
  if (pct < AVOID_PCT) return 'var(--mx-crit)';
  if (pct < WARN_PCT) return 'var(--mx-warn)';
  return 'var(--mx-ok)';
}

function alertColor(level: AiQuotaAlertLevel | 'ok' | 'warn' | 'crit'): string {
  switch (level) {
    case 'crit':
      return 'var(--mx-crit-text)';
    case 'warn':
      return 'var(--mx-warn-text)';
    case 'nodata':
      return 'var(--mx-text-tertiary)';
    default:
      return 'var(--mx-ok-text)';
  }
}

function alertTint(level: AiQuotaAlertLevel): string {
  switch (level) {
    case 'crit':
      return 'var(--mx-crit-tint)';
    case 'warn':
      return 'var(--mx-warn-tint)';
    case 'nodata':
      return 'var(--mx-surface-inset)';
    default:
      return 'var(--mx-ok-tint)';
  }
}

const STATE_META: Record<AiQuotaState, { label: string; level: AiQuotaAlertLevel }> = {
  ready: { label: '就绪', level: 'ok' },
  low_quota: { label: '额度偏低', level: 'warn' },
  exhausted: { label: '已耗尽', level: 'crit' },
  paused: { label: '已暂停', level: 'nodata' },
  stale: { label: '数据过期', level: 'warn' },
  unknown: { label: '未知', level: 'nodata' },
};

const FAMILY_META: Record<AiQuotaFamily, { label: string; color: string }> = {
  gemini: { label: 'Gemini', color: 'var(--mx-gpu-0)' },
  claude: { label: 'Claude', color: 'var(--mx-gpu-1)' },
  codex: { label: 'Codex', color: 'var(--mx-gpu-2)' },
  other: { label: 'Other', color: 'var(--mx-gpu-3)' },
};
const FAMILY_ORDER: AiQuotaFamily[] = ['gemini', 'claude', 'codex', 'other'];

/** Countdown until `ts` (unix sec) relative to `nowSec`. */
function formatCountdown(ts: number | null | undefined, nowSec: number): string {
  if (!ts) return EM_DASH;
  const diff = Math.floor(ts - nowSec);
  if (diff <= 0) return '待重置';
  const d = Math.floor(diff / 86400);
  const h = Math.floor((diff % 86400) / 3600);
  const m = Math.floor((diff % 3600) / 60);
  if (d > 0) return `${d}d${THIN_SPACE}${h}h`;
  if (h > 0) return `${h}h${THIN_SPACE}${String(m).padStart(2, '0')}m`;
  return `${Math.max(1, m)}m`;
}

function formatTokens(n: number | null | undefined): string {
  if (!isNum(n)) return EM_DASH;
  const abs = Math.abs(n);
  if (abs < 1_000) return `${Math.round(n)}`;
  if (abs < 1_000_000) return `${(n / 1_000).toFixed(abs < 10_000 ? 1 : 0)}K`;
  if (abs < 1_000_000_000) return `${(n / 1_000_000).toFixed(abs < 10_000_000 ? 2 : 1)}M`;
  return `${(n / 1_000_000_000).toFixed(2)}B`;
}

function formatBalance(v: number): string {
  if (!Number.isFinite(v)) return EM_DASH;
  if (Math.abs(v) >= 1000) return Math.round(v).toLocaleString('en-US');
  return Number.isInteger(v) ? String(v) : v.toFixed(2);
}

async function copyText(text: string): Promise<void> {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', '');
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  try {
    if (!document.execCommand('copy')) throw new Error('copy command rejected');
  } finally {
    document.body.removeChild(ta);
  }
}

function extractModelTierBadge(model: string, explicitTier?: string | null): { displayModel: string; tier: string | null } {
  const raw = (model || '').trim();
  if (!raw) return { displayModel: EM_DASH, tier: null };
  if (raw.includes('@')) {
    const idx = raw.lastIndexOf('@');
    return {
      displayModel: raw.slice(0, idx),
      tier: (explicitTier || raw.slice(idx + 1)).toUpperCase(),
    };
  }
  const slugMatch = raw.match(/-(xhigh|high|medium|low|max|ultra)$/i);
  if (slugMatch) {
    return {
      displayModel: raw,
      tier: (explicitTier || slugMatch[1]).toUpperCase(),
    };
  }
  return {
    displayModel: raw,
    tier: explicitTier ? explicitTier.toUpperCase() : null,
  };
}

function buildFallbackMarkdown(recs: AiQuotaRoleRecommendation[]): string {
  const lines = [
    '| 角色 | 推荐节点 | 模型 | 驱动 | 账号 | 剩余 | 理由 |',
    '| --- | --- | --- | --- | --- | --- | --- |',
  ];
  for (const r of recs) {
    lines.push(
      `| ${r.role_label || r.role} | ${r.recommended_node ?? EM_DASH} | ${r.recommended_model} | ${
        r.recommended_driver
      } | ${r.account_label ?? EM_DASH} | ${fmtPct(r.remaining_pct)} | ${r.reason.replace(/\|/g, '/')} |`
    );
  }
  return lines.join('\n');
}

/** Binding is usable when the node is up and at least one driver is ready. */
function bindingHealth(b: AiQuotaNodeBinding): AiQuotaAlertLevel {
  if (!b.node_online) return 'crit';
  if (!b.daemon_online || (!b.paseo_ready && !b.cli_ready)) return 'warn';
  return 'ok';
}

/* ------------------------------------------------------------------ */
/* Small presentational pieces                                         */
/* ------------------------------------------------------------------ */

const Chip: React.FC<{
  color: string;
  bg?: string;
  title?: string;
  dot?: boolean;
  children: React.ReactNode;
}> = ({ color, bg, title, dot = false, children }) => (
  <span
    className="mx-mono text-[10.5px] px-1.5 py-[1px] rounded-[2px] inline-flex items-center gap-1 shrink-0 whitespace-nowrap"
    style={{ color, backgroundColor: bg ?? 'var(--mx-surface-inset)' }}
    title={title}
  >
    {dot && <span className="w-1.5 h-1.5 rounded-full" style={{ backgroundColor: color }} />}
    {children}
  </span>
);

const SectionHeader: React.FC<{
  icon: React.ReactNode;
  title: string;
  sub?: string;
  right?: React.ReactNode;
}> = ({ icon, title, sub, right }) => (
  <div className="flex flex-wrap items-end justify-between gap-2">
    <div className="min-w-0">
      <div className="flex items-center gap-1.5">
        <span style={{ color: 'var(--mx-text-secondary)' }}>{icon}</span>
        <h2 className="text-[13px] font-semibold tracking-tight" style={{ color: 'var(--mx-text-primary)' }}>
          {title}
        </h2>
      </div>
      {sub && (
        <p className="mx-mono text-[11px] mt-0.5" style={{ color: 'var(--mx-text-tertiary)' }}>
          {sub}
        </p>
      )}
    </div>
    {right && <div className="flex items-center gap-1.5">{right}</div>}
  </div>
);

const ghostBtnClass =
  'h-7 px-2.5 rounded-[4px] border mx-mono text-[11.5px] flex items-center gap-1.5 transition-colors hover:border-[var(--mx-accent)] disabled:opacity-50';
const ghostBtnStyle: React.CSSProperties = {
  backgroundColor: 'var(--mx-surface)',
  borderColor: 'var(--mx-border-default)',
  color: 'var(--mx-text-primary)',
};

/**
 * Remaining-quota bar. Unlike TickedBar (used% with 80/90 thresholds) this
 * marks the 3% auto-avoid line and the 15% low-quota line.
 */
const RemainingBar: React.FC<{ pct: number | null; disabled?: boolean }> = ({ pct, disabled = false }) => {
  const has = isNum(pct) && !disabled;
  const clamped = has ? Math.max(0, Math.min(100, pct)) : 0;
  return (
    <div className="mx-bar-track" style={disabled ? { opacity: 0.45 } : undefined}>
      {has && (
        <div
          className="mx-bar-fill"
          style={{ width: `${clamped.toFixed(1)}%`, backgroundColor: remainingBarColor(pct) }}
        />
      )}
      <span className="mx-bar-tick" style={{ left: '25%' }} />
      <span className="mx-bar-tick" style={{ left: '50%' }} />
      <span className="mx-bar-tick" style={{ left: '75%' }} />
      <span
        className="absolute top-[-1px] bottom-[-1px] w-px pointer-events-none z-[3]"
        style={{ left: `${WARN_PCT}%`, backgroundColor: 'rgb(var(--mx-warn-rgb) / 0.55)' }}
      />
      <span
        className="absolute top-[-1px] bottom-[-1px] w-px pointer-events-none z-[3]"
        style={{ left: `${AVOID_PCT}%`, backgroundColor: 'rgb(var(--mx-crit-rgb) / 0.70)' }}
      />
    </div>
  );
};

const DailyMiniBars: React.FC<{ points: AiQuotaDailyPoint[]; color: string }> = ({ points, color }) => {
  const last7 = points.slice(-7);
  if (!last7.length) {
    return (
      <div
        className="h-[38px] flex items-center justify-center rounded-[3px] border border-dashed mx-mono text-[10.5px]"
        style={{
          borderColor: 'var(--mx-border-subtle)',
          backgroundColor: 'var(--mx-surface-inset)',
          color: 'var(--mx-text-tertiary)',
        }}
      >
        暂无近 7 日 Token 采样
      </div>
    );
  }
  const max = Math.max(...last7.map((p) => p.tokens), 1);
  const total = last7.reduce((s, p) => s + p.tokens, 0);
  const W = 140;
  const H = 30;
  const slot = W / 7;
  const barW = Math.max(4, slot * 0.62);
  const offset = 7 - last7.length; // right-align when fewer than 7 days
  return (
    <div className="flex items-end gap-2">
      <svg
        viewBox={`0 0 ${W} ${H}`}
        className="flex-1 h-[30px] block"
        preserveAspectRatio="none"
        role="img"
        aria-label={`近 7 日 Token 消耗，共 ${formatTokens(total)}`}
      >
        <line x1={0} y1={H - 0.5} x2={W} y2={H - 0.5} stroke="var(--mx-border-default)" strokeWidth="1" />
        {last7.map((p, i) => {
          const h = p.tokens > 0 ? Math.max(1.5, (p.tokens / max) * (H - 3)) : 0;
          const x = (i + offset) * slot + (slot - barW) / 2;
          const isLast = i === last7.length - 1;
          return (
            <rect
              key={p.day}
              x={x}
              y={H - 1 - h}
              width={barW}
              height={h}
              rx={1}
              fill={color}
              fillOpacity={isLast ? 0.95 : 0.55}
            >
              <title>{`${p.day} · ${formatTokens(p.tokens)} tokens`}</title>
            </rect>
          );
        })}
      </svg>
      <div className="mx-mono text-right leading-tight shrink-0">
        <div className="mx-micro">7D</div>
        <div className="text-[11.5px] font-medium" style={{ color: 'var(--mx-text-primary)' }}>
          {formatTokens(total)}
        </div>
      </div>
    </div>
  );
};

/* ------------------------------------------------------------------ */
/* (a) KPI strip                                                       */
/* ------------------------------------------------------------------ */

const KpiTile: React.FC<{
  label: string;
  icon: React.ReactNode;
  value: React.ReactNode;
  foot?: React.ReactNode;
  accent?: string;
}> = ({ label, icon, value, foot, accent }) => (
  <div className="mx-panel p-3">
    <span className="mx-corners" />
    <div className="flex items-center justify-between">
      <span className="mx-micro">{label}</span>
      <span style={{ color: accent ?? 'var(--mx-text-secondary)' }}>{icon}</span>
    </div>
    <div className="mt-1 mx-mono text-[20px] font-medium leading-tight" style={{ color: accent ?? 'var(--mx-text-primary)' }}>
      {value}
    </div>
    {foot && (
      <div className="mx-mono text-[10.5px] mt-0.5 truncate" style={{ color: 'var(--mx-text-tertiary)' }}>
        {foot}
      </div>
    )}
  </div>
);

/* ------------------------------------------------------------------ */
/* (b) Role recommendation card                                        */
/* ------------------------------------------------------------------ */

const RoleRecommendationCard: React.FC<{
  rec: AiQuotaRoleRecommendation;
  nowSec: number;
  nodeName: (id: string) => string;
}> = ({ rec, nowSec, nodeName }) => {
  const col = remainingColor(rec.remaining_pct);
  const noNode = !rec.recommended_node;
  const primaryModelBadge = extractModelTierBadge(rec.recommended_model, rec.reasoning_effort);
  return (
    <div
      className="mx-panel p-3 flex flex-col gap-2 min-w-0"
      style={noNode ? { borderColor: 'rgb(var(--mx-crit-rgb) / 0.4)' } : undefined}
    >
      <span className="mx-corners" />
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="mx-micro">{rec.role}</div>
          <div className="text-[13px] font-semibold truncate" style={{ color: 'var(--mx-text-primary)' }}>
            {rec.role_label || rec.role}
          </div>
        </div>
        <div className="text-right mx-mono shrink-0">
          <div className="text-[16px] font-medium leading-tight" style={{ color: col }}>
            {fmtPct(rec.remaining_pct)}
          </div>
          <div className="text-[10.5px]" style={{ color: 'var(--mx-text-tertiary)' }}>
            ↻ {formatCountdown(rec.nearest_reset_at, nowSec)}
          </div>
        </div>
      </div>

      <RemainingBar pct={rec.remaining_pct} />

      <div className="grid grid-cols-[auto_1fr] gap-x-2 gap-y-0.5 mx-mono text-[11px] items-center">
        <span style={{ color: 'var(--mx-text-tertiary)' }}>NODE</span>
        <span className="truncate font-medium" style={{ color: noNode ? 'var(--mx-crit-text)' : 'var(--mx-text-primary)' }}>
          {rec.recommended_node ? nodeName(rec.recommended_node) : '无可用节点'}
        </span>
        <span style={{ color: 'var(--mx-text-tertiary)' }}>MODEL</span>
        <span className="min-w-0 flex items-center gap-1.5" title={rec.recommended_model}>
          <span className="truncate" style={{ color: 'var(--mx-accent-text)' }}>
            {primaryModelBadge.displayModel}
          </span>
          {primaryModelBadge.tier && (
            <Chip color="var(--mx-accent-text)" bg="var(--mx-accent-tint)" title={`推理挡位: ${primaryModelBadge.tier}`}>
              {primaryModelBadge.tier}
            </Chip>
          )}
        </span>
        <span style={{ color: 'var(--mx-text-tertiary)' }}>DRIVER</span>
        <span className="truncate" style={{ color: 'var(--mx-text-secondary)' }}>
          {rec.recommended_driver || EM_DASH}
          {rec.account_label ? ` · ${rec.account_label}` : ''}
        </span>
      </div>

      {rec.reason && (
        <p className="text-[11.5px] leading-snug" style={{ color: 'var(--mx-text-secondary)' }}>
          {rec.reason}
        </p>
      )}

      {rec.avoided_nodes.length > 0 && (
        <div
          className="px-2 py-1.5 rounded-[3px] border flex flex-col gap-0.5"
          style={{
            backgroundColor: 'var(--mx-warn-tint)',
            borderColor: 'rgb(var(--mx-warn-rgb) / 0.35)',
          }}
        >
          <div className="flex items-center gap-1 mx-mono text-[10.5px] font-medium" style={{ color: 'var(--mx-warn-text)' }}>
            <ShieldAlert size={11} className="shrink-0" />
            已自动避开 {rec.avoided_nodes.length} 个节点
          </div>
          {rec.avoided_nodes.map((a) => (
            <div
              key={a.node_id}
              className="mx-mono text-[10.5px] flex items-baseline gap-1.5 min-w-0"
              title={a.reason}
            >
              <span className="font-medium shrink-0" style={{ color: 'var(--mx-text-primary)' }}>
                {nodeName(a.node_id)}
              </span>
              <span className="shrink-0" style={{ color: remainingColor(a.remaining_pct) }}>
                {fmtPct(a.remaining_pct)}
              </span>
              <span className="truncate" style={{ color: 'var(--mx-text-tertiary)' }}>
                {a.reason}
              </span>
            </div>
          ))}
        </div>
      )}

      {rec.alternatives.length > 0 && (
        <div className="pt-1.5 border-t flex flex-col gap-0.5" style={{ borderColor: 'var(--mx-border-subtle)' }}>
          <span className="mx-micro">备选</span>
          {rec.alternatives.slice(0, 3).map((alt) => {
            const altBadge = extractModelTierBadge(alt.provider_model, alt.reasoning_effort);
            return (
              <div
                key={`${alt.node_id}:${alt.provider_model}:${alt.driver}`}
                className="mx-mono text-[10.5px] flex items-baseline gap-1.5 min-w-0"
                title={alt.account_label ?? alt.provider_model}
              >
                <span className="shrink-0" style={{ color: 'var(--mx-text-primary)' }}>
                  {nodeName(alt.node_id)}
                </span>
                <span className="truncate" style={{ color: 'var(--mx-text-secondary)' }}>
                  {altBadge.displayModel}
                  {altBadge.tier ? ` @${altBadge.tier.toLowerCase()}` : ''} · {alt.driver}
                </span>
                <span className="ml-auto shrink-0" style={{ color: remainingColor(alt.remaining_pct) }}>
                  {fmtPct(alt.remaining_pct)}
                </span>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};

/* ------------------------------------------------------------------ */
/* (c) Account card                                                    */
/* ------------------------------------------------------------------ */

const WindowRow: React.FC<{ win: AiQuotaWindow; nowSec: number }> = ({ win, nowSec }) => (
  <div className="flex flex-col gap-1" title={`${win.group_name ? `${win.group_name} · ` : ''}${win.label}`}>
    <div className="flex items-baseline justify-between gap-2 mx-mono text-[11px]">
      <span className="truncate" style={{ color: win.disabled ? 'var(--mx-text-tertiary)' : 'var(--mx-text-secondary)' }}>
        <span className="font-medium" style={{ color: win.disabled ? 'var(--mx-text-tertiary)' : 'var(--mx-text-primary)' }}>
          {win.short_label || win.label}
        </span>
        {win.group_name ? ` · ${win.group_name}` : ''}
      </span>
      <span className="shrink-0 flex items-baseline gap-2">
        {win.disabled ? (
          <span style={{ color: 'var(--mx-text-tertiary)' }}>未启用</span>
        ) : (
          <>
            <span style={{ color: 'var(--mx-text-tertiary)' }}>↻ {formatCountdown(win.reset_at, nowSec)}</span>
            <span className="font-semibold" style={{ color: remainingColor(win.remaining_pct) }}>
              {fmtPct(win.remaining_pct)}
            </span>
          </>
        )}
      </span>
    </div>
    <RemainingBar pct={win.remaining_pct} disabled={win.disabled} />
  </div>
);

const BindingBadge: React.FC<{ b: AiQuotaNodeBinding; nodeName: (id: string) => string }> = ({ b, nodeName }) => {
  const level = bindingHealth(b);
  const drivers = [b.paseo_ready ? 'paseo' : null, b.cli_ready ? 'cli' : null].filter(Boolean).join('/');
  const title = [
    `节点 ${b.node_id} · ${b.node_online ? '在线' : '离线'} (${b.node_state || 'unknown'})`,
    `matrix-swarmd ${b.daemon_online ? '在线' : '离线'}`,
    `paseo ${b.paseo_ready ? '就绪' : '不可用'} · cli ${b.cli_ready ? '就绪' : '不可用'}`,
    b.note ? `备注: ${b.note}` : null,
  ]
    .filter(Boolean)
    .join('\n');
  return (
    <Chip color={alertColor(level)} bg={alertTint(level)} title={title} dot>
      {nodeName(b.node_id)}
      <span style={{ color: 'var(--mx-text-secondary)' }}>{drivers || (b.node_online ? 'no-driver' : 'offline')}</span>
    </Chip>
  );
};

const AccountCard: React.FC<{
  acc: AiQuotaAccountCard;
  nowSec: number;
  nodeName: (id: string) => string;
}> = ({ acc, nowSec, nodeName }) => {
  const fam = FAMILY_META[acc.family] ?? FAMILY_META.other;
  const st = STATE_META[acc.state] ?? STATE_META.unknown;
  const levelCol = alertColor(acc.alert_level);
  const muted = !acc.default_enabled || acc.state === 'paused';
  const windows = [...acc.windows].sort((a, b) => Number(a.disabled) - Number(b.disabled));

  return (
    <div
      className="mx-panel p-3.5 flex flex-col gap-2.5 min-w-0"
      style={{
        opacity: muted ? 0.72 : 1,
        borderColor:
          acc.alert_level === 'crit'
            ? 'rgb(var(--mx-crit-rgb) / 0.45)'
            : acc.alert_level === 'warn'
              ? 'rgb(var(--mx-warn-rgb) / 0.35)'
              : undefined,
      }}
    >
      <span className="mx-corners" />
      {/* Header */}
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex items-center gap-1.5 flex-wrap">
            <span className="w-1 h-3.5 rounded-[1px] shrink-0" style={{ backgroundColor: fam.color }} />
            <span className="text-[13.5px] font-semibold truncate" style={{ color: 'var(--mx-text-primary)' }}>
              {acc.label}
            </span>
            {acc.plan && (
              <span
                className="mx-mono text-[10px] px-1.5 py-[1px] rounded-[2px] border"
                style={{
                  borderColor: 'var(--mx-border-default)',
                  backgroundColor: 'var(--mx-surface-inset)',
                  color: 'var(--mx-text-secondary)',
                }}
              >
                {acc.plan}
              </span>
            )}
            {!acc.default_enabled && <Chip color="var(--mx-text-tertiary)">非默认</Chip>}
          </div>
          <div className="mx-mono text-[10.5px] mt-0.5 truncate" style={{ color: 'var(--mx-text-tertiary)' }}>
            {fam.label} · {acc.provider} · {acc.source || EM_DASH}
          </div>
        </div>
        <div className="flex flex-col items-end gap-1 shrink-0">
          <Chip color={alertColor(st.level)} bg={alertTint(st.level)} dot>
            {st.label}
          </Chip>
          <span className="mx-mono text-[10px]" style={{ color: 'var(--mx-text-tertiary)' }} title={formatDateTimeShort(acc.checked_at)}>
            {formatRelativeAge(acc.checked_at, nowSec)} 前
          </span>
        </div>
      </div>

      {/* Headline */}
      <div className="flex items-baseline justify-between gap-2 mx-mono">
        <div className="flex items-baseline gap-1.5">
          <span className="text-[22px] font-medium leading-none" style={{ color: levelCol }}>
            {fmtPct(acc.effective_remaining_pct)}
          </span>
          <span className="text-[11px]" style={{ color: 'var(--mx-text-tertiary)' }}>
            有效剩余
          </span>
        </div>
        <span className="text-[11px]" style={{ color: 'var(--mx-text-secondary)' }}>
          最近重置 {formatCountdown(acc.nearest_reset_at, nowSec)}
        </span>
      </div>

      {/* Windows */}
      {windows.length > 0 ? (
        <div className="flex flex-col gap-2">
          {windows.map((w) => (
            <WindowRow key={w.id} win={w} nowSec={nowSec} />
          ))}
        </div>
      ) : (
        <div className="mx-mono text-[11px]" style={{ color: 'var(--mx-text-tertiary)' }}>
          无窗口配额数据
        </div>
      )}

      {/* Balances */}
      {acc.balances.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {acc.balances.map((bal) => (
            <span
              key={bal.id}
              className="mx-mono text-[11px] px-1.5 py-[2px] rounded-[3px] border inline-flex items-center gap-1"
              style={{ borderColor: 'var(--mx-border-default)', color: 'var(--mx-text-secondary)' }}
            >
              <Coins size={11} style={{ color: 'var(--mx-accent-text)' }} />
              {bal.label}
              <span className="font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
                {formatBalance(bal.remaining)}
              </span>
              <span style={{ color: 'var(--mx-text-tertiary)' }}>{bal.unit}</span>
            </span>
          ))}
        </div>
      )}

      {/* Daily tokens */}
      <div className="pt-2 border-t" style={{ borderColor: 'var(--mx-border-subtle)' }}>
        <DailyMiniBars points={acc.daily} color={fam.color} />
        {isNum(acc.lifetime_tokens) && (
          <div className="mx-mono text-[10px] mt-1" style={{ color: 'var(--mx-text-tertiary)' }}>
            累计 {formatTokens(acc.lifetime_tokens)} tokens
          </div>
        )}
      </div>

      {/* Bound nodes */}
      <div className="pt-2 border-t flex flex-wrap items-center gap-1" style={{ borderColor: 'var(--mx-border-subtle)' }}>
        <span className="mx-micro mr-0.5">NODES</span>
        {acc.bound_nodes.length ? (
          acc.bound_nodes.map((b) => <BindingBadge key={`${b.node_id}:${b.provider}`} b={b} nodeName={nodeName} />)
        ) : (
          <span className="mx-mono text-[10.5px]" style={{ color: 'var(--mx-text-tertiary)' }}>
            未绑定节点
          </span>
        )}
      </div>
    </div>
  );
};

/* ------------------------------------------------------------------ */
/* Main view                                                           */
/* ------------------------------------------------------------------ */

type FamilyFilter = 'all' | AiQuotaFamily;

export const QuotaConsoleView: React.FC<QuotaConsoleViewProps> = ({
  nodes,
  onNavigateView,
  onToast,
  onSummaryChange,
  fetchOverview,
  triggerRefresh,
}) => {
  const [data, setData] = useState<AiQuotaOverviewResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [family, setFamily] = useState<FamilyFilter>('all');
  // Offset between server clock and local clock, so countdowns use server time.
  const [skewSec, setSkewSec] = useState(0);
  const [localNow, setLocalNow] = useState(() => Date.now() / 1000);

  // Keep latest callbacks in refs so inline props don't restart polling.
  const fetchRef = useRef(fetchOverview ?? defaultFetchOverview);
  const refreshRef = useRef(triggerRefresh ?? defaultTriggerRefresh);
  const summaryCbRef = useRef(onSummaryChange);
  const toastRef = useRef(onToast);
  useEffect(() => {
    fetchRef.current = fetchOverview ?? defaultFetchOverview;
    refreshRef.current = triggerRefresh ?? defaultTriggerRefresh;
    summaryCbRef.current = onSummaryChange;
    toastRef.current = onToast;
  });

  const mountedRef = useRef(true);
  const refetchTimersRef = useRef<number[]>([]);
  const inFlightRef = useRef(false);

  const load = useCallback(async (silent: boolean) => {
    if (inFlightRef.current && silent) return;
    inFlightRef.current = true;
    if (!silent) setLoading(true);
    try {
      const res = await fetchRef.current();
      if (!mountedRef.current) return;
      setData(res);
      setError(null);
      const local = Date.now() / 1000;
      setSkewSec(isNum(res.server_time) && res.server_time > 0 ? res.server_time - local : 0);
      setLocalNow(local);
      summaryCbRef.current?.(res.summary);
    } catch (err) {
      if (mountedRef.current) setError(errMsg(err));
    } finally {
      inFlightRef.current = false;
      if (mountedRef.current && !silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    void load(false);
    const poll = window.setInterval(() => void load(true), POLL_INTERVAL_MS);
    const clock = window.setInterval(() => setLocalNow(Date.now() / 1000), CLOCK_TICK_MS);
    return () => {
      mountedRef.current = false;
      window.clearInterval(poll);
      window.clearInterval(clock);
      refetchTimersRef.current.forEach((t) => window.clearTimeout(t));
      refetchTimersRef.current = [];
    };
  }, [load]);

  const handleRefresh = async () => {
    if (refreshing) return;
    setRefreshing(true);
    try {
      const res = await refreshRef.current();
      if (!mountedRef.current) return;
      const n = res.dispatched_nodes.length;
      if (res.ok) {
        toastRef.current(
          n > 0 ? `已向 ${n} 个节点下发额度采集（${res.dispatched_nodes.join(', ')}），稍后自动刷新` : '已触发额度刷新，暂无在线节点可下发',
          n > 0 ? 'ok' : 'warn'
        );
      } else {
        toastRef.current('额度刷新请求未被接受，已回退为重新拉取缓存', 'warn');
      }
      refetchTimersRef.current.forEach((t) => window.clearTimeout(t));
      refetchTimersRef.current = REFETCH_DELAYS_MS.map((ms) => window.setTimeout(() => void load(true), ms));
      void load(true);
    } catch (err) {
      toastRef.current(`刷新额度失败：${errMsg(err)}`, 'crit');
    } finally {
      if (mountedRef.current) setRefreshing(false);
    }
  };

  const nodeIndex = useMemo(() => {
    const m = new Map<string, OverviewNode>();
    for (const n of nodes) m.set(n.id, n);
    return m;
  }, [nodes]);
  const nodeName = useCallback(
    (id: string) => {
      const n = nodeIndex.get(id);
      return n?.display_name && n.display_name !== id ? `${n.display_name}` : id;
    },
    [nodeIndex]
  );

  const accounts = useMemo(() => data?.accounts ?? [], [data]);
  const familyCounts = useMemo(() => {
    const c: Record<FamilyFilter, number> = { all: accounts.length, gemini: 0, claude: 0, codex: 0, other: 0 };
    for (const a of accounts) c[(a.family in FAMILY_META ? a.family : 'other') as AiQuotaFamily] += 1;
    return c;
  }, [accounts]);
  const visibleAccounts = useMemo(() => {
    const rank: Record<AiQuotaAlertLevel, number> = { crit: 0, warn: 1, ok: 2, nodata: 3 };
    return accounts
      .filter((a) => family === 'all' || a.family === family)
      .sort(
        (a, b) =>
          Number(b.default_enabled) - Number(a.default_enabled) ||
          FAMILY_ORDER.indexOf(a.family) - FAMILY_ORDER.indexOf(b.family) ||
          rank[a.alert_level] - rank[b.alert_level] ||
          a.label.localeCompare(b.label)
      );
  }, [accounts, family]);

  const nowSec = localNow + skewSec;

  const handleCopyMarkdown = async () => {
    if (!data) return;
    const md = data.recommendations_markdown?.trim() || buildFallbackMarkdown(data.recommendations);
    try {
      await copyText(md);
      toastRef.current('已复制 Swarm 四角色分配表（Markdown）', 'ok');
    } catch (err) {
      toastRef.current(`复制失败：${errMsg(err)}`, 'crit');
    }
  };

  /* ---------- loading / hard error ---------- */
  if (loading && !data) {
    return (
      <div className="mx-panel p-8 text-center mx-mono text-[12px]" style={{ color: 'var(--mx-text-tertiary)' }}>
        <span className="mx-corners" />
        正在加载 AI 订阅额度遥测…
      </div>
    );
  }

  if (error && !data) {
    return (
      <div className="mx-panel p-6 flex items-center justify-between gap-4" style={{ borderColor: 'rgb(var(--mx-crit-rgb) / 0.35)' }}>
        <span className="mx-corners" />
        <div className="flex items-center gap-2 mx-mono text-[12px]" style={{ color: 'var(--mx-crit-text)' }}>
          <AlertTriangle size={14} />
          <span>加载 AI 额度失败：{error}</span>
        </div>
        <button type="button" onClick={() => void load(false)} className={ghostBtnClass} style={ghostBtnStyle}>
          重试
        </button>
      </div>
    );
  }

  const summary = data?.summary;
  const recs = data?.recommendations ?? [];
  const totalAvoided = recs.reduce((s, r) => s + r.avoided_nodes.length, 0);
  const minCoreCol = remainingColor(summary?.min_core_remaining_pct);
  const syncedAt = summary?.last_synced_at ?? null;
  const syncStale = syncedAt != null && nowSec - syncedAt > 30 * 60;

  return (
    <div className="space-y-4">
      {/* ================= (a) Header + KPI strip ================= */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-[16px] font-semibold tracking-tight" style={{ color: 'var(--mx-text-primary)' }}>
            AI 订阅额度台
          </h1>
          <p className="mx-mono text-[11px] mt-0.5" style={{ color: 'var(--mx-text-tertiary)' }}>
            按订阅去重 · 5h / 周多窗口剩余 · Credits · Swarm 四角色额度感知路由
          </p>
        </div>
        <div className="flex items-center gap-2">
          <span
            className="mx-mono text-[11px] hidden sm:inline"
            style={{ color: syncStale ? 'var(--mx-warn-text)' : 'var(--mx-text-tertiary)' }}
            title={syncedAt ? `最近同步 ${formatDateTimeShort(syncedAt)}` : '尚未同步'}
          >
            同步于 {syncedAt ? `${formatRelativeAge(syncedAt, nowSec)} 前` : EM_DASH}
          </span>
          <button
            type="button"
            onClick={() => void handleRefresh()}
            disabled={refreshing}
            className={ghostBtnClass}
            style={ghostBtnStyle}
            title="下发各节点本地额度探测（不消耗模型 Token），2s / 5s 后自动复拉"
          >
            <RefreshCw size={12} className={refreshing ? 'animate-spin' : ''} />
            <span>{refreshing ? '下发中…' : '一键刷新额度'}</span>
            <span className="text-[10px]" style={{ color: 'var(--mx-text-tertiary)' }}>
              0 tok
            </span>
          </button>
        </div>
      </div>

      {error && data && (
        <div
          className="px-3 py-1.5 rounded-[3px] border mx-mono text-[11px] flex items-center gap-1.5"
          style={{
            backgroundColor: 'var(--mx-warn-tint)',
            borderColor: 'rgb(var(--mx-warn-rgb) / 0.35)',
            color: 'var(--mx-warn-text)',
          }}
        >
          <AlertTriangle size={12} className="shrink-0" />
          <span className="truncate">最近一次拉取失败，展示缓存数据：{error}</span>
        </div>
      )}

      <div className="grid grid-cols-2 md:grid-cols-3 xl:grid-cols-6 gap-3">
        <KpiTile
          label="ACCOUNTS"
          icon={<Users size={13} />}
          value={
            <>
              {summary?.enabled_accounts ?? EM_DASH}
              <span className="text-[12px] ml-1" style={{ color: 'var(--mx-text-tertiary)' }}>
                / {summary?.total_accounts ?? EM_DASH}
              </span>
            </>
          }
          foot="启用 / 去重订阅总数"
        />
        <KpiTile
          label="READY"
          icon={<Bot size={13} />}
          accent="var(--mx-ok-text)"
          value={summary?.ready_accounts ?? EM_DASH}
          foot="可直接派单"
        />
        <KpiTile
          label="LOW QUOTA"
          icon={<Gauge size={13} />}
          accent={summary && summary.low_quota_accounts > 0 ? 'var(--mx-warn-text)' : undefined}
          value={summary?.low_quota_accounts ?? EM_DASH}
          foot={`剩余 < ${WARN_PCT}%`}
        />
        <KpiTile
          label="EXHAUSTED"
          icon={<AlertTriangle size={13} />}
          accent={summary && summary.exhausted_accounts > 0 ? 'var(--mx-crit-text)' : undefined}
          value={summary?.exhausted_accounts ?? EM_DASH}
          foot={`已耗尽 · 暂停 ${summary?.paused_accounts ?? 0}`}
        />
        <KpiTile
          label="MIN CORE"
          icon={<Gauge size={13} />}
          accent={minCoreCol}
          value={fmtPct(summary?.min_core_remaining_pct)}
          foot="核心订阅最低剩余"
        />
        <KpiTile
          label="ROUTING"
          icon={<ShieldAlert size={13} />}
          accent={alertColor(summary?.alert_level ?? 'nodata')}
          value={
            <span className="text-[15px]">
              {summary?.alert_level === 'crit'
                ? 'CRIT'
                : summary?.alert_level === 'warn'
                  ? 'WARN'
                  : summary?.alert_level === 'ok'
                    ? 'OK'
                    : 'NO DATA'}
            </span>
          }
          foot={totalAvoided > 0 ? `已避开 ${totalAvoided} 处低额/离线` : '无避让'}
        />
      </div>

      {/* ================= (b) Swarm role recommendations ================= */}
      <section className="space-y-2.5">
        <SectionHeader
          icon={<Bot size={13} />}
          title="Swarm 四角色分配建议"
          sub={`基于 models.yaml 声明式主备链与节点实时上报目录 · 异构交叉互审 (hetero-review) · 剩余 < ${AVOID_PCT}% 自动避开`}
          right={
            <>
              <button
                type="button"
                onClick={() => void handleCopyMarkdown()}
                disabled={!recs.length}
                className={ghostBtnClass}
                style={ghostBtnStyle}
              >
                <Clipboard size={12} />
                复制分配表
              </button>
              {onNavigateView && (
                <button
                  type="button"
                  onClick={() => onNavigateView('swarm')}
                  className={ghostBtnClass}
                  style={ghostBtnStyle}
                >
                  前往 Swarm
                  <ArrowRight size={12} />
                </button>
              )}
            </>
          }
        />
        <div
          className="px-3 py-2 rounded-[4px] border mx-mono text-[11px] flex items-center gap-2"
          style={{
            backgroundColor: 'var(--mx-warn-tint)',
            borderColor: 'rgb(var(--mx-warn-rgb) / 0.35)',
            color: 'var(--mx-warn-text)',
          }}
        >
          <AlertTriangle size={12} className="shrink-0" />
          <span>
            合规关键词守卫（keyword_model_guards）：支持在 models.yaml 中按任务关键词正则自动拦截受限模型并回退至主备候选链（热重载即时生效）。
          </span>
        </div>
        {recs.length ? (
          <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-3">
            {recs.map((r) => (
              <RoleRecommendationCard key={r.role} rec={r} nowSec={nowSec} nodeName={nodeName} />
            ))}
          </div>
        ) : (
          <div
            className="mx-panel p-4 mx-mono text-[11.5px] text-center"
            style={{ color: 'var(--mx-text-tertiary)' }}
          >
            <span className="mx-corners" />
            暂无分配建议 · 等待节点上报额度后生成
          </div>
        )}
      </section>

      {/* ================= (c) Account grid ================= */}
      <section className="space-y-2.5">
        <SectionHeader
          icon={<Cpu size={13} />}
          title="AI 订阅账号"
          sub={`同一订阅跨节点去重 · 进度条为剩余额度（红线 ${AVOID_PCT}% 避让 / 黄线 ${WARN_PCT}% 偏低）`}
          right={
            <div
              className="flex items-center rounded-[4px] border p-[2px]"
              style={{ borderColor: 'var(--mx-border-default)', backgroundColor: 'var(--mx-surface)' }}
              role="tablist"
              aria-label="按模型家族过滤"
            >
              {(['all', ...FAMILY_ORDER] as FamilyFilter[]).map((f) => {
                const active = family === f;
                const count = familyCounts[f];
                if (f !== 'all' && count === 0) return null;
                return (
                  <button
                    key={f}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    onClick={() => setFamily(f)}
                    className="h-6 px-2 rounded-[3px] mx-mono text-[11px] flex items-center gap-1 transition-colors"
                    style={{
                      backgroundColor: active ? 'var(--mx-surface-raised)' : 'transparent',
                      color: active ? 'var(--mx-text-primary)' : 'var(--mx-text-tertiary)',
                    }}
                  >
                    {f !== 'all' && (
                      <span className="w-1.5 h-1.5 rounded-full" style={{ backgroundColor: FAMILY_META[f].color }} />
                    )}
                    {f === 'all' ? 'All' : FAMILY_META[f].label}
                    <span style={{ color: 'var(--mx-text-tertiary)' }}>{count}</span>
                  </button>
                );
              })}
            </div>
          }
        />
        {visibleAccounts.length ? (
          <div className="grid grid-cols-1 md:grid-cols-2 2xl:grid-cols-3 gap-3">
            {visibleAccounts.map((a) => (
              <AccountCard key={a.account_id} acc={a} nowSec={nowSec} nodeName={nodeName} />
            ))}
          </div>
        ) : (
          <div
            className="mx-panel p-4 mx-mono text-[11.5px] text-center"
            style={{ color: 'var(--mx-text-tertiary)' }}
          >
            <span className="mx-corners" />
            {accounts.length ? '当前过滤条件下无账号' : '尚无 AI 订阅账号上报 · 点击「一键刷新额度」下发探测'}
          </div>
        )}
      </section>
    </div>
  );
};

export default QuotaConsoleView;
