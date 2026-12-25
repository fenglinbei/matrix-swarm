import React, { useId } from 'react';
import { monotonePath } from '../../utils/format';

interface SparklineSvgProps {
  values: number[];
  colorVar: string;
  width?: number;
  height?: number;
  showEndpoint?: boolean;
  maxVal?: number;
  offlineTail?: boolean;
  className?: string;
}

export const SparklineSvg: React.FC<SparklineSvgProps> = ({
  values,
  colorVar,
  width = 220,
  height = 32,
  showEndpoint = true,
  maxVal = 100,
  offlineTail = false,
  className = 'w-full h-full overflow-visible',
}) => {
  const uid = useId().replace(/:/g, '');
  const gradId = `sp-grad-${uid}`;
  const color = colorVar.startsWith('--') ? `var(${colorVar})` : colorVar;

  if (!values || values.length === 0) {
    return (
      <svg viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none" className={className}>
        <line
          x1={0}
          y1={height / 2}
          x2={width}
          y2={height / 2}
          stroke="var(--mx-border-default)"
          strokeWidth={1}
          strokeDasharray="3 3"
        />
      </svg>
    );
  }

  const padY = 3;
  const usableH = height - padY * 2;
  const effectiveLen = offlineTail ? values.length + 6 : values.length;
  const stepX = width / Math.max(1, effectiveLen - 1);
  const pts: Array<[number, number]> = values.map((v, i) => [
    i * stepX,
    padY + usableH * (1 - Math.max(0, Math.min(maxVal, v)) / maxVal),
  ]);

  const linePath = monotonePath(pts);
  const last = pts[pts.length - 1];
  const areaPath = `${linePath} L ${last[0].toFixed(1)} ${height} L ${pts[0][0].toFixed(1)} ${height} Z`;
  const latestVal = values[values.length - 1];
  const warnY = padY + usableH * (1 - 80 / maxVal);

  return (
    <svg viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none" className={className}>
      <defs>
        <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor={color} stopOpacity="0.16" />
          <stop offset="100%" stopColor={color} stopOpacity="0" />
        </linearGradient>
      </defs>
      {latestVal > 70 && (
        <line
          x1={0}
          y1={warnY.toFixed(1)}
          x2={width}
          y2={warnY.toFixed(1)}
          stroke="var(--mx-warn)"
          strokeOpacity="0.4"
          strokeWidth="1"
          strokeDasharray="2 2"
        />
      )}
      <path d={areaPath} fill={`url(#${gradId})`} />
      <path
        d={linePath}
        fill="none"
        stroke={color}
        strokeWidth="1.25"
        vectorEffect="non-scaling-stroke"
      />
      {offlineTail && (
        <>
          <line
            x1={last[0]}
            y1={last[1]}
            x2={width}
            y2={last[1]}
            stroke="var(--mx-crit)"
            strokeWidth="1.2"
            strokeDasharray="3 3"
            strokeOpacity="0.7"
          />
          <g stroke="var(--mx-crit)" strokeWidth="1.5" strokeLinecap="round">
            <line x1={last[0] - 2.5} y1={last[1] - 2.5} x2={last[0] + 2.5} y2={last[1] + 2.5} />
            <line x1={last[0] + 2.5} y1={last[1] - 2.5} x2={last[0] - 2.5} y2={last[1] + 2.5} />
          </g>
        </>
      )}
      {showEndpoint && !offlineTail && (
        <>
          <circle cx={last[0]} cy={last[1]} r="4.5" fill="var(--mx-accent)" fillOpacity="0.22" />
          <circle cx={last[0]} cy={last[1]} r="2.2" fill={color} />
        </>
      )}
    </svg>
  );
};
