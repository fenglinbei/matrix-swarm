import React from 'react';
import type { TooltipState } from '../hooks/useTooltip';

interface FloatingTooltipProps {
  tooltip: TooltipState;
}

export const FloatingTooltip: React.FC<FloatingTooltipProps> = ({ tooltip }) => {
  if (!tooltip.visible || !tooltip.content) return null;

  const pad = 12;
  const estW = 210;
  const estH = 120;
  const winW = typeof window !== 'undefined' ? window.innerWidth : 1200;
  const winH = typeof window !== 'undefined' ? window.innerHeight : 800;

  let left = tooltip.x + pad;
  let top = tooltip.y + pad;
  if (left + estW > winW - 8) left = Math.max(8, tooltip.x - estW - pad);
  if (top + estH > winH - 8) top = Math.max(8, tooltip.y - estH - pad);

  return (
    <div
      className="fixed z-[70] pointer-events-none px-2.5 py-2 rounded-[4px] border mx-mono text-[11px]"
      style={{
        left: `${left}px`,
        top: `${top}px`,
        backgroundColor: 'var(--mx-surface-raised)',
        borderColor: 'var(--mx-border-default)',
        boxShadow: 'var(--mx-raised-shadow)',
        color: 'var(--mx-text-primary)',
      }}
    >
      {tooltip.content}
    </div>
  );
};
