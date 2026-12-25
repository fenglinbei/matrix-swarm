import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { AlertTriangle, Eye, EyeOff, KeyRound, ShieldCheck, X } from 'lucide-react';
import { ApiError, api, onUnauthorized } from './api/client';
import { FloatingTooltip } from './components/FloatingTooltip';
import { ToastStack, type ToastItem } from './components/ToastStack';
import { TopBar, type ActiveView, type ExtraNavTab } from './components/TopBar';
import { NodesLeasesView } from './components/nodes/NodesLeasesView';
import { QuotaConsoleView } from './components/quotas/QuotaConsoleView';
import { SwarmView } from './components/swarm/SwarmView';
import {
  useDesktopNotifications,
  type MatrixSwarmJumpPayload,
} from './hooks/useDesktopNotifications';
import { useMatrixSocket } from './hooks/useMatrixSocket';
import { useTheme } from './hooks/useTheme';
import { useTooltip } from './hooks/useTooltip';
import type { AiQuotaOverviewSummary, AuthSessionResponse } from './types/telemetry';

export interface AppProps {
  extraNavTabs?: ExtraNavTab[];
  renderExtraView?: (activeView: string) => React.ReactNode;
}

function parseSwarmHashParams(hash: string): {
  swarmId: string | null;
  seq: number | null;
  memberName: string | null;
} {
  if (!hash.startsWith('#swarm=')) {
    return { swarmId: null, seq: null, memberName: null };
  }
  const rest = hash.slice('#swarm='.length);
  const parts = rest.split('&');
  const rawId = parts[0] || '';
  let swarmId: string | null = null;
  if (rawId) {
    try {
      swarmId = decodeURIComponent(rawId);
    } catch {
      swarmId = rawId;
    }
  }
  let seq: number | null = null;
  let memberName: string | null = null;
  for (const part of parts.slice(1)) {
    const eq = part.indexOf('=');
    if (eq <= 0) continue;
    const k = part.slice(0, eq);
    const v = part.slice(eq + 1);
    if (k === 'seq') {
      const n = Number(v);
      if (Number.isFinite(n) && n > 0) seq = Math.trunc(n);
    } else if (k === 'member' && v) {
      try {
        memberName = decodeURIComponent(v);
      } catch {
        memberName = v;
      }
    }
  }
  return { swarmId, seq, memberName };
}

function resolveInitialViewFromHash(hash: string): ActiveView {
  if (hash.startsWith('#quotas')) return 'quotas';
  if (hash.startsWith('#nodes') || hash.startsWith('#node=')) return 'nodes';
  if (hash.startsWith('#swarm')) return 'swarm';
  if (hash.length > 1 && !hash.includes('=')) {
    return hash.slice(1);
  }
  return 'swarm';
}

interface AdminTokenLoginModalProps {
  open: boolean;
  canClose: boolean;
  onClose: () => void;
  onSuccess: () => Promise<void>;
}

