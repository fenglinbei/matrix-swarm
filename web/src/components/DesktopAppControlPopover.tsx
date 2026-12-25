import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  BellOff,
  BellRing,
  Check,
  Download,
  ExternalLink,
  Monitor,
  MonitorCheck,
  Send,
  ShieldAlert,
  Trash2,
} from 'lucide-react';
import type {
  DesktopNotificationItem,
  DesktopNotificationsController,
  DesktopNotifyCategory,
} from '../hooks/useDesktopNotifications';

interface DesktopAppControlPopoverProps {
  controller: DesktopNotificationsController;
}

function formatRelativeTime(tsMs: number): string {
  const diffSec = Math.max(0, Math.floor((Date.now() - tsMs) / 1000));
  if (diffSec < 15) return '刚刚';
  if (diffSec < 60) return `${diffSec}s 前`;
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m 前`;
  const d = new Date(tsMs);
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

function categoryMeta(category: DesktopNotifyCategory): {
  tag: string;
  color: string;
  bg: string;
} {
  switch (category) {
    case 'human':
      return { tag: '@HUMAN', color: 'var(--mx-warn-text)', bg: 'var(--mx-warn-tint)' };
    case 'blocker':
      return { tag: 'NO-GO', color: 'var(--mx-crit-text)', bg: 'var(--mx-crit-tint)' };
    case 'done':
      return { tag: 'DONE', color: 'var(--mx-ok-text)', bg: 'var(--mx-ok-tint)' };
    case 'milestone':
      return { tag: 'MILESTONE', color: 'var(--mx-accent-text)', bg: 'var(--mx-accent-tint)' };
    case 'crit':
      return { tag: 'CRIT', color: 'var(--mx-crit-text)', bg: 'var(--mx-crit-tint)' };
    default:
      return { tag: 'TEST', color: 'var(--mx-accent-text)', bg: 'var(--mx-accent-tint)' };
  }
}

interface SwitchRowProps {
  label: string;
  description?: string;
  checked: boolean;
  disabled?: boolean;
  onChange: () => void;
  compact?: boolean;
}

const SwitchRow: React.FC<SwitchRowProps> = ({
  label,
  description,
  checked,
  disabled = false,
  onChange,
  compact = false,
}) => {
  const visuallyOn = checked && !disabled;
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      disabled={disabled}
      onClick={onChange}
      className={`w-full flex items-center justify-between gap-3 text-left rounded-[4px] transition-colors ${
        compact ? 'px-2 py-1' : 'px-2 py-1.5'
      } ${disabled ? 'opacity-55 cursor-not-allowed' : 'hover:bg-[var(--mx-surface-inset)]'}`}
    >
      <div className="min-w-0">
        <div
          className={`${compact ? 'text-[11.5px]' : 'text-[12px]'} font-medium leading-tight`}
          style={{ color: 'var(--mx-text-primary)' }}
        >
          {label}
        </div>
        {description && (
          <div
            className="text-[10.5px] leading-snug mt-0.5"
            style={{ color: 'var(--mx-text-tertiary)' }}
          >
            {description}
          </div>
        )}
      </div>
      <span
        className="relative inline-flex shrink-0 w-7 h-4 rounded-full transition-colors items-center"
        style={{
          backgroundColor: visuallyOn ? 'var(--mx-accent-solid)' : 'var(--mx-surface-inset)',
          border: visuallyOn
            ? '1px solid var(--mx-accent-solid)'
            : '1px solid var(--mx-border-strong)',
        }}
      >
        <span
          className="inline-block w-2.5 h-2.5 rounded-full transition-transform"
          style={{
            backgroundColor: visuallyOn ? 'var(--mx-on-accent)' : 'var(--mx-text-tertiary)',
            transform: visuallyOn ? 'translateX(13px)' : 'translateX(2px)',
          }}
        />
      </span>
    </button>
  );
};

export const DesktopAppControlPopover: React.FC<DesktopAppControlPopoverProps> = ({
  controller,
}) => {
  const {
    isStandalone,
    canInstallPrompt,
    installPlatformHint,
    promptInstall,
    permission,
    prefs,
    updatePrefs,
    toggleMasterEnabled,
    sendTestNotification,
    history,
    unreadCount,
    markAllRead,
    clearHistory,
    openNotificationItem,
  } = controller;

  const [open, setOpen] = useState(false);
  const [installing, setInstalling] = useState(false);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const [panelPos, setPanelPos] = useState<{
    top: number;
    left: number;
    width: number;
    maxHeight: number;
  }>({
    top: 52,
    left: 12,
    width: 340,
    maxHeight: 520,
  });

  const reposition = useCallback(() => {
    if (typeof window === 'undefined') return;
    const anchor = triggerRef.current;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const margin = 12;
    const desiredWidth = vw < 640 ? vw - margin * 2 : 376;
    const width = Math.max(240, Math.min(376, desiredWidth, vw - margin * 2));

    let top = 54;
    let left = Math.max(margin, vw - width - margin);
    if (anchor) {
      const rect = anchor.getBoundingClientRect();
      top = Math.max(8, Math.round(rect.bottom + 6));
      if (vw >= 640) {
        left = Math.round(rect.right - width);
        if (left + width > vw - margin) left = vw - width - margin;
        if (left < margin) left = margin;
      } else {
        left = Math.max(margin, Math.round((vw - width) / 2));
      }
    }
    if (top > vh - 140) {
      top = Math.max(8, vh - 180);
    }
    const maxHeight = Math.max(140, vh - top - margin);
    setPanelPos({ top, left, width, maxHeight });
  }, []);

  useLayoutEffect(() => {
    if (!open) return;
    reposition();
  }, [open, reposition, history.length, permission, isStandalone, canInstallPrompt]);

  useEffect(() => {
    if (!open) return;
    const focusTimer = window.setTimeout(() => {
      const firstControl = panelRef.current?.querySelector<HTMLElement>(
        'button:not(:disabled), [href], input:not(:disabled)'
      );
      firstControl?.focus({ preventScroll: true });
    }, 0);

    const onPointerDown = (e: MouseEvent | PointerEvent) => {
      const target = e.target as Node | null;
      if (!target) return;
      if (triggerRef.current?.contains(target) || panelRef.current?.contains(target)) {
        return;
      }
      setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        setOpen(false);
        triggerRef.current?.focus();
      }
    };
    const onViewport = () => reposition();

    document.addEventListener('pointerdown', onPointerDown, true);
    document.addEventListener('keydown', onKey, true);
    window.addEventListener('resize', onViewport);
    window.addEventListener('scroll', onViewport, true);
    return () => {
      window.clearTimeout(focusTimer);
      document.removeEventListener('pointerdown', onPointerDown, true);
      document.removeEventListener('keydown', onKey, true);
      window.removeEventListener('resize', onViewport);
      window.removeEventListener('scroll', onViewport, true);
    };
  }, [open, reposition]);

  const isNotificationsActive = permission === 'granted' && prefs.enabled;

  const statusDotColor =
    permission === 'denied'
      ? 'var(--mx-crit-text)'
      : isNotificationsActive
      ? 'var(--mx-ok-text)'
      : 'var(--mx-text-tertiary)';

  const permissionBadge =
    permission === 'granted'
      ? prefs.enabled
        ? { label: '已开启', color: 'var(--mx-ok-text)', bg: 'var(--mx-ok-tint)' }
        : { label: '已静音', color: 'var(--mx-text-secondary)', bg: 'var(--mx-surface-inset)' }
      : permission === 'denied'
      ? { label: '已拦截', color: 'var(--mx-crit-text)', bg: 'var(--mx-crit-tint)' }
      : permission === 'unsupported'
      ? { label: '不支持', color: 'var(--mx-text-tertiary)', bg: 'var(--mx-surface-inset)' }
      : { label: '未授权', color: 'var(--mx-warn-text)', bg: 'var(--mx-warn-tint)' };

  const handleInstallClick = async () => {
    setInstalling(true);
    try {
      await promptInstall();
    } finally {
      setInstalling(false);
    }
  };

  const handleHistoryClick = (item: DesktopNotificationItem) => {
    openNotificationItem(item);
    setOpen(false);
  };

  const triggerAriaLabel =
    unreadCount > 0
      ? `桌面应用与系统级事件通知中心（${unreadCount} 条未读）`
      : '桌面应用与系统级事件通知中心';

  return (
    <div className="relative shrink-0">
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-haspopup="dialog"
        aria-label={triggerAriaLabel}
        title={
          isStandalone
            ? 'DESKTOP 独立桌面窗口 · 系统级事件通知中心'
            : canInstallPrompt
            ? '安装独立桌面应用 & 系统级事件通知中心'
            : '桌面应用 & 系统级事件通知中心'
        }
        className={`relative h-7 ${
          unreadCount > 0 ? 'pl-2 pr-2.5' : 'px-2'
        } rounded-[4px] border flex items-center gap-1.5 transition-colors ${
          open
            ? 'border-[var(--mx-accent)]'
            : canInstallPrompt && !isStandalone
            ? 'border-[rgb(var(--mx-accent-rgb)/0.45)] hover:border-[var(--mx-accent)]'
            : 'border-[var(--mx-border-default)] hover:border-[var(--mx-accent)]'
        }`}
        style={{
          backgroundColor: open ? 'var(--mx-surface-raised)' : 'var(--mx-surface)',
          color: 'var(--mx-text-secondary)',
        }}
      >
        {isStandalone ? (
          <MonitorCheck size={13.5} strokeWidth={1.6} style={{ color: 'var(--mx-accent-text)' }} />
        ) : canInstallPrompt ? (
          <Download size={13.5} strokeWidth={1.6} style={{ color: 'var(--mx-accent-text)' }} />
        ) : isNotificationsActive ? (
          <BellRing size={13.5} strokeWidth={1.6} style={{ color: 'var(--mx-ok-text)' }} />
        ) : (
          <BellOff size={13.5} strokeWidth={1.6} />
        )}

        {isStandalone ? (
          <span
            className="mx-mono text-[10px] font-semibold tracking-[0.06em] hidden lg:inline"
            style={{ color: 'var(--mx-accent-text)' }}
          >
            DESKTOP
          </span>
        ) : canInstallPrompt ? (
          <span
            className="mx-mono text-[10.5px] font-medium hidden 2xl:inline"
            style={{ color: 'var(--mx-accent-text)' }}
          >
            安装桌面版
          </span>
        ) : null}

        {unreadCount === 0 && (
          <span
            className="w-1.5 h-1.5 rounded-full shrink-0"
            style={{ backgroundColor: statusDotColor }}
          />
        )}

        {unreadCount > 0 && (
          <span
            className="absolute -top-1 -right-1 min-w-[14px] h-[14px] px-1 rounded-[2px] mx-mono text-[9.5px] font-semibold leading-[14px] text-center"
            style={{ backgroundColor: 'var(--mx-accent-solid)', color: 'var(--mx-on-accent)' }}
          >
            {unreadCount > 9 ? '9+' : unreadCount}
          </span>
        )}
      </button>

      {open &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={panelRef}
            role="dialog"
            aria-label="桌面应用与系统通知控制面板"
            className="mx-panel z-[85]"
            style={{
              position: 'fixed',
              top: panelPos.top,
              left: panelPos.left,
              width: panelPos.width,
              backgroundColor: 'var(--mx-surface-raised)',
              boxShadow: 'var(--mx-raised-shadow)',
            }}
          >
            <span className="mx-corners" />
            <div
              className="p-3 overflow-y-auto overflow-x-hidden rounded-[6px]"
              style={{ maxHeight: panelPos.maxHeight }}
            >

            {/* Section 1: PWA Desktop App */}
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <Monitor size={12.5} strokeWidth={1.6} style={{ color: 'var(--mx-accent-text)' }} />
                <span className="mx-micro">DESKTOP APP / PWA</span>
              </div>
              {isStandalone ? (
                <span
                  className="mx-mono text-[10px] font-semibold px-1.5 py-[2px] rounded-[3px] flex items-center gap-1"
                  style={{
                    backgroundColor: 'var(--mx-accent-tint)',
                    color: 'var(--mx-accent-text)',
                    border: '1px solid rgb(var(--mx-accent-rgb) / 0.35)',
                  }}
                >
                  <Check size={10} strokeWidth={2} />
                  DESKTOP
                </span>
              ) : canInstallPrompt ? (
                <button
                  type="button"
                  disabled={installing}
                  onClick={() => void handleInstallClick()}
                  className="h-6 px-2.5 rounded-[3px] mx-mono text-[11px] font-medium flex items-center gap-1 transition-opacity hover:opacity-90 disabled:opacity-60"
                  style={{
                    backgroundColor: 'var(--mx-accent-solid)',
                    color: 'var(--mx-on-accent)',
                  }}
                >
                  <Download size={11.5} strokeWidth={1.8} />
                  {installing ? '唤起中…' : '安装桌面应用'}
                </button>
              ) : (
                <span
                  className="mx-mono text-[10px] px-1.5 py-[2px] rounded-[3px]"
                  style={{
                    backgroundColor: 'var(--mx-surface-inset)',
                    color: 'var(--mx-text-tertiary)',
                  }}
                >
                  WEB TAB
                </span>
              )}
            </div>

            {!isStandalone && !canInstallPrompt && (
              <div
                className="mt-1.5 px-2 py-1.5 rounded-[4px] border text-[11px] leading-snug"
                style={{
                  backgroundColor: 'var(--mx-surface-inset)',
                  borderColor: 'var(--mx-border-subtle)',
                  color: 'var(--mx-text-secondary)',
                }}
              >
                {installPlatformHint}
              </div>
            )}

            <div
              className="my-2.5 border-t"
              style={{ borderColor: 'var(--mx-border-subtle)' }}
            />

            {/* Section 2: System Desktop Notifications */}
            <div className="flex items-center justify-between gap-2 mb-1.5">
              <div className="flex items-center gap-2 min-w-0">
                <span className="mx-micro">DESKTOP NOTIFICATIONS</span>
                <span
                  className="mx-mono text-[10px] px-1.5 py-[1px] rounded-[2px] shrink-0"
                  style={{
                    backgroundColor: permissionBadge.bg,
                    color: permissionBadge.color,
                  }}
                >
                  {permissionBadge.label}
                </span>
              </div>
              <button
                type="button"
                onClick={() => void sendTestNotification()}
                disabled={permission === 'unsupported'}
                className="h-6 px-2 rounded-[3px] border border-[var(--mx-border-default)] hover:border-[var(--mx-accent)] mx-mono text-[10.5px] flex items-center gap-1 transition-colors disabled:opacity-45 shrink-0"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  color: 'var(--mx-text-secondary)',
                }}
                title="立即发送一条系统级测试通知（验证弹窗与点击跳转）"
              >
                <Send size={10.5} strokeWidth={1.7} />
                发送测试通知
              </button>
            </div>

            {permission === 'denied' && (
              <div
                className="mb-2 px-2 py-1.5 rounded-[4px] border flex items-start gap-1.5 text-[11px] leading-snug"
                style={{
                  backgroundColor: 'var(--mx-crit-tint)',
                  borderColor: 'rgb(var(--mx-crit-rgb) / 0.32)',
                  color: 'var(--mx-crit-text)',
                }}
              >
                <ShieldAlert size={13} strokeWidth={1.7} className="shrink-0 mt-0.5" />
                <span>浏览器已拦截此站点通知权限，请在地址栏站点设置中改为“允许”。</span>
              </div>
            )}

            <div
              className="rounded-[4px] border p-1 space-y-0.5"
              style={{
                backgroundColor: 'var(--mx-surface)',
                borderColor: 'var(--mx-border-subtle)',
              }}
            >
              <SwitchRow
                label={
                  permission === 'default'
                    ? '开启系统级桌面通知（请求授权）'
                    : '桌面事件通知总开关'
                }
                checked={isNotificationsActive}
                disabled={permission === 'unsupported' || permission === 'denied'}
                onChange={() => void toggleMasterEnabled()}
              />
              <SwitchRow
                label="仅窗口在后台或未聚焦该工作群时弹窗"
                description="前台正查看同一工作群时免打扰，仍保留下方历史记录"
                checked={prefs.onlyWhenUnfocused}
                disabled={!isNotificationsActive}
                onChange={() => updatePrefs({ onlyWhenUnfocused: !prefs.onlyWhenUnfocused })}
              />
            </div>

            <div className="mt-2 space-y-0.5">
              <SwitchRow
                compact
                label="@human 门铃与人工审批"
                description="@human / @all 提及、human_approve 待合入节点"
                checked={prefs.humanDoorbell}
                disabled={!isNotificationsActive}
                onChange={() => updatePrefs({ humanDoorbell: !prefs.humanDoorbell })}
              />
              <SwitchRow
                compact
                label="NO-GO / 阻塞与额度熔断"
                description="[blocker]/[blocked]、独立 NO-GO 裁决及新进入 blocked 成员"
                checked={prefs.blockerAndNoGo}
                disabled={!isNotificationsActive}
                onChange={() => updatePrefs({ blockerAndNoGo: !prefs.blockerAndNoGo })}
              />
              <SwitchRow
                compact
                label="工作群结项 [done]"
                description="工作群完成收口与总控 [done] 里程碑"
                checked={prefs.swarmDone}
                disabled={!isNotificationsActive}
                onChange={() => updatePrefs({ swarmDone: !prefs.swarmDone })}
              />
              <div className="pl-3">
                <SwitchRow
                  compact
                  label="同时订阅 [checkpoint] / [merged] 过程里程碑"
                  checked={prefs.swarmMilestones}
                  disabled={!isNotificationsActive}
                  onChange={() => updatePrefs({ swarmMilestones: !prefs.swarmMilestones })}
                />
              </div>
              <SwitchRow
                compact
                label="集群严重告警 (CRIT)"
                description="新触发硬件/节点 CRIT 告警或 AI 订阅额度跌入 crit"
                checked={prefs.clusterCritAlerts}
                disabled={!isNotificationsActive}
                onChange={() => updatePrefs({ clusterCritAlerts: !prefs.clusterCritAlerts })}
              />
            </div>

            <div
              className="my-2.5 border-t"
              style={{ borderColor: 'var(--mx-border-subtle)' }}
            />

            {/* Section 3: Recent 15 Desktop Notifications */}
            <div className="flex items-center justify-between gap-2 mb-1.5">
              <span className="mx-micro">RECENT HISTORY ({history.length}/15)</span>
              {history.length > 0 && (
                <div className="flex items-center gap-2">
                  {unreadCount > 0 && (
                    <button
                      type="button"
                      onClick={markAllRead}
                      className="mx-mono text-[10.5px] transition-colors hover:underline"
                      style={{ color: 'var(--mx-accent-text)' }}
                    >
                      全部已读
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={clearHistory}
                    className="mx-mono text-[10.5px] flex items-center gap-0.5 transition-colors hover:text-[var(--mx-text-primary)]"
                    style={{ color: 'var(--mx-text-tertiary)' }}
                  >
                    <Trash2 size={10.5} strokeWidth={1.6} />
                    清空
                  </button>
                </div>
              )}
            </div>

            {history.length === 0 ? (
              <div
                className="px-2.5 py-3 rounded-[4px] border text-center text-[11px]"
                style={{
                  backgroundColor: 'var(--mx-surface-inset)',
                  borderColor: 'var(--mx-border-subtle)',
                  color: 'var(--mx-text-tertiary)',
                }}
              >
                暂无桌面通知记录 · 命中事件或点击「发送测试通知」后将显示于此
              </div>
            ) : (
              <div className="max-h-52 overflow-y-auto space-y-1 pr-0.5">
                {history.map((item) => {
                  const meta = categoryMeta(item.category);
                  return (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => handleHistoryClick(item)}
                      className={`w-full text-left px-2 py-1.5 rounded-[4px] border transition-colors group ${
                        item.read
                          ? 'border-[var(--mx-border-subtle)] hover:border-[var(--mx-accent)]'
                          : 'border-[rgb(var(--mx-accent-rgb)/0.32)] hover:border-[var(--mx-accent)]'
                      }`}
                      style={{
                        backgroundColor: item.read
                          ? 'var(--mx-surface)'
                          : 'var(--mx-surface-inset)',
                      }}
                    >
                      <div className="flex items-center justify-between gap-1.5">
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span
                            className="mx-mono text-[9.5px] font-semibold px-1 py-[0.5px] rounded-[2px] shrink-0"
                            style={{ backgroundColor: meta.bg, color: meta.color }}
                          >
                            {meta.tag}
                          </span>
                          <span
                            className="text-[11.5px] font-medium truncate"
                            style={{ color: 'var(--mx-text-primary)' }}
                          >
                            {item.title}
                          </span>
                        </div>
                        <div className="flex items-center gap-1 shrink-0">
                          {item.deliveredOs && (
                            <span
                              className="mx-mono text-[9px] px-1 rounded-[2px]"
                              style={{
                                backgroundColor: 'var(--mx-surface-inset)',
                                color: 'var(--mx-text-tertiary)',
                              }}
                              title="已通过系统桌面弹窗推送"
                            >
                              OS
                            </span>
                          )}
                          <span
                            className="mx-mono text-[10px]"
                            style={{ color: 'var(--mx-text-tertiary)' }}
                          >
                            {formatRelativeTime(item.ts)}
                          </span>
                          <ExternalLink
                            size={10.5}
                            strokeWidth={1.6}
                            className="opacity-0 group-hover:opacity-100 transition-opacity"
                            style={{ color: 'var(--mx-accent-text)' }}
                          />
                        </div>
                      </div>
                      <div
                        className="text-[11px] leading-snug mt-0.5 line-clamp-2"
                        style={{ color: 'var(--mx-text-secondary)' }}
                      >
                        {item.body}
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
            </div>
          </div>,
          document.body
        )}
    </div>
  );
};
