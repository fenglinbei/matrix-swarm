import type { AlertEvent, AlertSeverity, NodeRole, NodeStatus, OverviewNode } from '../types/telemetry';

export const THIN_SPACE = '\u2009';
export const EM_DASH = '—';

export const USER_PALETTE = [
  '#2DD4E6',
  '#B08CFF',
  '#F5B83D',
  '#FF7AB6',
  '#3CCFB4',
  '#6AA8FF',
  '#F0793A',
  '#A98BFF',
];

export function userColor(user: string): string {
  if (!user || user === 'system' || user === 'root') return '#6B7480';
  let h = 0;
  for (let i = 0; i < user.length; i++) {
    h = (h * 31 + user.charCodeAt(i)) >>> 0;
  }
  return USER_PALETTE[h % USER_PALETTE.length];
}

export function tempColor(t: number | null | undefined): string {
  if (t == null || Number.isNaN(t)) return 'var(--mx-text-tertiary)';
  if (t <= 35) return 'var(--mx-heat-0)';
  if (t <= 50) return 'var(--mx-heat-1)';
  if (t <= 65) return 'var(--mx-heat-2)';
  if (t <= 75) return 'var(--mx-heat-3)';
  if (t <= 85) return 'var(--mx-heat-4)';
  return 'var(--mx-heat-5)';
}

