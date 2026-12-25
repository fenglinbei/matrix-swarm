import React, { useEffect, useRef, useState } from 'react';
import { AlertTriangle, ChevronDown, KeyRound, LogOut, Moon, Sun } from 'lucide-react';
import type { DesktopNotificationsController } from '../hooks/useDesktopNotifications';
import type { WsConnectionState } from '../hooks/useMatrixSocket';
import type { ThemeMode } from '../hooks/useTheme';
import type { AuthSessionResponse, OverviewNode } from '../types/telemetry';
import { getVisualStatus, statusColor } from '../utils/format';
import { DesktopAppControlPopover } from './DesktopAppControlPopover';

export type ActiveView = 'swarm' | 'quotas' | 'nodes' | string;

export interface ExtraNavTab {
  id: string;
  label: string;
  badge?: React.ReactNode;
}

interface TopBarProps {
  activeView: ActiveView;
  onSwitchView: (view: ActiveView) => void;
  extraNavTabs?: ExtraNavTab[];
  nodes: OverviewNode[];
  pulseSeqByNode: Record<string, number>;
  wsState: WsConnectionState;
  rttMs: number | null;
  livePaused: boolean;
  onToggleLive: () => void;
  theme: ThemeMode;
  onToggleTheme: () => void;
  activeSwarmsCount?: number;
  workingSwarmAgentsCount?: number;
  blockedSwarmAlertsCount?: number;
  quotaMinPct?: number | null;
  quotaAlertLevel?: 'ok' | 'warn' | 'crit' | 'nodata' | null;
  activeLeasesCount?: number;
  userEmail: string;
  authSession?: AuthSessionResponse | null;
  authExpired: boolean;
  onOpenTokenLogin?: () => void;
  onLogout?: () => void;
  desktopNotifications?: DesktopNotificationsController;
}

const LOGO_SLOT_NODE_IDX = [0, 1, 2, 3, 4, 5, -1, 6, -1];

