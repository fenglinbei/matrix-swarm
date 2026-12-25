import React from 'react';

export interface ToastItem {
  id: number;
  message: string;
  tone?: 'info' | 'ok' | 'warn' | 'crit';
}

interface ToastStackProps {
  toasts: ToastItem[];
}

export const ToastStack: React.FC<ToastStackProps> = ({ toasts }) => {
  if (!toasts.length) return null;

  return (
    <div className="fixed bottom-4 right-4 z-[70] flex flex-col gap-2 pointer-events-none">
      {toasts.map((t) => {
        const cornerColor =
          t.tone === 'crit'
            ? 'var(--mx-crit)'
            : t.tone === 'warn'
            ? 'var(--mx-warn)'
            : t.tone === 'ok'
            ? 'var(--mx-ok)'
            : 'var(--mx-accent)';
        return (
          <div
            key={t.id}
            className="mx-panel px-3 py-2 mx-mono text-[11.5px] pointer-events-auto"
            style={{
              backgroundColor: 'var(--mx-surface-raised)',
              boxShadow: 'var(--mx-raised-shadow)',
              color: 'var(--mx-text-primary)',
              ['--mx-corner-color' as string]: cornerColor,
            }}
          >
            <span className="mx-corners" />
            {t.message}
          </div>
        );
      })}
    </div>
  );
};
