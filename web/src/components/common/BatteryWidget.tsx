import React from 'react';
import type { BatteryMetrics } from '../../types/telemetry';
import { EM_DASH, THIN_SPACE } from '../../utils/format';

interface BatteryWidgetProps {
  battery: BatteryMetrics;
  sleeping?: boolean;
}

export const BatteryWidget: React.FC<BatteryWidgetProps> = ({ battery, sleeping = false }) => {
  const pct = Math.max(0, Math.min(100, battery.percent ?? 0));
  const statusLower = (battery.status || '').toLowerCase();
  const isCharging = !sleeping && (statusLower.includes('charg') && !statusLower.includes('discharg'));
  const isFullAc = !sleeping && (battery.ac_plugged && pct >= 98 && !isCharging);

  let color = 'var(--mx-ok)';
  if (sleeping) color = 'var(--mx-text-tertiary)';
  else if (isCharging) color = 'var(--mx-accent)';
  else if (isFullAc) color = 'var(--mx-text-secondary)';
  else if (pct < 20) color = 'var(--mx-crit)';
  else if (pct <= 50) color = 'var(--mx-warn)';

  let statusText = EM_DASH;
  if (sleeping) {
    statusText = '合盖休眠';
  } else if (isCharging) {
    statusText =
      battery.time_remaining_min != null && battery.time_remaining_min > 0
        ? `AC 充电 · ${Math.floor(battery.time_remaining_min / 60)}h${battery.time_remaining_min % 60}m`
        : 'AC 充电中';
  } else if (isFullAc || battery.ac_plugged) {
    statusText = 'AC 已充满';
  } else if (battery.time_remaining_min != null && battery.time_remaining_min > 0) {
    const h = Math.floor(battery.time_remaining_min / 60);
    const m = battery.time_remaining_min % 60;
    statusText = h > 0 ? `${h}h${m}m` : `${m}m`;
  } else {
    statusText = battery.status || '电池供电';
  }

  return (
    <div className="flex items-center justify-between gap-2 text-[11.5px]">
      <div className="flex items-center gap-2">
        {/* Custom crisp 28x12 SVG + HTML hybrid battery bar */}
        <div className="relative flex items-center" title={`电池 ${pct.toFixed(0)}% (${battery.status})`}>
          <div
            className="relative w-[28px] h-[12px] rounded-[2px] p-[1.5px] border"
            style={{
              borderColor: sleeping ? 'var(--mx-border-strong)' : color,
              backgroundColor: 'var(--mx-surface-inset)',
            }}
          >
            <div
              className={`h-full rounded-[1px] transition-all duration-500 ${
                isCharging ? 'mx-battery-charging' : ''
              }`}
              style={{
                width: `${pct}%`,
                backgroundColor: isCharging ? undefined : color,
              }}
            />
          </div>
          <div
            className="w-[2px] h-[6px] rounded-r-[1px]"
            style={{ backgroundColor: sleeping ? 'var(--mx-border-strong)' : color }}
          />
        </div>
        <span
          className="mx-mono font-medium"
          style={{
            color: sleeping
              ? 'var(--mx-text-tertiary)'
              : pct < 20
              ? 'var(--mx-crit-text)'
              : 'var(--mx-text-primary)',
          }}
        >
          {Math.round(pct)}
          <span className="mx-unit">{THIN_SPACE}%</span>
        </span>
      </div>
      <span
        className="mx-mono text-[11px] truncate"
        style={{ color: isCharging ? 'var(--mx-accent-text)' : 'var(--mx-text-tertiary)' }}
      >
        {statusText}
      </span>
    </div>
  );
};
