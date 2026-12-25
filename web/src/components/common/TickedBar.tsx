import React from 'react';

interface TickedBarProps {
  pct: number | null | undefined;
  fillColor: string;
  critStripeOver90?: boolean;
  className?: string;
}

export const TickedBar: React.FC<TickedBarProps> = ({
  pct,
  fillColor,
  critStripeOver90 = false,
  className = '',
}) => {
  const numeric = pct == null || Number.isNaN(pct) ? 0 : pct;
  const clamped = Math.max(0, Math.min(100, numeric));
  const isCritOver = critStripeOver90 && clamped > 90;
  const baseWidth = isCritOver ? 90 : clamped;
  const overWidth = isCritOver ? clamped - 90 : 0;

  return (
    <div className={`mx-bar-track ${className}`}>
      {pct != null && !Number.isNaN(pct) && (
        <div
          className="mx-bar-fill"
          style={{
            width: `${baseWidth.toFixed(1)}%`,
            backgroundColor: fillColor,
          }}
        />
      )}
      {isCritOver && (
        <div
          className="mx-bar-crit-over"
          style={{
            left: '90%',
            width: `${overWidth.toFixed(1)}%`,
          }}
        />
      )}
      <span className="mx-bar-tick" style={{ left: '25%' }} />
      <span className="mx-bar-tick" style={{ left: '50%' }} />
      <span className="mx-bar-tick" style={{ left: '75%' }} />
      <span className="mx-bar-tick-warn" />
      <span className="mx-bar-tick-crit" />
    </div>
  );
};
