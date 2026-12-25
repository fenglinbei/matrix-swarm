import { useCallback, useState, type ReactNode } from 'react';

export interface TooltipState {
  visible: boolean;
  x: number;
  y: number;
  content: ReactNode | null;
}

export function useTooltip() {
  const [tooltip, setTooltip] = useState<TooltipState>({
    visible: false,
    x: 0,
    y: 0,
    content: null,
  });

  const showTooltip = useCallback((clientX: number, clientY: number, content: ReactNode) => {
    setTooltip({
      visible: true,
      x: clientX,
      y: clientY,
      content,
    });
  }, []);

  const hideTooltip = useCallback(() => {
    setTooltip((prev) => (prev.visible ? { ...prev, visible: false } : prev));
  }, []);

  return { tooltip, showTooltip, hideTooltip };
}