export const TopBar: React.FC<TopBarProps> = ({
  activeView,
  onSwitchView,
  extraNavTabs = [],
  nodes,
  pulseSeqByNode,
  wsState,
  rttMs,
  livePaused,
  onToggleLive,
  theme,
  onToggleTheme,
  activeSwarmsCount = 0,
  workingSwarmAgentsCount = 0,
  blockedSwarmAlertsCount = 0,
  quotaMinPct = null,
  quotaAlertLevel = null,
  activeLeasesCount = 0,
  userEmail,
  authSession = null,
  authExpired,
  onOpenTokenLogin,
  onLogout,
  desktopNotifications,
}) => {
  const [userMenuOpen, setUserMenuOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const onDocPointerDown = (e: MouseEvent | PointerEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setUserMenuOpen(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setUserMenuOpen(false);
    };
    document.addEventListener('pointerdown', onDocPointerDown, true);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('pointerdown', onDocPointerDown, true);
      document.removeEventListener('keydown', onKey);
    };
  }, []);

  const authMode = authSession?.auth_mode || 'local';
  const effectiveEmail = authSession?.user_email || userEmail || 'local@matrix.localhost';
  const initials = (effectiveEmail || 'MX').slice(0, 2).toUpperCase();
  const isReconnecting = wsState === 'reconnecting' || wsState === 'connecting';
  const onlineNodesCount = nodes.filter((n) => n.status === 'online' || n.status === 'stale').length;

  const pillDotColor =
    wsState === 'connected'
      ? 'var(--mx-accent)'
      : wsState === 'paused' || wsState === 'reconnecting'
      ? 'var(--mx-warn)'
      : 'var(--mx-text-tertiary)';

  const pillTextColor =
    wsState === 'connected'
      ? 'var(--mx-accent-text)'
      : wsState === 'paused' || wsState === 'reconnecting'
      ? 'var(--mx-warn-text)'
      : 'var(--mx-text-tertiary)';

  const pillLabel =
    wsState === 'connected'
      ? 'LIVE'
      : wsState === 'paused'
      ? 'PAUSED'
      : wsState === 'reconnecting'
      ? 'RECONNECTING'
      : 'CONNECTING';

  const hubHostLabel =
    typeof window !== 'undefined' && window.location.host
      ? window.location.host
      : '127.0.0.1:18770';

  const proxyLoginUrl =
    authSession?.login_url ||
    `/oauth2/start?rd=${encodeURIComponent(
      typeof window !== 'undefined' ? window.location.href : 'http://127.0.0.1:18770/'
    )}`;

  const authModeLabel =
    authMode === 'token'
      ? 'Admin Token + CSRF'
      : authMode === 'proxy'
      ? 'Zero-Trust Proxy'
      : 'Loopback Local + CSRF';

  const showAuthBanner =
    authExpired || (authMode === 'token' && authSession != null && !authSession.authenticated);

  return (
    <>
      {/* 2px top warn bar on disconnect / reconnecting */}
      {isReconnecting && !showAuthBanner && (
        <div
          className="fixed top-0 left-0 right-0 h-[2px] z-50"
          style={{ backgroundColor: 'var(--mx-warn)' }}
        />
      )}

      {/* 401 Session Expired / Unauthenticated Banner */}
      {showAuthBanner && (
        <div
          className="sticky top-0 z-50 px-4 py-2 border-b flex flex-wrap items-center justify-between gap-2 mx-mono text-[12px]"
          style={{
            backgroundColor: 'var(--mx-crit-tint)',
            borderColor: 'rgb(var(--mx-crit-rgb) / 0.4)',
            color: 'var(--mx-crit-text)',
          }}
        >
          <div className="flex items-center gap-2">
            <AlertTriangle size={14} strokeWidth={1.5} />
            <span>
              {authMode === 'token'
                ? '当前中枢开启了 Admin Token 鉴权，请验证令牌以连接实时协同流'
                : '认证会话已过期 (401 Unauthorized)，实时遥测流已中断'}
            </span>
          </div>
          {authMode === 'token' ? (
            <button
              type="button"
              onClick={onOpenTokenLogin}
              className="px-2.5 py-1 rounded-[4px] border font-medium inline-flex items-center gap-1.5 transition-colors hover:opacity-90"
              style={{
                backgroundColor: 'var(--mx-crit-solid)',
                borderColor: 'var(--mx-crit-solid)',
                color: 'var(--mx-on-crit)',
              }}
            >
              <KeyRound size={12} />
              <span>Admin Token 登录</span>
            </button>
          ) : (
            <a
              href={proxyLoginUrl}
              className="px-2.5 py-1 rounded-[4px] border font-medium transition-colors hover:opacity-90"
              style={{
                backgroundColor: 'var(--mx-crit-solid)',
                borderColor: 'var(--mx-crit-solid)',
                color: 'var(--mx-on-crit)',
              }}
            >
              重新登录
            </a>
          )}
        </div>
      )}

      <header
        className="sticky top-0 z-40 min-h-12 md:h-12 border-b px-2.5 sm:px-4 xl:px-6 flex flex-wrap md:flex-nowrap items-center justify-between gap-x-2 gap-y-0"
        style={{
          backgroundColor: 'var(--mx-bg-shell)',
          borderColor: 'var(--mx-border-subtle)',
        }}
      >
        {/* Left: 3x3 Dynamic Matrix Logo + Wordmark */}
        <div className="flex items-center gap-2.5 h-11 md:h-12 shrink-0">
          <button
            type="button"
            onClick={() => onSwitchView('swarm')}
            className="flex items-center gap-2 group focus:outline-none"
            title="返回 Swarm 协同驾驶舱"
          >
            <div
              className="grid grid-cols-3 gap-[2.5px] w-4 h-4 shrink-0"
              aria-label="Matrix Swarm live node logo"
            >
              {LOGO_SLOT_NODE_IDX.map((nodeIdx, pos) => {
                if (nodeIdx === -1) {
                  return (
                    <span
                      key={`anchor-${pos}`}
                      className="w-[3.5px] h-[3.5px] rounded-[1px]"
                      style={{ backgroundColor: 'var(--mx-border-default)', opacity: 0.45 }}
                    />
                  );
                }
                const n = nodes[nodeIdx];
                if (!n) {
                  return (
                    <span
                      key={`empty-${pos}`}
                      className="w-[3.5px] h-[3.5px] rounded-[1px]"
                      style={{ backgroundColor: 'var(--mx-offline)', opacity: 0.4 }}
                    />
                  );
                }
                const vs = getVisualStatus(n);
                const col = statusColor(vs);
                const seq = pulseSeqByNode[n.id] || 0;
                return (
                  <span
                    key={`${n.id}-${seq}`}
                    className={`w-[3.5px] h-[3.5px] rounded-[1px] transition-colors ${
                      seq > 0 ? 'mx-dot-flash' : ''
                    }`}
                    style={{
                      backgroundColor: col,
                      opacity: vs === 'sleep' ? 0.65 : 1,
                    }}
                    title={`${n.slot_code} · ${n.display_name} (${n.status})`}
                  />
                );
              })}
            </div>
            <span
              className="mx-mono text-[14px] font-semibold tracking-[0.06em]"
              style={{ color: 'var(--mx-text-primary)' }}
            >
              MATRIX
            </span>
            <span
              className="mx-mono text-[12px] hidden sm:inline"
              style={{ color: 'var(--mx-accent-text)' }}
            >
              /swarm
            </span>
          </button>

          <span
            className="h-4 w-px hidden md:block"
            style={{ backgroundColor: 'var(--mx-border-subtle)' }}
          />
        </div>

        {/* Center: 3 High-Density Primary Tabs + Optional Extension Slot */}
        <nav
          className="order-3 w-[calc(100%+1.25rem)] -mx-2.5 px-2.5 sm:w-[calc(100%+2rem)] sm:-mx-4 sm:px-4 h-9 border-t md:order-none md:w-auto md:flex-1 md:min-w-0 md:h-12 md:border-t-0 md:mx-0 md:px-0 flex items-center gap-1 lg:gap-2 overflow-x-auto"
          style={{ borderColor: 'var(--mx-border-subtle)' }}
          aria-label="主导航"
        >
          {/* Tab 1: Swarm */}
          <button
            type="button"
            onClick={() => onSwitchView('swarm')}
            className="relative h-full px-2.5 sm:px-3 text-[13px] font-medium flex items-center gap-1.5 transition-colors shrink-0"
            style={{
              color:
                activeView === 'swarm'
                  ? 'var(--mx-text-primary)'
                  : 'var(--mx-text-secondary)',
            }}
          >
            <span>Swarm</span>
            {(activeSwarmsCount > 0 || blockedSwarmAlertsCount > 0) && (
              <span
                className="mx-mono text-[10.5px] px-1.5 py-[1px] rounded-[2px]"
                style={{
                  backgroundColor:
                    blockedSwarmAlertsCount > 0
                      ? 'var(--mx-warn-tint)'
                      : workingSwarmAgentsCount > 0
                      ? 'var(--mx-ok-tint)'
                      : 'var(--mx-accent-tint)',
                  color:
                    blockedSwarmAlertsCount > 0
                      ? 'var(--mx-warn-text)'
                      : workingSwarmAgentsCount > 0
                      ? 'var(--mx-ok-text)'
                      : 'var(--mx-accent-text)',
                }}
                title={
                  blockedSwarmAlertsCount > 0
                    ? `${blockedSwarmAlertsCount} 个成员待审阅合入或配额阻塞`
                    : `${activeSwarmsCount} 个活跃 Swarm · ${workingSwarmAgentsCount} 个执行中 Agent`
                }
              >
                {blockedSwarmAlertsCount > 0
                  ? `!${blockedSwarmAlertsCount}`
                  : workingSwarmAgentsCount > 0
                  ? workingSwarmAgentsCount
                  : activeSwarmsCount}
              </span>
            )}
            {activeView === 'swarm' && (
              <span
                className="absolute left-1.5 right-1.5 bottom-0 h-[2px]"
                style={{ backgroundColor: 'var(--mx-accent)' }}
              />
            )}
          </button>

          {/* Tab 2: AI 额度台 */}
          <button
            type="button"
            onClick={() => onSwitchView('quotas')}
            className="relative h-full px-2.5 sm:px-3 text-[13px] font-medium flex items-center gap-1.5 transition-colors shrink-0"
            style={{
              color:
                activeView === 'quotas'
                  ? 'var(--mx-text-primary)'
                  : 'var(--mx-text-secondary)',
            }}
          >
            <span>AI 额度台</span>
            {quotaMinPct != null && (
              <span
                className="mx-mono text-[10.5px] px-1.5 py-[1px] rounded-[2px]"
                style={{
                  backgroundColor:
                    quotaAlertLevel === 'crit'
                      ? 'var(--mx-crit-tint)'
                      : quotaAlertLevel === 'warn'
                      ? 'var(--mx-warn-tint)'
                      : 'var(--mx-surface-inset)',
                  color:
                    quotaAlertLevel === 'crit'
                      ? 'var(--mx-crit-text)'
                      : quotaAlertLevel === 'warn'
                      ? 'var(--mx-warn-text)'
                      : 'var(--mx-text-tertiary)',
                }}
                title={`核心 AI 订阅最低剩余额度 ${quotaMinPct.toFixed(1)}%`}
              >
                {quotaAlertLevel === 'crit' ? '!' : ''}
                {quotaMinPct < 10 ? quotaMinPct.toFixed(1) : quotaMinPct.toFixed(0)}%
              </span>
            )}
            {activeView === 'quotas' && (
              <span
                className="absolute left-1.5 right-1.5 bottom-0 h-[2px]"
                style={{ backgroundColor: 'var(--mx-accent)' }}
              />
            )}
          </button>

          {/* Tab 3: 节点与 GPU 租约 */}
          <button
            type="button"
            onClick={() => onSwitchView('nodes')}
            className="relative h-full px-2.5 sm:px-3 text-[13px] font-medium flex items-center gap-1.5 transition-colors shrink-0 hover:opacity-90"
            style={{
              color:
                activeView === 'nodes'
                  ? 'var(--mx-text-primary)'
                  : 'var(--mx-text-secondary)',
            }}
          >
            <span>节点与 GPU 租约</span>
            <span
              className="mx-mono text-[10.5px] px-1.5 py-[1px] rounded-[2px]"
              style={{
                backgroundColor:
                  activeLeasesCount > 0 ? 'var(--mx-accent-tint)' : 'var(--mx-surface-inset)',
                color:
                  activeLeasesCount > 0 ? 'var(--mx-accent-text)' : 'var(--mx-text-tertiary)',
              }}
              title={
                activeLeasesCount > 0
                  ? `${onlineNodesCount}/${nodes.length} 在线节点 · ${activeLeasesCount} 个活跃租约锁`
                  : `${onlineNodesCount}/${nodes.length} 在线节点`
              }
            >
              {nodes.length > 0 ? `${onlineNodesCount}/${nodes.length}` : '0'}
              {activeLeasesCount > 0 ? ` · 🔒${activeLeasesCount}` : ''}
            </span>
            {activeView === 'nodes' && (
              <span
                className="absolute left-1.5 right-1.5 bottom-0 h-[2px]"
                style={{ backgroundColor: 'var(--mx-accent)' }}
              />
            )}
          </button>

          {/* Downstream Plugin Extension Slot */}
          {extraNavTabs.map((tab) => {
            const isTabActive = activeView === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                onClick={() => onSwitchView(tab.id)}
                className="relative h-full px-2.5 sm:px-3 text-[13px] font-medium flex items-center gap-1.5 transition-colors shrink-0 hover:opacity-90"
                style={{
                  color: isTabActive
                    ? 'var(--mx-text-primary)'
                    : 'var(--mx-text-secondary)',
                }}
              >
                <span>{tab.label}</span>
                {tab.badge}
                {isTabActive && (
                  <span
                    className="absolute left-1.5 right-1.5 bottom-0 h-[2px]"
                    style={{ backgroundColor: 'var(--mx-accent)' }}
                  />
                )}
              </button>
            );
          })}
        </nav>

        {/* Right Controls */}
        <div className="flex items-center gap-1.5 sm:gap-2 h-11 md:h-12 shrink-0">
          {/* LIVE Pulse Pill */}
          <button
            type="button"
            onClick={onToggleLive}
            title={livePaused ? '点击恢复实时推送' : '点击暂停实时推送'}
            className="flex items-center gap-1.5 px-2 sm:px-2.5 h-7 rounded-[4px] border border-[var(--mx-border-default)] mx-mono text-[11px] transition-colors hover:border-[var(--mx-accent)]"
            style={{
              backgroundColor: 'var(--mx-surface)',
              color: 'var(--mx-text-primary)',
            }}
          >
            <span
              className={`w-1.5 h-1.5 rounded-full ${
                wsState === 'connected' ? 'mx-live-dot' : ''
              }`}
              style={{ backgroundColor: pillDotColor }}
            />
            <span
              className="font-medium tracking-[0.04em]"
              style={{ color: pillTextColor }}
            >
              {pillLabel}
            </span>
            <span className="hidden sm:inline" style={{ color: 'var(--mx-text-tertiary)' }}>
              ·
            </span>
            <span className="hidden sm:inline" style={{ color: 'var(--mx-text-secondary)' }}>
              5s
            </span>
            <span className="hidden md:inline" style={{ color: 'var(--mx-text-tertiary)' }}>
              ·
            </span>
            <span
              className="hidden md:inline min-w-[3.8ch] text-right"
              style={{ color: 'var(--mx-text-tertiary)' }}
            >
              {wsState === 'connected' && rttMs != null ? `${rttMs}ms` : '—'}
            </span>
          </button>

          {/* Theme Switcher */}
          <button
            type="button"
            onClick={onToggleTheme}
            title="切换深色 / 绘图纸浅色主题"
            aria-label="切换主题"
            className="w-7 h-7 rounded-[4px] border flex items-center justify-center transition-colors hover:border-[var(--mx-accent)]"
            style={{
              backgroundColor: 'var(--mx-surface)',
              borderColor: 'var(--mx-border-default)',
              color: 'var(--mx-text-secondary)',
            }}
          >
            {theme === 'dark' ? (
              <Sun size={14} strokeWidth={1.5} />
            ) : (
              <Moon size={14} strokeWidth={1.5} />
            )}
          </button>

          {/* PWA Desktop App & System Event Notifications Control */}
          {desktopNotifications && (
            <DesktopAppControlPopover controller={desktopNotifications} />
          )}

          {/* User Account & Auth Mode Menu */}
          <div className="relative" ref={menuRef}>
            <button
              type="button"
              onClick={() => setUserMenuOpen((v) => !v)}
              className="flex items-center gap-1.5 h-7 pl-1 pr-1.5 sm:pr-2 rounded-[4px] border border-[var(--mx-border-default)] transition-colors hover:border-[var(--mx-accent)]"
              style={{
                backgroundColor: 'var(--mx-surface)',
              }}
            >
              <span
                className="w-5 h-5 rounded-[3px] flex items-center justify-center mx-mono text-[10px] font-semibold"
                style={{
                  backgroundColor: 'var(--mx-accent-tint)',
                  color: 'var(--mx-accent-text)',
                  border: '1px solid rgb(var(--mx-accent-rgb) / 0.3)',
                }}
              >
                {initials}
              </span>
              <span
                className="mx-mono text-[11.5px] hidden xl:inline"
                style={{ color: 'var(--mx-text-secondary)' }}
              >
                {effectiveEmail}
              </span>
              <ChevronDown
                size={12}
                strokeWidth={1.6}
                style={{ color: 'var(--mx-text-tertiary)' }}
              />
            </button>

            {userMenuOpen && (
              <div
                className="right-0 mt-1.5 w-64 max-w-[calc(100vw-24px)] mx-panel p-3 z-50"
                style={{
                  position: 'absolute',
                  backgroundColor: 'var(--mx-surface-raised)',
                  boxShadow: 'var(--mx-raised-shadow)',
                }}
              >
                <span className="mx-corners" />
                <div className="mx-micro mb-1">AUTHENTICATED SESSION</div>
                <div
                  className="mx-mono text-[12px] font-medium truncate"
                  style={{ color: 'var(--mx-text-primary)' }}
                >
                  {effectiveEmail}
                </div>
                <div
                  className="text-[11.5px] mt-0.5 flex items-center gap-1.5"
                  style={{ color: 'var(--mx-text-tertiary)' }}
                >
                  <span
                    className="w-1.5 h-1.5 rounded-full"
                    style={{
                      backgroundColor:
                        authSession?.authenticated === false
                          ? 'var(--mx-warn)'
                          : 'var(--mx-ok)',
                    }}
                  />
                  <span>
                    {authSession?.authenticated === false ? '待鉴权' : '已认证'} · {authMode.toUpperCase()}
                  </span>
                </div>
                <div
                  className="my-2.5 border-t"
                  style={{ borderColor: 'var(--mx-border-subtle)' }}
                />
                <div
                  className="flex items-center justify-between text-[11.5px] gap-2"
                  style={{ color: 'var(--mx-text-secondary)' }}
                >
                  <span>Hub</span>
                  <span className="mx-mono truncate">{hubHostLabel}</span>
                </div>
                <div
                  className="flex items-center justify-between text-[11.5px] mt-1 gap-2"
                  style={{ color: 'var(--mx-text-secondary)' }}
                >
                  <span>Auth</span>
                  <span className="mx-mono truncate">{authModeLabel}</span>
                </div>

                {authMode === 'token' && (
                  <div className="mt-3 flex items-center gap-1.5">
                    {onOpenTokenLogin && (
                      <button
                        type="button"
                        onClick={() => {
                          setUserMenuOpen(false);
                          onOpenTokenLogin();
                        }}
                        className="flex-1 h-7 rounded-[4px] border text-[11.5px] mx-mono inline-flex items-center justify-center gap-1 transition-colors hover:border-[var(--mx-accent)]"
                        style={{
                          borderColor: 'var(--mx-border-default)',
                          color: 'var(--mx-text-secondary)',
                        }}
                      >
                        <KeyRound size={11} />
                        <span>{authSession?.authenticated ? '更换令牌' : '输入令牌'}</span>
                      </button>
                    )}
                    {authSession?.authenticated && onLogout && (
                      <button
                        type="button"
                        onClick={() => {
                          setUserMenuOpen(false);
                          onLogout();
                        }}
                        className="h-7 px-2.5 rounded-[4px] border text-[11.5px] mx-mono inline-flex items-center justify-center gap-1 transition-colors hover:border-[var(--mx-crit)] hover:text-[var(--mx-crit-text)]"
                        style={{
                          borderColor: 'var(--mx-border-default)',
                          color: 'var(--mx-text-secondary)',
                        }}
                      >
                        <LogOut size={11} />
                        <span>登出</span>
                      </button>
                    )}
                  </div>
                )}

                {authMode === 'proxy' && (
                  <a
                    href={proxyLoginUrl}
                    className="mt-3 w-full h-7 rounded-[4px] border text-[12px] flex items-center justify-center transition-colors hover:border-[var(--mx-accent)]"
                    style={{
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-secondary)',
                    }}
                  >
                    切换 / 重新鉴权
                  </a>
                )}
              </div>
            )}
          </div>
        </div>
      </header>
    </>
  );
};
