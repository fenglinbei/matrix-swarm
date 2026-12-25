import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App';
import './styles/tokens.css';

interface PendingNotificationOpen {
  payload: Record<string, unknown>;
  ts: number;
}

declare global {
  interface Window {
    __MX_PENDING_NOTIFICATION_OPEN__?: PendingNotificationOpen;
  }
}

function initPwaServiceWorker(): void {
  if (typeof window === 'undefined' || !('serviceWorker' in navigator)) {
    return;
  }

  navigator.serviceWorker.addEventListener('message', (event: MessageEvent) => {
    const data = event.data as { type?: unknown; payload?: unknown } | null | undefined;
    if (!data || typeof data !== 'object' || data.type !== 'MX_NOTIFICATION_OPEN') {
      return;
    }
    const payload =
      data.payload && typeof data.payload === 'object'
        ? (data.payload as Record<string, unknown>)
        : {};
    window.__MX_PENDING_NOTIFICATION_OPEN__ = {
      payload,
      ts: Date.now(),
    };
    window.dispatchEvent(new CustomEvent('mx:notification-open', { detail: payload }));
  });

  const isSecureContext =
    window.location.protocol === 'https:' ||
    window.location.hostname === 'localhost' ||
    window.location.hostname === '127.0.0.1';
  if (!isSecureContext) {
    return;
  }

  const register = () => {
    navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {
      // Non-fatal in private browsing or restricted contexts
    });
  };

  if (document.readyState === 'complete') {
    register();
  } else {
    window.addEventListener('load', register, { once: true });
  }
}

initPwaServiceWorker();

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>
);