const AdminTokenLoginModal: React.FC<AdminTokenLoginModalProps> = ({
  open,
  canClose,
  onClose,
  onSuccess,
}) => {
  const [tokenInput, setTokenInput] = useState<string>('');
  const [showSecret, setShowSecret] = useState<boolean>(false);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const dialogRef = useRef<HTMLFormElement>(null);
  const wasOpenRef = useRef<boolean>(false);

  // Reset error message and auto-focus input ONLY on closed -> open transition
  useEffect(() => {
    if (open && !wasOpenRef.current) {
      wasOpenRef.current = true;
      setErrorMsg(null);
      const timer = window.setTimeout(() => {
        inputRef.current?.focus();
      }, 30);
      return () => {
        window.clearTimeout(timer);
      };
    }
    if (!open) {
      wasOpenRef.current = false;
    }
    return undefined;
  }, [open]);

  // Keyboard Escape handler & strict Tab / Shift+Tab focus trap inside [role="dialog"]
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        if (canClose) {
          e.preventDefault();
          onClose();
        }
        return;
      }
      if (e.key !== 'Tab') return;
      const dialogEl = dialogRef.current;
      if (!dialogEl) return;
      const focusable = Array.from(
        dialogEl.querySelectorAll<HTMLElement>(
          'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])'
        )
      ).filter((el) => el.offsetParent !== null || el === document.activeElement);

      if (focusable.length === 0) {
        e.preventDefault();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = document.activeElement as HTMLElement | null;
      const insideDialog = active != null && dialogEl.contains(active);

      if (e.shiftKey) {
        if (!insideDialog || active === first) {
          e.preventDefault();
          last.focus();
        }
      } else if (!insideDialog || active === last) {
        e.preventDefault();
        first.focus();
      }
    };
    document.addEventListener('keydown', onKeyDown, true);
    return () => {
      document.removeEventListener('keydown', onKeyDown, true);
    };
  }, [canClose, onClose, open]);

  if (!open) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = tokenInput.trim();
    if (!trimmed) {
      setErrorMsg('请输入有效的 MATRIX_ADMIN_TOKEN');
      return;
    }
    setSubmitting(true);
    setErrorMsg(null);
    try {
      await api.loginWithToken(trimmed);
      setTokenInput('');
      await onSuccess();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setErrorMsg('Admin Token 校验未通过，请核对令牌后重试');
      } else {
        setErrorMsg(err instanceof Error ? err.message : '登录请求失败');
      }
    } finally {
      setSubmitting(false);
    }
  };

  const modalContent = (
    <div
      className="fixed inset-0 z-[80] flex items-center justify-center p-4"
      style={{ backgroundColor: 'var(--mx-scrim)' }}
      onClick={canClose ? onClose : undefined}
    >
      <form
        ref={dialogRef}
        onSubmit={(e) => void handleSubmit(e)}
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label="Matrix Swarm Admin Token 鉴权"
        className="w-full max-w-md mx-panel p-5 space-y-4"
        style={{
          backgroundColor: 'var(--mx-surface-raised)',
          boxShadow: 'var(--mx-drawer-shadow)',
        }}
      >
        <span className="mx-corners" />

        <div className="flex items-start justify-between gap-2">
          <div className="space-y-1">
            <div className="flex items-center gap-1.5">
              <KeyRound size={14} style={{ color: 'var(--mx-accent-text)' }} />
              <span className="mx-micro">TOKEN AUTHENTICATION · MATRIX /SWARM</span>
            </div>
            <h2
              className="text-[15px] font-semibold"
              style={{ color: 'var(--mx-text-primary)' }}
            >
              输入 Admin Token 解锁协同驾驶舱
            </h2>
          </div>
          {canClose && (
            <button
              type="button"
              onClick={onClose}
              aria-label="关闭登录窗口"
              className="w-7 h-7 rounded-[4px] border flex items-center justify-center transition-colors hover:border-[var(--mx-accent)]"
              style={{
                borderColor: 'var(--mx-border-default)',
                color: 'var(--mx-text-secondary)',
              }}
            >
              <X size={14} />
            </button>
          )}
        </div>

        <div
          className="px-3 py-2 rounded-[4px] border text-[11.5px] leading-relaxed"
          style={{
            backgroundColor: 'var(--mx-surface-inset)',
            borderColor: 'var(--mx-border-subtle)',
            color: 'var(--mx-text-secondary)',
          }}
        >
          当前中枢运行于 <code className="mx-mono" style={{ color: 'var(--mx-accent-text)' }}>auth_mode=token</code>（局域网 / Tailscale 团队模式）。验证成功后将签发 <code className="mx-mono">HttpOnly; SameSite=Strict</code> 会话并启用同源 CSRF 防护。
          <div className="mt-1 mx-mono text-[10.5px]" style={{ color: 'var(--mx-text-tertiary)' }}>
            默认自动生成路径: ~/.matrix-swarm/admin-token（或环境变量 MATRIX_ADMIN_TOKEN）
          </div>
        </div>

        {errorMsg && (
          <div
            className="px-3 py-2 rounded-[4px] border mx-mono text-[11.5px] flex items-center gap-2"
            style={{
              backgroundColor: 'var(--mx-crit-tint)',
              borderColor: 'rgb(var(--mx-crit-rgb) / 0.4)',
              color: 'var(--mx-crit-text)',
            }}
          >
            <AlertTriangle size={13} className="shrink-0" />
            <span>{errorMsg}</span>
          </div>
        )}

        <div className="space-y-1.5">
          <label
            htmlFor="mx-admin-token-input"
            className="mx-micro block"
            style={{ color: 'var(--mx-text-secondary)' }}
          >
            ADMIN TOKEN
          </label>
          <div className="relative">
            <input
              ref={inputRef}
              id="mx-admin-token-input"
              type={showSecret ? 'text' : 'password'}
              autoComplete="current-password"
              required
              value={tokenInput}
              onChange={(e) => setTokenInput(e.target.value)}
              placeholder="粘贴 MATRIX_ADMIN_TOKEN…"
              className="w-full h-9 pl-3 pr-9 rounded-[4px] border mx-mono text-[12.5px] focus:outline-none focus:border-[var(--mx-accent)]"
              style={{
                backgroundColor: 'var(--mx-surface-inset)',
                borderColor: 'var(--mx-border-default)',
                color: 'var(--mx-text-primary)',
              }}
            />
            <button
              type="button"
              onClick={() => setShowSecret((v) => !v)}
              aria-label={showSecret ? '隐藏令牌' : '显示令牌'}
              className="absolute right-2 top-1/2 -translate-y-1/2 p-1 rounded hover:opacity-80"
              style={{ color: 'var(--mx-text-tertiary)' }}
            >
              {showSecret ? <EyeOff size={14} /> : <Eye size={14} />}
            </button>
          </div>
        </div>

        <div className="flex items-center justify-between gap-2 pt-1">
          <span
            className="mx-mono text-[10.5px] inline-flex items-center gap-1"
            style={{ color: 'var(--mx-text-tertiary)' }}
          >
            <ShieldCheck size={12} style={{ color: 'var(--mx-ok-text)' }} />
            X-Matrix-CSRF 同源保护已就绪
          </span>
          <div className="flex items-center gap-2">
            {canClose && (
              <button
                type="button"
                onClick={onClose}
                className="h-8 px-3 rounded-[4px] border mx-mono text-[11.5px]"
                style={{
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-secondary)',
                }}
              >
                取消
              </button>
            )}
            <button
              type="submit"
              disabled={submitting}
              className="h-8 px-4 rounded-[4px] mx-mono text-[12px] font-semibold transition-opacity hover:opacity-90 disabled:opacity-50"
              style={{
                backgroundColor: 'var(--mx-accent-solid)',
                color: 'var(--mx-on-accent)',
              }}
            >
              {submitting ? '验证中…' : '验证并连接'}
            </button>
          </div>
        </div>
      </form>
    </div>
  );

  return typeof document !== 'undefined'
    ? createPortal(modalContent, document.body)
    : modalContent;
};