export function tempTintBg(t: number | null | undefined, theme: 'dark' | 'light'): string {
  if (t == null || Number.isNaN(t)) return 'transparent';
  const hexMap =
    theme === 'dark'
      ? ['#1E3A5F', '#1F6F8B', '#3FA796', '#E0B341', '#F0793A', '#FF4D4D']
      : ['#1E3A5F', '#1A627A', '#2D8A7B', '#B88B14', '#D45E21', '#D93636'];
  let idx = 0;
  let alpha = theme === 'dark' ? 0.12 : 0.1;
  if (t <= 35) {
    idx = 0;
    alpha = 0.1;
  } else if (t <= 50) {
    idx = 1;
    alpha = 0.12;
  } else if (t <= 65) {
    idx = 2;
    alpha = 0.14;
  } else if (t <= 75) {
    idx = 3;
    alpha = 0.16;
  } else if (t <= 85) {
    idx = 4;
    alpha = theme === 'dark' ? 0.22 : 0.18;
  } else {
    idx = 5;
    alpha = theme === 'dark' ? 0.28 : 0.22;
  }
  const h = hexMap[idx].replace('#', '');
  const r = parseInt(h.slice(0, 2), 16);
  const g = parseInt(h.slice(2, 4), 16);
  const b = parseInt(h.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

export function isAiQuotaAlert(alert: Pick<AlertEvent, 'metric'>): boolean {
  return typeof alert.metric === 'string' && alert.metric.startsWith('ai_quota_');
}

export function isHostHealthAlert(alert: Pick<AlertEvent, 'metric'>): boolean {
  return !isAiQuotaAlert(alert);
}

export function hasCritAlert(node: OverviewNode): boolean {
  return (node.active_alerts || []).some(
    (a) => a.status !== 'resolved' && a.severity === 'crit' && isHostHealthAlert(a)
  );
}

export function hasWarnAlert(node: OverviewNode): boolean {
  return (node.active_alerts || []).some(
    (a) => a.status !== 'resolved' && a.severity === 'warn' && isHostHealthAlert(a)
  );
}

export type VisualStatus = 'ok' | 'warn' | 'crit' | 'sleep' | 'offline' | 'unknown';

export function getVisualStatus(node: OverviewNode): VisualStatus {
  if (node.status === 'offline') return 'offline';
  if (node.status === 'sleeping') return 'sleep';
  if (node.status === 'unknown') return 'unknown';
  if (hasCritAlert(node)) return 'crit';
  if (node.status === 'stale' || hasWarnAlert(node)) return 'warn';
  return 'ok';
}

export function statusColor(status: VisualStatus | NodeStatus): string {
  switch (status) {
    case 'crit':
    case 'offline':
      return 'var(--mx-crit)';
    case 'warn':
    case 'stale':
      return 'var(--mx-warn)';
    case 'sleep':
    case 'sleeping':
      return 'var(--mx-sleep)';
    case 'unknown':
      return 'var(--mx-offline)';
    default:
      return 'var(--mx-ok)';
  }
}

export function statusTextColor(status: VisualStatus | NodeStatus): string {
  switch (status) {
    case 'crit':
    case 'offline':
      return 'var(--mx-crit-text)';
    case 'warn':
    case 'stale':
      return 'var(--mx-warn-text)';
    case 'sleep':
    case 'sleeping':
      return 'var(--mx-sleep)';
    case 'unknown':
      return 'var(--mx-text-tertiary)';
    default:
      return 'var(--mx-ok-text)';
  }
}

export function statusShape(status: VisualStatus | NodeStatus): string {
  switch (status) {
    case 'crit':
    case 'offline':
      return '◆';
    case 'warn':
    case 'stale':
      return '▲';
    case 'sleep':
    case 'sleeping':
      return '☾';
    case 'unknown':
      return '○';
    default:
      return '●';
  }
}

export function severityColor(sev: AlertSeverity | 'sleep' | 'offline', resolved = false): string {
  if (resolved) return 'var(--mx-ok)';
  switch (sev) {
    case 'crit':
    case 'offline':
      return 'var(--mx-crit)';
    case 'warn':
      return 'var(--mx-warn)';
    case 'sleep':
      return 'var(--mx-sleep)';
    default:
      return 'var(--mx-accent)';
  }
}

export function roleLabel(role: NodeRole): string {
  switch (role) {
    case 'compute':
      return '算力';
    case 'workstation':
      return '工作站';
    case 'cloud':
      return '云';
  }
}

export function clampVramMb(usedMb: number, totalMb: number): number {
  const safeUsed = Number.isFinite(usedMb) ? Math.max(0, usedMb) : 0;
  if (totalMb > 0 && safeUsed > totalMb) return totalMb;
  return safeUsed;
}

export function bytesToGb(bytes: number | null | undefined): number | null {
  if (bytes == null || Number.isNaN(bytes)) return null;
  return bytes / 1024 ** 3;
}

export function formatGb(gb: number | null | undefined, totalGb?: number | null): string {
  if (gb == null || Number.isNaN(gb)) return EM_DASH;
  const ref = totalGb ?? gb;
  const decimals = ref > 0 && ref < 8 ? 2 : 1;
  return gb.toFixed(decimals);
}

export function formatCapacity(gb: number | null | undefined): string {
  if (gb == null || Number.isNaN(gb)) return EM_DASH;
  if (gb >= 1024) {
    return `${(gb / 1024).toFixed(2)}${THIN_SPACE}TB`;
  }
  const decimals = gb < 8 ? 2 : gb < 100 ? 1 : 0;
  return `${gb.toFixed(decimals)}${THIN_SPACE}G`;
}

export function formatRate(bps: number | null | undefined): string {
  if (bps == null || Number.isNaN(bps)) return EM_DASH;
  if (bps < 1024) return `${Math.round(bps)}${THIN_SPACE}B/s`;
  const kb = bps / 1024;
  if (kb < 1024) {
    return `${kb >= 100 ? Math.round(kb) : kb.toPrecision(3)}${THIN_SPACE}KB/s`;
  }
  const mb = kb / 1024;
  if (mb < 1024) {
    return `${mb >= 100 ? Math.round(mb) : mb.toPrecision(3)}${THIN_SPACE}MB/s`;
  }
  const gb = mb / 1024;
  return `${gb.toPrecision(3)}${THIN_SPACE}GB/s`;
}

export function formatUptime(sec: number | null | undefined): string {
  if (sec == null || Number.isNaN(sec) || sec < 0) return EM_DASH;
  const days = Math.floor(sec / 86400);
  const hours = Math.floor((sec % 86400) / 3600);
  const mins = Math.floor((sec % 3600) / 60);
  if (days > 0) {
    return `${String(days).padStart(2, '0')}d ${String(hours).padStart(2, '0')}h`;
  }
  if (hours > 0) {
    return `${String(hours).padStart(2, '0')}h ${String(mins).padStart(2, '0')}m`;
  }
  return `${mins}m`;
}

export function formatDurationHms(sec: number | null | undefined): string {
  if (sec == null || Number.isNaN(sec) || sec < 0) return EM_DASH;
  const total = Math.floor(sec);
  const d = Math.floor(total / 86400);
  const h = Math.floor((total % 86400) / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (d > 0) {
    return `${d}d ${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`;
  }
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

export function formatRelativeAge(tsSec: number | null | undefined, nowSec: number): string {
  if (!tsSec) return EM_DASH;
  const diff = Math.max(0, Math.floor(nowSec - tsSec));
  if (diff < 60) return `${diff}s`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h`;
  return `${Math.floor(diff / 86400)}d`;
}

export function formatClockHm(tsSec: number | null | undefined): string {
  if (!tsSec) return EM_DASH;
  const d = new Date(tsSec * 1000);
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

export function formatDateTimeShort(tsSec: number | null | undefined): string {
  if (!tsSec) return EM_DASH;
  const d = new Date(tsSec * 1000);
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  const hh = String(d.getHours()).padStart(2, '0');
  const mi = String(d.getMinutes()).padStart(2, '0');
  return `${mm}-${dd} ${hh}:${mi}`;
}

export function truncateMid(str: string, max = 38): string {
  if (!str) return EM_DASH;
  if (str.length <= max) return str;
  const head = Math.floor((max - 3) * 0.62);
  const tail = max - 3 - head;
  return `${str.slice(0, head)} … ${str.slice(str.length - tail)}`;
}

export function maskTokenPrefix(prefix: string | null | undefined): string {
  if (!prefix) return 'mx_••••';
  return `${prefix}••••`;
}

export function severityRank(node: OverviewNode): number {
  const vs = getVisualStatus(node);
  if (vs === 'offline' || vs === 'crit') return 0;
  if (vs === 'warn') return 1;
  if (vs === 'unknown') return 2;
  if (vs === 'sleep') return 4;
  return 3;
}

// Fritsch-Carlson Monotone Cubic Spline SVG path (prevents overshoot)
export function monotonePath(points: Array<[number, number]>): string {
  if (!points.length) return '';
  if (points.length === 1) {
    return `M ${points[0][0].toFixed(1)} ${points[0][1].toFixed(1)}`;
  }
  const n = points.length;
  const d: number[] = [];
  const m = new Array<number>(n).fill(0);
  for (let i = 0; i < n - 1; i++) {
    const dx = points[i + 1][0] - points[i][0] || 1;
    d.push((points[i + 1][1] - points[i][1]) / dx);
  }
  m[0] = d[0];
  m[n - 1] = d[n - 2];
  for (let i = 1; i < n - 1; i++) {
    if (d[i - 1] * d[i] <= 0) {
      m[i] = 0;
    } else {
      m[i] = (d[i - 1] + d[i]) / 2;
    }
  }
  for (let i = 0; i < n - 1; i++) {
    if (Math.abs(d[i]) < 1e-6) {
      m[i] = 0;
      m[i + 1] = 0;
    } else {
      const a = m[i] / d[i];
      const b = m[i + 1] / d[i];
      const s = a * a + b * b;
      if (s > 9) {
        const tau = 3 / Math.sqrt(s);
        m[i] = tau * a * d[i];
        m[i + 1] = tau * b * d[i];
      }
    }
  }
  let path = `M ${points[0][0].toFixed(1)} ${points[0][1].toFixed(1)}`;
  for (let i = 0; i < n - 1; i++) {
    const dx = (points[i + 1][0] - points[i][0]) / 3;
    const cp1x = points[i][0] + dx;
    const cp1y = points[i][1] + m[i] * dx;
    const cp2x = points[i + 1][0] - dx;
    const cp2y = points[i + 1][1] - m[i + 1] * dx;
    path += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${points[i + 1][0].toFixed(1)} ${points[i + 1][1].toFixed(1)}`;
  }
  return path;
}