export const App: React.FC<AppProps> = ({ extraNavTabs, renderExtraView }) => {
  const { theme, toggleTheme } = useTheme();
  const { tooltip } = useTooltip();

  const [authSession, setAuthSession] = useState<AuthSessionResponse | null>(null);
  const [authBootstrapped, setAuthBootstrapped] = useState<boolean>(false);
  const [tokenModalOpen, setTokenModalOpen] = useState<boolean>(false);

  const isRealtimeEnabled =
    authBootstrapped &&
    !(authSession?.auth_mode === 'token' && authSession.authenticated === false);

  const {
    overview,
    authExpired,
    wsState,
    rttMs,
    livePaused,
    pulseSeqByNode,
    latestAlertEvent,
    subscribeSwarmEvent,
    toggleLivePaused,
    refreshOverview,
    reconnectSocket,
  } = useMatrixSocket(isRealtimeEnabled);

  const [activeView, setActiveView] = useState<ActiveView>(() => {
    if (typeof window !== 'undefined') {
      return resolveInitialViewFromHash(window.location.hash);
    }
    return 'swarm';
  });

  const [preselectedSwarmId, setPreselectedSwarmId] = useState<string | null>(() => {
    if (typeof window !== 'undefined' && window.location.hash.startsWith('#swarm=')) {
      const parsed = parseSwarmHashParams(window.location.hash);
      if (parsed.swarmId && (parsed.seq != null || parsed.memberName)) {
        window.__MX_PENDING_SWARM_JUMP__ = {
          swarmId: parsed.swarmId,
          seq: parsed.seq,
          memberName: parsed.memberName,
          ts: Date.now(),
        };
      }
      return parsed.swarmId;
    }
    return null;
  });

  const [quotaSummary, setQuotaSummary] = useState<AiQuotaOverviewSummary | null>(null);
  const [activeLeasesCount, setActiveLeasesCount] = useState<number>(0);
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const toastIdRef = useRef(1);
  const authModeRef = useRef<AuthSessionResponse['auth_mode']>('local');
  authModeRef.current = authSession?.auth_mode || 'local';

  const pushToast = useCallback(
    (message: string, tone: 'info' | 'ok' | 'warn' | 'crit' = 'info') => {
      const id = toastIdRef.current++;
      setToasts((prev) => [...prev, { id, message, tone }]);
      window.setTimeout(() => {
        setToasts((prev) => prev.filter((t) => t.id !== id));
      }, 2600);
    },
    []
  );

  // 1. Bootstrap /api/v1/auth/session on launch to cache csrf_token and detect auth_mode
  const syncAuthSession = useCallback(async () => {
    try {
      const session = await api.getAuthSession();
      setAuthSession(session);
      if (session.auth_mode === 'token' && !session.authenticated) {
        setTokenModalOpen(true);
      }
      return session;
    } catch {
      // Fallback gracefully if endpoint is unreachable during dev startup
      return null;
    } finally {
      setAuthBootstrapped(true);
    }
  }, []);

  useEffect(() => {
    void syncAuthSession();
  }, [syncAuthSession]);

  // Open Admin Token Login modal automatically on 401 when auth_mode === 'token'
  useEffect(() => {
    return onUnauthorized(() => {
      void api
        .getAuthSession()
        .then((s) => {
          setAuthSession(s);
          if (s.auth_mode === 'token') {
            setTokenModalOpen(true);
          }
        })
        .catch(() => {
          if (authModeRef.current === 'token') {
            setTokenModalOpen(true);
          }
        });
    });
  }, []);

  const handleSwitchView = useCallback((nextView: ActiveView) => {
    setActiveView(nextView);
    if (typeof window !== 'undefined') {
      const targetHash =
        nextView === 'swarm'
          ? window.location.hash.startsWith('#swarm=')
            ? window.location.hash
            : '#swarm'
          : `#${nextView}`;
      if (window.location.hash !== targetHash) {
        try {
          window.history.replaceState(null, '', targetHash);
        } catch {
          // ignore history replace errors
        }
      }
    }
  }, []);

  // Sync URL hash changes (browser back/forward & deep links)
  useEffect(() => {
    const onHash = () => {
      const h = window.location.hash;
      if (h.startsWith('#swarm=')) {
        const parsed = parseSwarmHashParams(h);
        if (parsed.swarmId) {
          setPreselectedSwarmId(parsed.swarmId);
          if (parsed.seq != null || parsed.memberName) {
            const payload: MatrixSwarmJumpPayload = {
              swarmId: parsed.swarmId,
              seq: parsed.seq,
              memberName: parsed.memberName,
              ts: Date.now(),
            };
            window.__MX_PENDING_SWARM_JUMP__ = payload;
            window.dispatchEvent(
              new CustomEvent<MatrixSwarmJumpPayload>('mx:swarm-jump', { detail: payload })
            );
          }
        }
        setActiveView('swarm');
      } else if (h === '#swarm' || h === '' || h === '#') {
        setActiveView('swarm');
      } else if (h.startsWith('#quotas')) {
        setActiveView('quotas');
      } else if (h.startsWith('#nodes') || h.startsWith('#node=')) {
        setActiveView('nodes');
      } else if (h.length > 1) {
        setActiveView(h.slice(1));
      }
    };
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);

  const handleSwarmJump = useCallback((payload: MatrixSwarmJumpPayload) => {
    setPreselectedSwarmId(payload.swarmId);
    setActiveView('swarm');
  }, []);

  const desktopNotifications = useDesktopNotifications({
    activeView,
    preselectedSwarmId,
    subscribeSwarmEvent,
    latestAlertEvent,
    quotaSummary,
    onSwitchView: handleSwitchView,
    onJumpSwarm: handleSwarmJump,
    onToast: pushToast,
  });

  // Lightweight background poll + WS live update for AI subscription quota badge & active lease count in TopBar
  useEffect(() => {
    if (!isRealtimeEnabled) return;
    let active = true;
    const fetchBadges = () => {
      api
        .getAiQuotaOverview()
        .then((res) => {
          if (active) setQuotaSummary(res.summary);
        })
        .catch(() => {
          // ignore silent badge poll errors
        });
      api
        .getLeases(false)
        .then((res) => {
          if (active) setActiveLeasesCount(res.leases?.length ?? 0);
        })
        .catch(() => {
          // ignore silent badge poll errors
        });
    };
    fetchBadges();
    const id = window.setInterval(fetchBadges, 60_000);
    const unsub = subscribeSwarmEvent((ev) => {
      if (
        ev.event === 'quota_update' &&
        ev.data &&
        typeof ev.data === 'object' &&
        'summary' in ev.data
      ) {
        setQuotaSummary((ev.data as { summary: AiQuotaOverviewSummary }).summary);
      }
    });
    return () => {
      active = false;
      window.clearInterval(id);
      unsub();
    };
  }, [isRealtimeEnabled, subscribeSwarmEvent]);

  const handleOpenTokenModal = useCallback(() => {
    setTokenModalOpen(true);
  }, []);

  const handleCloseTokenModal = useCallback(() => {
    setTokenModalOpen(false);
  }, []);

  const handleTokenLoginSuccess = useCallback(async () => {
    setTokenModalOpen(false);
    await syncAuthSession();
    reconnectSocket();
    await refreshOverview();
    pushToast('Admin Token 验证通过，实时协同流已连接', 'ok');
  }, [pushToast, reconnectSocket, refreshOverview, syncAuthSession]);

  const handleLogout = useCallback(async () => {
    try {
      await api.logout();
      const s = await syncAuthSession();
      if (s?.auth_mode === 'token') {
        setTokenModalOpen(true);
      }
      pushToast('已安全退出当前会话', 'info');
    } catch (err) {
      pushToast(err instanceof Error ? err.message : '退出登录失败', 'crit');
    }
  }, [pushToast, syncAuthSession]);

  const nodes = overview?.nodes || [];
  const cluster = overview?.cluster || null;
  const extraRendered =
    activeView !== 'swarm' && activeView !== 'quotas' && activeView !== 'nodes'
      ? renderExtraView?.(activeView)
      : null;

  return (
    <div className="min-h-screen flex flex-col">
      <TopBar
        activeView={activeView}
        onSwitchView={handleSwitchView}
        extraNavTabs={extraNavTabs}
        nodes={nodes}
        pulseSeqByNode={pulseSeqByNode}
        wsState={wsState}
        rttMs={rttMs}
        livePaused={livePaused}
        onToggleLive={toggleLivePaused}
        theme={theme}
        onToggleTheme={toggleTheme}
        activeSwarmsCount={cluster?.active_swarms_count ?? 0}
        workingSwarmAgentsCount={cluster?.working_swarm_agents_count ?? 0}
        blockedSwarmAlertsCount={cluster?.blocked_swarm_alerts_count ?? 0}
        quotaMinPct={quotaSummary?.min_core_remaining_pct ?? null}
        quotaAlertLevel={quotaSummary?.alert_level ?? null}
        activeLeasesCount={activeLeasesCount}
        userEmail={authSession?.user_email || overview?.user_email || 'local@matrix.localhost'}
        authSession={authSession}
        authExpired={authExpired}
        onOpenTokenLogin={handleOpenTokenModal}
        onLogout={() => void handleLogout()}
        desktopNotifications={desktopNotifications}
      />

      <main className="max-w-[1440px] w-full mx-auto px-3 sm:px-5 xl:px-6 py-4 pb-12 flex-1">
        {activeView === 'quotas' ? (
          <QuotaConsoleView
            nodes={nodes}
            onNavigateView={(v) => handleSwitchView(v)}
            onToast={pushToast}
            onSummaryChange={setQuotaSummary}
            fetchOverview={() => api.getAiQuotaOverview()}
            triggerRefresh={() => api.refreshAiQuotas()}
          />
        ) : activeView === 'nodes' ? (
          <NodesLeasesView
            overviewNodes={nodes}
            onRefreshOverview={refreshOverview}
            onToast={pushToast}
            onActiveLeasesCountChange={setActiveLeasesCount}
          />
        ) : extraRendered != null ? (
          <>{extraRendered}</>
        ) : (
          <SwarmView
            nodes={nodes}
            preselectedSwarmId={preselectedSwarmId}
            subscribeSwarmEvent={subscribeSwarmEvent}
            onToast={pushToast}
            onSwarmChanged={() => void refreshOverview()}
            onOpenQuotas={() => handleSwitchView('quotas')}
          />
        )}
      </main>

      <AdminTokenLoginModal
        open={tokenModalOpen}
        canClose={Boolean(authSession?.authenticated)}
        onClose={handleCloseTokenModal}
        onSuccess={handleTokenLoginSuccess}
      />

      <FloatingTooltip tooltip={tooltip} />
      <ToastStack toasts={toasts} />
    </div>
  );
};

export default App;
