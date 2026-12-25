import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../api/client';
import type { ActiveView } from '../components/TopBar';
import type {
  AiQuotaAlertLevel,
  AiQuotaOverviewSummary,
  AlertEvent,
  SwarmEventFrame,
  SwarmMember,
  SwarmMergePolicy,
  SwarmMessage,
  SwarmStatus,
} from '../types/telemetry';

export const DESKTOP_NOTIFY_PREFS_KEY = 'mx-desktop-notify-prefs';
const DESKTOP_NOTIFY_HISTORY_KEY = 'mx-desktop-notify-history';
const MAX_DEDUPE_KEYS = 250;
const MAX_HISTORY_ITEMS = 15;

export interface BeforeInstallPromptEvent extends Event {
  readonly platforms: string[];
  readonly userChoice: Promise<{ outcome: 'accepted' | 'dismissed'; platform: string }>;
  prompt(): Promise<void>;
}

export type NotificationPermissionState = 'granted' | 'denied' | 'default' | 'unsupported';
export type DesktopNotifyCategory = 'human' | 'blocker' | 'done' | 'milestone' | 'crit' | 'test';
export type DesktopNotifyTone = 'info' | 'ok' | 'warn' | 'crit';

export interface DesktopNotifyPrefs {
  enabled: boolean;
  onlyWhenUnfocused: boolean;
  humanDoorbell: boolean;
  blockerAndNoGo: boolean;
  swarmDone: boolean;
  swarmMilestones: boolean;
  clusterCritAlerts: boolean;
}

export interface DesktopNotificationTarget {
  view: ActiveView;
  swarmId?: string | null;
  seq?: number | null;
  memberName?: string | null;
  nodeId?: string | null;
  alertId?: string | null;
}

export interface DesktopNotificationItem {
  id: string;
  category: DesktopNotifyCategory;
  tone: DesktopNotifyTone;
  title: string;
  body: string;
  ts: number;
  deliveredOs: boolean;
  read: boolean;
  target: DesktopNotificationTarget;
}

export interface MatrixSwarmJumpPayload {
  swarmId: string;
  seq?: number | null;
  memberName?: string | null;
  ts: number;
}

declare global {
  interface Window {
    __MX_PENDING_SWARM_JUMP__?: MatrixSwarmJumpPayload;
    __MX_ACTIVE_SWARM_ID__?: string | null;
  }
}

export const DEFAULT_DESKTOP_NOTIFY_PREFS: DesktopNotifyPrefs = {
  enabled: true,
  onlyWhenUnfocused: true,
  humanDoorbell: true,
  blockerAndNoGo: true,
  swarmDone: true,
  swarmMilestones: false,
  clusterCritAlerts: true,
};

interface CachedSwarmMeta {
  title: string;
  status: SwarmStatus;
  mergePolicy?: SwarmMergePolicy;
}

interface MemberBlockSnapshot {
  isBlocked: boolean;
  blockReason: string | null;
  transitionSeq: number;
}

export interface UseDesktopNotificationsOptions {
  activeView: ActiveView;
  preselectedSwarmId: string | null;
  subscribeSwarmEvent: (cb: (ev: SwarmEventFrame) => void) => () => void;
  latestAlertEvent: AlertEvent | null;
  quotaSummary: AiQuotaOverviewSummary | null;
  onSwitchView: (view: ActiveView) => void;
  onJumpSwarm: (payload: MatrixSwarmJumpPayload) => void;
  onToast?: (message: string, tone?: 'info' | 'ok' | 'warn' | 'crit') => void;
}

export interface DesktopNotificationsController {
  isStandalone: boolean;
  canInstallPrompt: boolean;
  installPlatformHint: string;
  promptInstall: () => Promise<'accepted' | 'dismissed' | 'unavailable'>;
  permission: NotificationPermissionState;
  prefs: DesktopNotifyPrefs;
  updatePrefs: (patch: Partial<DesktopNotifyPrefs>) => void;
  toggleMasterEnabled: () => Promise<void>;
  requestPermission: () => Promise<NotificationPermissionState>;
  sendTestNotification: () => Promise<void>;
  history: DesktopNotificationItem[];
  unreadCount: number;
  markAllRead: () => void;
  clearHistory: () => void;
  openNotificationItem: (item: DesktopNotificationItem) => void;
}

function getNotificationPermission(): NotificationPermissionState {
  if (typeof window === 'undefined' || typeof Notification === 'undefined') {
    return 'unsupported';
  }
  const perm = Notification.permission;
  if (perm === 'granted' || perm === 'denied' || perm === 'default') {
    return perm;
  }
  return 'default';
}

function detectStandaloneMode(): boolean {
  if (typeof window === 'undefined') return false;
  try {
    if (window.matchMedia('(display-mode: standalone)').matches) return true;
    if (window.matchMedia('(display-mode: window-controls-overlay)').matches) return true;
  } catch {
    // ignore matchMedia errors
  }
  const nav = navigator as Navigator & { standalone?: boolean };
  return Boolean(nav.standalone);
}

function detectInstallPlatformHint(): string {
  if (typeof navigator === 'undefined') {
    return '在浏览器菜单中选择「安装应用」或「添加到程序坞/主屏幕」';
  }
  const ua = navigator.userAgent || '';
  const isIos = /iPhone|iPad|iPod/i.test(ua);
  const isSafari = /Safari/i.test(ua) && !/Chrome|Chromium|Edg|OPR|Firefox/i.test(ua);
  if (isIos) {
    return 'Safari：点击底部分享图标 →「添加到主屏幕」即可独立窗口启动';
  }
  if (isSafari) {
    return 'Safari：点击菜单栏「文件 → 添加到程序坞」即可独立桌面化运行';
  }
  if (/Firefox/i.test(ua)) {
    return '当前浏览器暂不支持原生 PWA 安装，建议使用 Chrome / Edge 或 Safari 添加到程序坞';
  }
  return 'Chrome / Edge：点击地址栏右侧安装图标或「更多工具 → 安装 Matrix Swarm」';
}

function loadSavedPrefs(): DesktopNotifyPrefs {
  if (typeof window === 'undefined') return DEFAULT_DESKTOP_NOTIFY_PREFS;
  try {
    const raw = localStorage.getItem(DESKTOP_NOTIFY_PREFS_KEY);
    if (!raw) return DEFAULT_DESKTOP_NOTIFY_PREFS;
    const parsed = JSON.parse(raw) as Partial<DesktopNotifyPrefs> | null;
    if (!parsed || typeof parsed !== 'object') return DEFAULT_DESKTOP_NOTIFY_PREFS;
    return {
      enabled: typeof parsed.enabled === 'boolean' ? parsed.enabled : DEFAULT_DESKTOP_NOTIFY_PREFS.enabled,
      onlyWhenUnfocused:
        typeof parsed.onlyWhenUnfocused === 'boolean'
          ? parsed.onlyWhenUnfocused
          : DEFAULT_DESKTOP_NOTIFY_PREFS.onlyWhenUnfocused,
      humanDoorbell:
        typeof parsed.humanDoorbell === 'boolean'
          ? parsed.humanDoorbell
          : DEFAULT_DESKTOP_NOTIFY_PREFS.humanDoorbell,
      blockerAndNoGo:
        typeof parsed.blockerAndNoGo === 'boolean'
          ? parsed.blockerAndNoGo
          : DEFAULT_DESKTOP_NOTIFY_PREFS.blockerAndNoGo,
      swarmDone:
        typeof parsed.swarmDone === 'boolean'
          ? parsed.swarmDone
          : DEFAULT_DESKTOP_NOTIFY_PREFS.swarmDone,
      swarmMilestones:
        typeof parsed.swarmMilestones === 'boolean'
          ? parsed.swarmMilestones
          : DEFAULT_DESKTOP_NOTIFY_PREFS.swarmMilestones,
      clusterCritAlerts:
        typeof parsed.clusterCritAlerts === 'boolean'
          ? parsed.clusterCritAlerts
          : DEFAULT_DESKTOP_NOTIFY_PREFS.clusterCritAlerts,
    };
  } catch {
    return DEFAULT_DESKTOP_NOTIFY_PREFS;
  }
}

function loadSavedHistory(): DesktopNotificationItem[] {
  if (typeof window === 'undefined') return [];
  try {
    const raw = sessionStorage.getItem(DESKTOP_NOTIFY_HISTORY_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.slice(0, MAX_HISTORY_ITEMS) as DesktopNotificationItem[];
  } catch {
    return [];
  }
}

export function parseHashSwarmId(hash: string): string | null {
  if (!hash || !hash.startsWith('#swarm=')) return null;
  const raw = hash.slice('#swarm='.length);
  const firstSegment = raw.split('&')[0] || '';
  if (!firstSegment) return null;
  try {
    return decodeURIComponent(firstSegment);
  } catch {
    return firstSegment;
  }
}

function buildTargetUrl(target: DesktopNotificationTarget): string {
  if (target.swarmId) {
    let hash = `#swarm=${encodeURIComponent(target.swarmId)}`;
    if (typeof target.seq === 'number' && Number.isFinite(target.seq) && target.seq > 0) {
      hash += `&seq=${Math.trunc(target.seq)}`;
    }
    if (target.memberName) {
      hash += `&member=${encodeURIComponent(target.memberName)}`;
    }
    return `/${hash}`;
  }
  if (target.view === 'nodes') return '/#nodes';
  if (target.view === 'quotas') return '/#quotas';
  if (target.view === 'swarm') return '/#swarm';
  return '/';
}

function compactPreview(body: string, maxLen = 110): string {
  const cleaned = (body || '')
    .replace(/```[\s\S]*?```/g, ' [代码] ')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/^(?:@[a-z0-9][a-z0-9_-]{0,23}\s+)+/gi, '')
    .replace(/^\[(?:checkpoint|done|merged|epoch|stall|quota|blocked|blocker|out-of-scope)\]\s*/i, '')
    .replace(/\s+/g, ' ')
    .trim();
  if (!cleaned) return '点击查看工作群详情';
  return cleaned.length > maxLen ? `${cleaned.slice(0, maxLen).trimEnd()}…` : cleaned;
}

/**
 * Detect standalone NO-GO verdict tokens while strictly filtering out
 * negated/zero-count ("0 NO-GO", "无阻断", "0 blocker", "NO-GO: 0"),
 * instructional ("GO / NO-GO"), quoted meta references, and resolved historical mentions.
 */
export function hasStandaloneNoGoVerdict(body: string, kind?: string): boolean {
  const normKind = (kind || '').toLowerCase();
  if (normKind === 'brief' || normKind === 'stall' || normKind === 'system' || normKind === 'epoch') {
    return false;
  }
  const raw = (body || '').trim();
  if (!raw) return false;

  const stripped = raw
    // Strip fenced and inline code
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/`[^`\n]+`/g, ' ')
    // Strip Markdown emphasis markers (**bold**, __bold__, *italic*) so "0 **NO-GO**" and "**GO** 或 **NO-GO**" normalize cleanly
    .replace(/\*{1,3}|_{2}/g, '')
    // Strip dual-option instructional phrases ("GO / NO-GO", "GO 或 NO-GO", "NO-GO vs GO")
    .replace(/\bGO[ \t]{0,4}(?:\/|／|\||或|or|与|and|vs\.?|还是)[ \t]{0,4}NO[-\s]?GO\b/gi, ' ')
    .replace(/\bNO[-\s]?GO[ \t]{0,4}(?:\/|／|\||或|or|与|and|vs\.?|还是)[ \t]{0,4}GO\b/gi, ' ')
    // Strip instructional prompt requests ("请给出明确 NO-GO 结论", "输出 NO-GO 理由")
    .replace(
      /(?:请|需|务必|必须)[ \t]{0,3}(?:在黑板[^\n。；;]{0,16})?(?:给出|返回|输出|回复|提交|标注|说明)[^\n。；;]{0,24}\bNO[-\s]?GO\b/gi,
      ' '
    )
    // Strip quoted meta references ("NO-GO", 「NO-GO」, ‘NO-GO’)
    .replace(/[「“‘"'][^」”’"'\n]{0,24}\bNO[-\s]?GO\b[^」”’"'\n]{0,24}[」”’"']/gi, ' ')
    // Strip zero / negated counts ("0 NO-GO", "0 个 NO-GO", "no NO-GO", "NO-GO：无", "NO-GO: 0", "无 NO-GO", "非 NO-GO")
    // Must enforce a strict right-hand clause/punctuation boundary after 零/无/没有 so real verdicts like "NO-GO：无法通过验收" or "NO-GO：没有修复阻断项" are NEVER stripped!
    .replace(
      /\b(?:0|zero|no|none|without)[ \t]{0,3}(?:个|项|条|处)?[ \t]{0,3}(?:active[ \t]+|remaining[ \t]+|open[ \t]+)?(?:NO[-\s]?GO|blockers?|blocking)\b/gi,
      ' '
    )
    .replace(
      /(?:NO[-\s]?GO|blockers?|阻断|阻塞)[ \t]{0,3}(?:为|是|[:：=])[ \t]{0,3}(?:(?:0|none|zero)(?:[ \t]{0,2}(?:个|项|条|处))?|(?:零|无)(?:[ \t]{0,2}(?:个|项|条|处))?|没有)[ \t]{0,3}(?=$|[\r\n,，.。;；!！?？)）\]\}|/])/gi,
      ' '
    )
    .replace(
      /(?:未|不|无|零|没有|并未|并非|不是|非|已无|绝无|毫无)[ \t]{0,2}(?:发现|存在|见|检出|命中|复现|出现|剩余|为|是)?[ \t]{0,2}(?:任何[ \t]{0,2})?(?:[0-9零]+[ \t]{0,2}(?:个|项|条|处)[ \t]{0,2})?(?:NO[-\s]?GO|阻断|阻塞|blockers?)/gi,
      ' '
    )
    // Strip explicitly resolved historical NO-GO mentions
    .replace(
      /(?:(?:前轮|上一?轮|首轮|旧|此前|之前|原|历史|#[0-9]+)[ \t]{0,4}(?:的[ \t]{0,4})?)?NO[-\s]?GO[ \t]{0,4}(?:(?:均|皆)?已[ \t]{0,2}(?:全部|全数|悉数|完全)?|全部)[ \t]{0,4}(?:解决|修复|闭环|消除|解除|通过)/gi,
      ' '
    )
    .replace(
      /(?:已解决|已修复|已闭环|已消除|已解除|解决了|修复了|闭环了)[ \t]{0,4}(?:(?:前轮|上一?轮|首轮|旧|此前|之前|原|历史|#[0-9]+)[ \t]{0,4}(?:的[ \t]{0,4})?)?NO[-\s]?GO/gi,
      ' '
    );

  return /\bNO[-\s]?GO\b/i.test(stripped);
}

function hasHumanOrAllMention(msg: SwarmMessage): boolean {
  if (Array.isArray(msg.mentions)) {
    for (const m of msg.mentions) {
      const low = String(m || '').toLowerCase();
      if (low === 'human' || low === 'all') return true;
    }
  }
  const stripped = (msg.body || '')
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/`[^`\n]+`/g, ' ');
  return /(?:^|[\s(（[：:,，])@(?:human|all)(?=$|[\s,，.。!！?？:：)）\]])/i.test(stripped);
}

function normalizeNotificationTarget(raw: Record<string, unknown>): DesktopNotificationTarget {
  const swarmId = typeof raw.swarmId === 'string' && raw.swarmId.trim() ? raw.swarmId.trim() : null;
  const seq = typeof raw.seq === 'number' && Number.isFinite(raw.seq) ? Math.trunc(raw.seq) : null;
  const memberName =
    typeof raw.memberName === 'string' && raw.memberName.trim() ? raw.memberName.trim() : null;
  const nodeId = typeof raw.nodeId === 'string' && raw.nodeId.trim() ? raw.nodeId.trim() : null;
  const alertId = typeof raw.alertId === 'string' && raw.alertId.trim() ? raw.alertId.trim() : null;

  const allowedViews: ActiveView[] = ['swarm', 'quotas', 'nodes'];
  const rawView = typeof raw.view === 'string' ? (raw.view as ActiveView) : null;
  const view: ActiveView = swarmId
    ? 'swarm'
    : rawView && allowedViews.includes(rawView)
    ? rawView
    : 'swarm';

  return { view, swarmId, seq, memberName, nodeId, alertId };
}

function formatBlockReasonLabel(reason: string | null): string {
  switch (reason) {
    case 'quota':
      return '模型配额熔断 (quota)';
    case 'merge_review':
      return '待人工审阅合入 (merge_review)';
    case 'decision':
      return '等待人工/总控决策 (decision)';
    case 'out_of_scope':
      return '越界改动拦截 (out_of_scope)';
    case 'error':
      return '执行异常阻塞 (error)';
    default:
      return '成员进入阻塞态 (blocked)';
  }
}

export function useDesktopNotifications({
  activeView,
  preselectedSwarmId,
  subscribeSwarmEvent,
  latestAlertEvent,
  quotaSummary,
  onSwitchView,
  onJumpSwarm,
  onToast,
}: UseDesktopNotificationsOptions): DesktopNotificationsController {
  const [isStandalone, setIsStandalone] = useState<boolean>(() => detectStandaloneMode());
  const [canInstallPrompt, setCanInstallPrompt] = useState<boolean>(false);
  const [permission, setPermission] = useState<NotificationPermissionState>(() =>
    getNotificationPermission()
  );
  const [prefs, setPrefs] = useState<DesktopNotifyPrefs>(() => loadSavedPrefs());
  const [history, setHistory] = useState<DesktopNotificationItem[]>(() => loadSavedHistory());

  const deferredPromptRef = useRef<BeforeInstallPromptEvent | null>(null);
  const prefsRef = useRef<DesktopNotifyPrefs>(prefs);
  prefsRef.current = prefs;
  const permissionRef = useRef<NotificationPermissionState>(permission);
  permissionRef.current = permission;
  const activeViewRef = useRef<ActiveView>(activeView);
  activeViewRef.current = activeView;
  const preselectedSwarmIdRef = useRef<string | null>(preselectedSwarmId);
  preselectedSwarmIdRef.current = preselectedSwarmId;
  const onSwitchViewRef = useRef(onSwitchView);
  onSwitchViewRef.current = onSwitchView;
  const onJumpSwarmRef = useRef(onJumpSwarm);
  onJumpSwarmRef.current = onJumpSwarm;
  const onToastRef = useRef(onToast);
  onToastRef.current = onToast;

  // Anti-spam sliding window dedupe (max 250 keys)
  const dedupeQueueRef = useRef<string[]>([]);
  const dedupeSetRef = useRef<Set<string>>(new Set());

  // State transition tracking refs (prevents repeated heartbeats / completed swarms / pre-mount stale blocks noise)
  const mountedAtSecRef = useRef<number>(Math.floor(Date.now() / 1000));
  const swarmMetaLoadedRef = useRef<boolean>(false);
  const swarmZeroBlockedAtBootSetRef = useRef<Set<string>>(new Set());
  const prevMemberBlockMapRef = useRef<Map<string, MemberBlockSnapshot>>(new Map());
  const memberRoleMapRef = useRef<Map<string, string>>(new Map());
  const memberStateEpochRef = useRef<Map<string, number>>(new Map());
  const memberActiveMergeReviewKeyRef = useRef<Map<string, string>>(new Map());
  const lastPostIncidentRef = useRef<Map<string, number>>(new Map());
  const lastStateIncidentRef = useRef<Map<string, number>>(new Map());
  const swarmMetaMapRef = useRef<Map<string, CachedSwarmMeta>>(new Map());
  const prevQuotaStateRef = useRef<{ level: AiQuotaAlertLevel; exhausted: number } | null>(null);

  const installPlatformHint = useMemo(() => detectInstallPlatformHint(), []);

  // Persist prefs in localStorage
  useEffect(() => {
    try {
      localStorage.setItem(DESKTOP_NOTIFY_PREFS_KEY, JSON.stringify(prefs));
    } catch {
      // ignore storage quota errors
    }
  }, [prefs]);

  // Persist recent 15 history items in sessionStorage
  useEffect(() => {
    try {
      sessionStorage.setItem(DESKTOP_NOTIFY_HISTORY_KEY, JSON.stringify(history));
    } catch {
      // ignore storage errors
    }
  }, [history]);

  // Capture beforeinstallprompt, appinstalled, and display-mode standalone changes
  useEffect(() => {
    if (typeof window === 'undefined') return;

    const onBeforeInstall = (e: Event) => {
      e.preventDefault();
      deferredPromptRef.current = e as BeforeInstallPromptEvent;
      setCanInstallPrompt(true);
    };

    const onAppInstalled = () => {
      deferredPromptRef.current = null;
      setCanInstallPrompt(false);
      setIsStandalone(true);
      onToastRef.current?.('Matrix Swarm 已安装为独立桌面应用', 'ok');
    };

    window.addEventListener('beforeinstallprompt', onBeforeInstall);
    window.addEventListener('appinstalled', onAppInstalled);

    let mql: MediaQueryList | null = null;
    const onDisplayModeChange = () => {
      setIsStandalone(detectStandaloneMode());
    };
    try {
      mql = window.matchMedia('(display-mode: standalone)');
      if (typeof mql.addEventListener === 'function') {
        mql.addEventListener('change', onDisplayModeChange);
      } else if (typeof mql.addListener === 'function') {
        mql.addListener(onDisplayModeChange);
      }
    } catch {
      mql = null;
    }

    const syncPermission = () => {
      setPermission(getNotificationPermission());
    };
    window.addEventListener('focus', syncPermission);
    document.addEventListener('visibilitychange', syncPermission);

    return () => {
      window.removeEventListener('beforeinstallprompt', onBeforeInstall);
      window.removeEventListener('appinstalled', onAppInstalled);
      window.removeEventListener('focus', syncPermission);
      document.removeEventListener('visibilitychange', syncPermission);
      if (mql) {
        if (typeof mql.removeEventListener === 'function') {
          mql.removeEventListener('change', onDisplayModeChange);
        } else if (typeof mql.removeListener === 'function') {
          mql.removeListener(onDisplayModeChange);
        }
      }
    };
  }, []);

  // Seed lightweight swarm status/title + pre-existing blocked members on mount so completed/archived swarms & historical blocks never false-fire
  useEffect(() => {
    let active = true;
    api
      .listSwarms('all')
      .then(async (res) => {
        if (!active) return;
        const preBlockedActiveIds: string[] = [];
        for (const s of res.swarms) {
          swarmMetaMapRef.current.set(s.swarm_id, {
            title: s.title,
            status: s.status,
            mergePolicy: s.merge_policy,
          });
          if (s.status === 'active' || s.status === 'paused') {
            if ((s.blocked_count ?? 0) > 0) {
              preBlockedActiveIds.push(s.swarm_id);
            } else {
              swarmZeroBlockedAtBootSetRef.current.add(s.swarm_id);
            }
          }
        }
        if (preBlockedActiveIds.length > 0) {
          await Promise.allSettled(
            preBlockedActiveIds.slice(0, 12).map(async (sid) => {
              const det = await api.getSwarmDetail(sid, false);
              if (!active) return;
              for (const m of det.members || []) {
                const mKey = `${sid}:${m.name}`;
                if (m.role) memberRoleMapRef.current.set(mKey, m.role);
                const br = m.block_reason ? String(m.block_reason) : null;
                const blocked = m.state !== 'killed' && (m.state === 'blocked' || Boolean(br));
                if (!prevMemberBlockMapRef.current.has(mKey)) {
                  prevMemberBlockMapRef.current.set(mKey, {
                    isBlocked: blocked,
                    blockReason: br,
                    transitionSeq: 0,
                  });
                }
              }
            })
          );
        }
        if (active) {
          swarmMetaLoadedRef.current = true;
        }
      })
      .catch(() => {
        if (active) {
          swarmMetaLoadedRef.current = true;
        }
      });
    return () => {
      active = false;
    };
  }, []);

  /**
   * Directional cross-channel duplicate suppressor (`post` <-> `member_state` ONLY):
   * - Never suppresses two distinct `post` #seq messages (e.g. consecutive [blocker] floors).
   * - Never suppresses distinct `member_state` transitions (e.g. error -> decision -> unblocked -> decision).
   * - Only suppresses the paired cross-channel echo of the exact same `(swarmId, member, bucket)` within `windowMs`.
   */
  const shouldSuppressCrossChannelEcho = useCallback(
    (
      source: 'post' | 'state',
      swarmId: string,
      memberName: string | null | undefined,
      bucket: string,
      windowMs = 10_000
    ): boolean => {
      const cleanMem = (memberName || '').trim().toLowerCase();
      if (!cleanMem || !bucket) return false;
      const key = `${swarmId}:${cleanMem}:${bucket}`;
      const now = Date.now();
      const ownMap = source === 'post' ? lastPostIncidentRef.current : lastStateIncidentRef.current;
      const peerMap = source === 'post' ? lastStateIncidentRef.current : lastPostIncidentRef.current;

      const peerTs = peerMap.get(key);
      if (peerTs !== undefined && now - peerTs < windowMs) {
        peerMap.delete(key);
        return true;
      }

      ownMap.set(key, now);
      if (ownMap.size > 256) {
        for (const [k, ts] of ownMap.entries()) {
          if (now - ts >= windowMs) ownMap.delete(k);
        }
      }
      return false;
    },
    []
  );

  const clearMemberCrossChannelEchoes = useCallback((swarmId: string, memberName: string) => {
    const prefix = `${swarmId}:${memberName.trim().toLowerCase()}:`;
    for (const map of [lastPostIncidentRef.current, lastStateIncidentRef.current]) {
      for (const k of Array.from(map.keys())) {
        if (k.startsWith(prefix)) map.delete(k);
      }
    }
  }, []);

  const markDedupeIfNew = useCallback((key: string): boolean => {
    const set = dedupeSetRef.current;
    if (set.has(key)) return false;
    const queue = dedupeQueueRef.current;
    set.add(key);
    queue.push(key);
    while (queue.length > MAX_DEDUPE_KEYS) {
      const oldest = queue.shift();
      if (oldest !== undefined) {
        set.delete(oldest);
      }
    }
    return true;
  }, []);

  const navigateToTarget = useCallback((target: DesktopNotificationTarget) => {
    if (target.swarmId) {
      const payload: MatrixSwarmJumpPayload = {
        swarmId: target.swarmId,
        seq: target.seq ?? null,
        memberName: target.memberName ?? null,
        ts: Date.now(),
      };
      window.__MX_PENDING_SWARM_JUMP__ = payload;
      try {
        window.history.replaceState(null, '', `#swarm=${encodeURIComponent(payload.swarmId)}`);
      } catch {
        // ignore history API errors
      }
      onJumpSwarmRef.current(payload);
      window.dispatchEvent(new CustomEvent<MatrixSwarmJumpPayload>('mx:swarm-jump', { detail: payload }));
      return;
    }

    if (target.view === 'nodes') {
      try {
        window.history.replaceState(null, '', '#nodes');
      } catch {
        // ignore
      }
    } else if (target.view === 'quotas') {
      try {
        window.history.replaceState(null, '', '#quotas');
      } catch {
        // ignore
      }
    } else if (target.view === 'swarm') {
      try {
        window.history.replaceState(null, '', '#swarm');
      } catch {
        // ignore
      }
    }
    onSwitchViewRef.current(target.view);
  }, []);

  // Listen for Service Worker MX_NOTIFICATION_OPEN messages forwarded via main.tsx
  useEffect(() => {
    if (typeof window === 'undefined') return;

    const handleOpenPayload = (rawPayload: unknown) => {
      if (!rawPayload || typeof rawPayload !== 'object') return;
      const target = normalizeNotificationTarget(rawPayload as Record<string, unknown>);
      const recordId =
        typeof (rawPayload as Record<string, unknown>).recordId === 'string'
          ? String((rawPayload as Record<string, unknown>).recordId)
          : null;
      if (recordId) {
        setHistory((prev) =>
          prev.map((item) => (item.id === recordId ? { ...item, read: true } : item))
        );
      }
      navigateToTarget(target);
    };

    // Consume any pending payload dispatched before React mounted
    const pending = window.__MX_PENDING_NOTIFICATION_OPEN__;
    if (pending && Date.now() - pending.ts <= 15_000) {
      delete window.__MX_PENDING_NOTIFICATION_OPEN__;
      handleOpenPayload(pending.payload);
    }

    const onCustomOpen = (ev: Event) => {
      delete window.__MX_PENDING_NOTIFICATION_OPEN__;
      const detail = (ev as CustomEvent<unknown>).detail;
      handleOpenPayload(detail);
    };
    window.addEventListener('mx:notification-open', onCustomOpen);
    return () => {
      window.removeEventListener('mx:notification-open', onCustomOpen);
    };
  }, [navigateToTarget]);

  const shouldDeliverOsPopup = useCallback(
    (target: DesktopNotificationTarget, forcePopup: boolean): boolean => {
      const currentPerm = getNotificationPermission();
      if (currentPerm !== 'granted') return false;
      if (forcePopup) return true;
      const currentPrefs = prefsRef.current;
      if (!currentPrefs.enabled) return false;
      if (!currentPrefs.onlyWhenUnfocused) return true;

      const isVisible =
        typeof document !== 'undefined' && document.visibilityState === 'visible';
      const hasFocus =
        typeof document !== 'undefined' && typeof document.hasFocus === 'function'
          ? document.hasFocus()
          : true;

      // Window is hidden or unfocused -> always deliver OS notification
      if (!isVisible || !hasFocus) {
        return true;
      }

      // Window is foreground & focused: suppress only if user is already focused on the exact target
      if (target.swarmId) {
        if (activeViewRef.current !== 'swarm') return true;
        const liveActiveId =
          typeof window !== 'undefined' && window.__MX_ACTIVE_SWARM_ID__
            ? window.__MX_ACTIVE_SWARM_ID__
            : null;
        const focusedSwarmId =
          liveActiveId ||
          parseHashSwarmId(typeof window !== 'undefined' ? window.location.hash : '') ||
          preselectedSwarmIdRef.current;
        if (focusedSwarmId && focusedSwarmId === target.swarmId) {
          return false;
        }
        return true;
      }

      if (target.view === 'nodes' && activeViewRef.current === 'nodes') return false;
      if (target.view === 'quotas' && activeViewRef.current === 'quotas') return false;
      return true;
    },
    []
  );

  const deliverSystemNotification = useCallback(
    async (
      item: DesktopNotificationItem,
      tag: string
    ): Promise<boolean> => {
      if (typeof window === 'undefined' || typeof Notification === 'undefined') {
        return false;
      }
      if (Notification.permission !== 'granted') {
        return false;
      }

      const notifData = {
        ...item.target,
        targetUrl: buildTargetUrl(item.target),
        recordId: item.id,
      };
      const options: NotificationOptions = {
        body: item.body,
        icon: '/pwa-192.png',
        badge: '/pwa-192.png',
        tag,
        requireInteraction: item.tone === 'crit' && item.category !== 'test',
        data: notifData,
      };

      // Prefer Service Worker registration.showNotification (works in standalone PWA + background)
      if ('serviceWorker' in navigator) {
        try {
          const reg = await Promise.race<ServiceWorkerRegistration | null>([
            navigator.serviceWorker.ready,
            new Promise<null>((resolve) => window.setTimeout(() => resolve(null), 1200)),
          ]);
          if (reg && typeof reg.showNotification === 'function') {
            await reg.showNotification(item.title, options);
            return true;
          }
        } catch {
          // Fall back to direct Notification constructor below
        }
      }

      try {
        const instance = new Notification(item.title, options);
        instance.onclick = () => {
          try {
            window.focus();
          } catch {
            // ignore
          }
          setHistory((prev) =>
            prev.map((h) => (h.id === item.id ? { ...h, read: true } : h))
          );
          navigateToTarget(item.target);
          instance.close();
        };
        return true;
      } catch {
        return false;
      }
    },
    [navigateToTarget]
  );

  const emitNotification = useCallback(
    (params: {
      dedupeKey?: string;
      category: DesktopNotifyCategory;
      tone: DesktopNotifyTone;
      title: string;
      body: string;
      target: DesktopNotificationTarget;
      forcePopup?: boolean;
    }): void => {
      if (!params.forcePopup && !prefsRef.current.enabled) {
        return;
      }
      if (params.dedupeKey && !markDedupeIfNew(params.dedupeKey)) {
        return;
      }

      const now = Date.now();
      const id = `mxn-${now}-${Math.random().toString(36).slice(2, 7)}`;
      const willDeliverOs = shouldDeliverOsPopup(params.target, Boolean(params.forcePopup));

      const item: DesktopNotificationItem = {
        id,
        category: params.category,
        tone: params.tone,
        title: params.title,
        body: params.body,
        ts: now,
        deliveredOs: willDeliverOs,
        read: false,
        target: params.target,
      };

      setHistory((prev) => [item, ...prev].slice(0, MAX_HISTORY_ITEMS));

      if (willDeliverOs) {
        const tag = params.dedupeKey ? `mx:${params.dedupeKey}` : `mx:${id}`;
        void deliverSystemNotification(item, tag).then((ok) => {
          if (!ok) {
            setHistory((prev) =>
              prev.map((h) => (h.id === id ? { ...h, deliveredOs: false } : h))
            );
          }
        });
      }
    },
    [deliverSystemNotification, markDedupeIfNew, shouldDeliverOsPopup]
  );

  // Global subscription to Swarm WebSocket events
  useEffect(() => {
    return subscribeSwarmEvent((ev) => {
      const currentPrefs = prefsRef.current;

      // Track swarm metadata & status transitions
      if (ev.event === 'swarm_status' && ev.data.swarm) {
        const incoming = ev.data.swarm;
        const prevMeta = swarmMetaMapRef.current.get(incoming.swarm_id);
        swarmMetaMapRef.current.set(incoming.swarm_id, {
          title: incoming.title,
          status: incoming.status,
          mergePolicy: incoming.merge_policy,
        });

        // Swarm transitioned into completed via status event
        if (
          prevMeta &&
          prevMeta.status !== 'completed' &&
          prevMeta.status !== 'archived' &&
          incoming.status === 'completed' &&
          currentPrefs.enabled &&
          currentPrefs.swarmDone
        ) {
          emitNotification({
            dedupeKey: `swarm_done:${incoming.swarm_id}`,
            category: 'done',
            tone: 'ok',
            title: `工作群已结项 · ${incoming.title || incoming.swarm_id}`,
            body: `Swarm ${incoming.swarm_id} 状态已更新为 COMPLETED，点击查看结项报告。`,
            target: { view: 'swarm', swarmId: incoming.swarm_id },
          });
        }
        return;
      }

      // 1/2/3. Board post events
      if (ev.event === 'post' && ev.data.message) {
        const msg = ev.data.message;
        const swarmId = ev.swarm_id || msg.swarm_id;
        const meta = swarmMetaMapRef.current.get(swarmId);
        const swarmLabel = meta?.title || swarmId;

        if (ev.data.swarm_completed) {
          swarmMetaMapRef.current.set(swarmId, {
            title: swarmLabel,
            status: 'completed',
            mergePolicy: meta?.mergePolicy,
          });
        }

        const authorLow = (msg.author || '').toLowerCase();
        const normTag = (msg.tag || '').trim().toLowerCase();
        const normKind = (msg.kind || '').trim().toLowerCase();

        // Never notify human about their own posts or stall monitor chatter
        if (authorLow === 'human' || authorLow === 'monitor' || normKind === 'stall' || normTag === '[stall]') {
          return;
        }

        if (!currentPrefs.enabled) return;

        const isHumanMention = hasHumanOrAllMention(msg);
        const isBlockerTag =
          normTag === '[blocker]' ||
          normTag === '[blocked]' ||
          normTag === '[quota]' ||
          normTag === '[out-of-scope]' ||
          normKind === 'alert';
        const isStandaloneNoGo = hasStandaloneNoGoVerdict(msg.body, msg.kind);
        const isBlockerOrNoGo = isBlockerTag || isStandaloneNoGo;

        const isSwarmDone =
          Boolean(ev.data.swarm_completed) ||
          (normTag === '[done]' && authorLow === 'coordinator');
        const hasAuthoritativeMergeReviewFlag = typeof ev.data.entered_merge_review === 'boolean';
        const knownAuthorRole = memberRoleMapRef.current.get(`${swarmId}:${msg.author}`);
        const cachedAuthorBlock = prevMemberBlockMapRef.current.get(`${swarmId}:${msg.author}`);
        const hasPreExistingOtherBlock = Boolean(
          cachedAuthorBlock?.isBlocked &&
            cachedAuthorBlock.blockReason &&
            cachedAuthorBlock.blockReason !== 'merge_review'
        );
        const isHumanApprovePending = hasAuthoritativeMergeReviewFlag
          ? Boolean(ev.data.entered_merge_review)
          : false;
        const needsLegacyAsyncMergeReviewVerify =
          !hasAuthoritativeMergeReviewFlag &&
          normTag === '[done]' &&
          authorLow !== 'coordinator' &&
          !ev.data.swarm_completed &&
          !hasPreExistingOtherBlock &&
          (!meta || meta.mergePolicy === 'human_approve') &&
          (!knownAuthorRole || knownAuthorRole === 'author');
        const isMilestone =
          normTag === '[checkpoint]' ||
          normTag === '[merged]' ||
          (normTag === '[done]' &&
            !isSwarmDone &&
            !isHumanApprovePending &&
            !needsLegacyAsyncMergeReviewVerify);

        const metaMember =
          msg.meta && typeof (msg.meta as Record<string, unknown>).member === 'string'
            ? String((msg.meta as Record<string, unknown>).member)
            : null;
        const incidentMember =
          metaMember ||
          (authorLow !== 'system' && authorLow !== 'coordinator' ? msg.author : null);
        const incidentBucket =
          normTag === '[quota]'
            ? 'quota'
            : normTag === '[out-of-scope]'
            ? 'out_of_scope'
            : normTag === '[blocked]'
            ? 'blocked'
            : null;

        const preview = compactPreview(msg.body);
        const postDedupeKey = `post:${swarmId}:${msg.seq}`;
        const target: DesktopNotificationTarget = {
          view: 'swarm',
          swarmId,
          seq: msg.seq,
        };

        // Handle authoritative merge_review entry BEFORE @human/@all doorbell so `@human [done]` or `@all [done]`
        // shares the exact same source_seq dedupe key (`merge_review_seq:...`) with its companion member_state frame in any order.
        if (isHumanApprovePending) {
          const memLowKey = `${swarmId}:${authorLow}`;
          const mrSeqKey = `merge_review_seq:${swarmId}:${authorLow}:${msg.seq}`;
          if (!dedupeSetRef.current.has(mrSeqKey)) {
            memberActiveMergeReviewKeyRef.current.set(memLowKey, mrSeqKey);
            const prevSnap = prevMemberBlockMapRef.current.get(`${swarmId}:${msg.author}`);
            prevMemberBlockMapRef.current.set(`${swarmId}:${msg.author}`, {
              isBlocked: true,
              blockReason: 'merge_review',
              transitionSeq: (prevSnap?.transitionSeq ?? 0) + 1,
            });
          }
          if (currentPrefs.humanDoorbell) {
            emitNotification({
              dedupeKey: mrSeqKey,
              category: 'human',
              tone: 'warn',
              title: `待人工审批合入 · @${msg.author} (${swarmLabel})`,
              body: preview,
              target: { view: 'swarm', swarmId, seq: msg.seq, memberName: msg.author },
            });
          }
          return;
        }

        if (isHumanMention && currentPrefs.humanDoorbell) {
          const memLowKey = `${swarmId}:${authorLow}`;
          // If this is a legacy [done] post without `entered_merge_review`, bind/reuse active episode key so companion member_state won't double-fire
          let effectiveDedupeKey = postDedupeKey;
          let effectiveTarget: DesktopNotificationTarget = target;
          if (
            !hasAuthoritativeMergeReviewFlag &&
            normTag === '[done]' &&
            authorLow !== 'coordinator' &&
            !hasPreExistingOtherBlock &&
            (!meta || meta.mergePolicy === 'human_approve')
          ) {
            const existingMrKey = memberActiveMergeReviewKeyRef.current.get(memLowKey);
            effectiveDedupeKey = existingMrKey || `merge_review_legacy:${swarmId}:${authorLow}:${msg.seq}`;
            memberActiveMergeReviewKeyRef.current.set(memLowKey, effectiveDedupeKey);
            effectiveTarget = { view: 'swarm', swarmId, seq: msg.seq, memberName: msg.author };
          }
          if (incidentBucket && incidentMember) {
            shouldSuppressCrossChannelEcho('post', swarmId, incidentMember, incidentBucket);
          }
          const urgent = isBlockerOrNoGo;
          emitNotification({
            dedupeKey: effectiveDedupeKey,
            category: 'human',
            tone: urgent ? 'crit' : 'warn',
            title: urgent
              ? `@human 紧急阻塞 · ${swarmLabel} #${msg.seq}`
              : `@human 门铃 · ${msg.author} (${swarmLabel} #${msg.seq})`,
            body: preview,
            target: effectiveTarget,
          });
          if (isSwarmDone) {
            markDedupeIfNew(`swarm_done:${swarmId}`);
          }
          return;
        }

        if (isBlockerOrNoGo && currentPrefs.blockerAndNoGo) {
          if (
            incidentBucket &&
            incidentMember &&
            shouldSuppressCrossChannelEcho('post', swarmId, incidentMember, incidentBucket)
          ) {
            return;
          }
          const label =
            normTag === '[quota]'
              ? '额度熔断'
              : isStandaloneNoGo
              ? 'NO-GO 退回'
              : '阻塞告警';
          emitNotification({
            dedupeKey: postDedupeKey,
            category: 'blocker',
            tone: 'crit',
            title: `${label} · ${msg.author} (${swarmLabel} #${msg.seq})`,
            body: preview,
            target,
          });
          return;
        }

        if (isSwarmDone && currentPrefs.swarmDone) {
          // Also claim swarm_done:<id> so an accompanying swarm_status event does not duplicate
          markDedupeIfNew(`swarm_done:${swarmId}`);
          emitNotification({
            dedupeKey: postDedupeKey,
            category: 'done',
            tone: 'ok',
            title: `工作群结项 [done] · ${swarmLabel}`,
            body: preview,
            target,
          });
          return;
        }

        if (needsLegacyAsyncMergeReviewVerify) {
          const memLowKey = `${swarmId}:${authorLow}`;
          const epochAtPost = memberStateEpochRef.current.get(memLowKey) ?? 0;
          void api
            .getSwarmDetail(swarmId, false)
            .then((det) => {
              swarmMetaMapRef.current.set(swarmId, {
                title: det.swarm.title,
                status: det.swarm.status,
                mergePolicy: det.swarm.merge_policy,
              });
              for (const m of det.members || []) {
                if (m.role) memberRoleMapRef.current.set(`${swarmId}:${m.name}`, m.role);
              }
              if (det.swarm.status === 'completed' || det.swarm.status === 'archived') {
                return;
              }
              // Discard stale detail result if a newer member_state (e.g. clear_block) already arrived while in flight
              const currentEpoch = memberStateEpochRef.current.get(memLowKey) ?? 0;
              const liveSnap = prevMemberBlockMapRef.current.get(`${swarmId}:${msg.author}`);
              if (
                currentEpoch !== epochAtPost &&
                (!liveSnap?.isBlocked || liveSnap.blockReason !== 'merge_review')
              ) {
                return;
              }

              const authorMem = (det.members || []).find((m) => m.name === msg.author);
              const actuallyInMergeReview =
                det.swarm.merge_policy === 'human_approve' &&
                authorMem?.role === 'author' &&
                authorMem.state !== 'killed' &&
                authorMem.block_reason === 'merge_review';

              if (actuallyInMergeReview) {
                // Reuse the active episode key assigned by companion member_state if it already arrived;
                // otherwise bind a new episode key that a subsequent member_state of this episode will reuse.
                const existingKey = memberActiveMergeReviewKeyRef.current.get(memLowKey);
                const episodeKey =
                  existingKey || `merge_review_legacy:${swarmId}:${authorLow}:${msg.seq}`;
                memberActiveMergeReviewKeyRef.current.set(memLowKey, episodeKey);
                if (currentEpoch === epochAtPost) {
                  prevMemberBlockMapRef.current.set(`${swarmId}:${msg.author}`, {
                    isBlocked: true,
                    blockReason: 'merge_review',
                    transitionSeq: (liveSnap?.transitionSeq ?? 0) + 1,
                  });
                }
                if (prefsRef.current.enabled && prefsRef.current.humanDoorbell) {
                  emitNotification({
                    dedupeKey: episodeKey,
                    category: 'human',
                    tone: 'warn',
                    title: `待人工审批合入 · @${msg.author} (${det.swarm.title || swarmLabel})`,
                    body: preview,
                    target: { view: 'swarm', swarmId, seq: msg.seq, memberName: msg.author },
                  });
                }
                return;
              }

              // Classification resolved as NOT merge_review -> emit deferred [done] milestone if user subscribed to milestones
              if (prefsRef.current.enabled && prefsRef.current.swarmMilestones) {
                emitNotification({
                  dedupeKey: postDedupeKey,
                  category: 'milestone',
                  tone: 'info',
                  title: `${normTag || '[done]'} · ${msg.author} (${det.swarm.title || swarmLabel} #${msg.seq})`,
                  body: preview,
                  target,
                });
              }
            })
            .catch(() => {
              // ignore transient fetch errors
            });
          return;
        }

        if (isMilestone && currentPrefs.swarmMilestones) {
          emitNotification({
            dedupeKey: postDedupeKey,
            category: 'milestone',
            tone: normTag === '[merged]' ? 'ok' : 'info',
            title: `${normTag || '[milestone]'} · ${msg.author} (${swarmLabel} #${msg.seq})`,
            body: preview,
            target,
          });
        }
        return;
      }

      // Member state / artifact transitions into blocked or merge_review
      if ((ev.event === 'member_state' || ev.event === 'artifact') && ev.data.member) {
        const member: SwarmMember = ev.data.member;
        const swarmId = ev.swarm_id || member.swarm_id;
        if (ev.data.swarm && ev.data.swarm.swarm_id === swarmId) {
          swarmMetaMapRef.current.set(swarmId, {
            title: ev.data.swarm.title,
            status: ev.data.swarm.status,
            mergePolicy: ev.data.swarm.merge_policy,
          });
        }
        const meta = swarmMetaMapRef.current.get(swarmId);

        const key = `${swarmId}:${member.name}`;
        const memLow = (member.name || '').toLowerCase();
        const memLowKey = `${swarmId}:${memLow}`;
        memberStateEpochRef.current.set(
          memLowKey,
          (memberStateEpochRef.current.get(memLowKey) ?? 0) + 1
        );
        if (member.role) {
          memberRoleMapRef.current.set(key, member.role);
        }
        const prev = prevMemberBlockMapRef.current.get(key);

        // Strictly ignore completed / archived swarms
        if (meta && (meta.status === 'completed' || meta.status === 'archived')) {
          return;
        }

        // Retired members reset tracking and never emit new block alerts
        if (member.state === 'killed') {
          clearMemberCrossChannelEchoes(swarmId, member.name);
          memberActiveMergeReviewKeyRef.current.delete(memLowKey);
          prevMemberBlockMapRef.current.set(key, {
            isBlocked: false,
            blockReason: null,
            transitionSeq: prev?.transitionSeq ?? 0,
          });
          return;
        }

        const blockReason = member.block_reason ? String(member.block_reason) : null;
        const isBlocked = member.state === 'blocked' || Boolean(blockReason);
        if (!isBlocked) {
          clearMemberCrossChannelEchoes(swarmId, member.name);
          memberActiveMergeReviewKeyRef.current.delete(memLowKey);
        } else if (blockReason !== 'merge_review') {
          memberActiveMergeReviewKeyRef.current.delete(memLowKey);
        }
        const createdAtSec = typeof member.created_at === 'number' ? member.created_at : 0;

        // Cold-start & artifact refresh guard:
        // 1. Before initial listSwarms seeding completes, unknown swarms seed silently (prevents completed swarms' first frame from firing).
        // 2. `artifact` events refresh `updated_at` on pre-existing blocked members, so an unseen `!prev` member on `artifact` only seeds unless the swarm had 0 blocked members at boot or the member was created after mount.
        const knownUnblockedAtBoot =
          swarmZeroBlockedAtBootSetRef.current.has(swarmId) ||
          createdAtSec >= mountedAtSecRef.current;
        const shouldSeedSilently =
          !prev &&
          isBlocked &&
          ((!swarmMetaLoadedRef.current && !meta) ||
            (ev.event === 'artifact' && !knownUnblockedAtBoot) ||
            !knownUnblockedAtBoot);

        const explicitMergeReviewSeq =
          blockReason === 'merge_review' &&
          typeof ev.data.source_seq === 'number' &&
          Number.isFinite(ev.data.source_seq) &&
          ev.data.source_seq > 0
            ? Math.trunc(ev.data.source_seq)
            : null;
        // Ignore delayed out-of-order merge_review member_state frames whose source_seq was already processed & superseded by a subsequent clear_block
        if (
          explicitMergeReviewSeq !== null &&
          dedupeSetRef.current.has(`merge_review_seq:${swarmId}:${memLow}:${explicitMergeReviewSeq}`)
        ) {
          return;
        }

        const transitionedToBlocked =
          isBlocked &&
          !shouldSeedSilently &&
          (!prev || !prev.isBlocked || prev.blockReason !== blockReason);
        const nextTransitionSeq = transitionedToBlocked
          ? (prev?.transitionSeq ?? 0) + 1
          : prev?.transitionSeq ?? 0;

        prevMemberBlockMapRef.current.set(key, {
          isBlocked,
          blockReason,
          transitionSeq: nextTransitionSeq,
        });

        if (!transitionedToBlocked || !currentPrefs.enabled) {
          return;
        }

        const swarmLabel = meta?.title || swarmId;
        const target: DesktopNotificationTarget = {
          view: 'swarm',
          swarmId,
          memberName: member.name,
        };

        if (blockReason === 'merge_review') {
          const episodeKey =
            explicitMergeReviewSeq !== null
              ? `merge_review_seq:${swarmId}:${memLow}:${explicitMergeReviewSeq}`
              : memberActiveMergeReviewKeyRef.current.get(memLowKey) ||
                `merge_review_tx:${swarmId}:${memLow}:${nextTransitionSeq}`;
          memberActiveMergeReviewKeyRef.current.set(memLowKey, episodeKey);
          if (!currentPrefs.humanDoorbell) return;
          emitNotification({
            dedupeKey: episodeKey,
            category: 'human',
            tone: 'warn',
            title: `待人工审批合入 · @${member.name} (${swarmLabel})`,
            body: `@${member.name} 已提交切片并等待人工审阅 Diff 后合入，点击直接打开审阅抽屉。`,
            target: explicitMergeReviewSeq ? { ...target, seq: explicitMergeReviewSeq } : target,
          });
          return;
        }

        if (!currentPrefs.blockerAndNoGo) return;
        const echoBucket =
          blockReason === 'quota'
            ? 'quota'
            : blockReason === 'out_of_scope'
            ? 'out_of_scope'
            : blockReason
            ? `reason:${blockReason}`
            : 'blocked';
        if (shouldSuppressCrossChannelEcho('state', swarmId, member.name, echoBucket)) {
          return;
        }
        const reasonLabel = formatBlockReasonLabel(blockReason);
        emitNotification({
          dedupeKey: `member_block:${key}:${blockReason || 'blocked'}:${nextTransitionSeq}`,
          category: 'blocker',
          tone: blockReason === 'quota' || blockReason === 'out_of_scope' ? 'crit' : 'warn',
          title:
            blockReason === 'quota'
              ? `配额熔断阻塞 · @${member.name} (${swarmLabel})`
              : `成员阻塞 · @${member.name} (${swarmLabel})`,
          body: `${reasonLabel} · 节点 ${member.node_id}，点击打开工作群成员抽屉处置。`,
          target,
        });
      }
    });
  }, [
    clearMemberCrossChannelEchoes,
    emitNotification,
    markDedupeIfNew,
    shouldSuppressCrossChannelEcho,
    subscribeSwarmEvent,
  ]);

  // 4A. Hardware / Node CRIT firing alerts (AI quota alerts are deduplicated by 4B below)
  useEffect(() => {
    if (!latestAlertEvent) return;
    if (!prefsRef.current.enabled || !prefsRef.current.clusterCritAlerts) return;
    if (latestAlertEvent.severity !== 'crit' || latestAlertEvent.status !== 'firing') return;
    if (typeof latestAlertEvent.metric === 'string' && latestAlertEvent.metric.startsWith('ai_quota_')) {
      return;
    }

    const nodeLabel = latestAlertEvent.node_name || latestAlertEvent.node_id;
    emitNotification({
      dedupeKey: `alert_crit:${latestAlertEvent.id}:${latestAlertEvent.started_at}`,
      category: 'crit',
      tone: 'crit',
      title: `严重告警 (CRIT) · ${nodeLabel}`,
      body: `${latestAlertEvent.metric} · ${latestAlertEvent.message}`,
      target: {
        view: 'nodes',
        nodeId: latestAlertEvent.node_id,
        alertId: String(latestAlertEvent.id),
      },
    });
  }, [emitNotification, latestAlertEvent]);

  // 4B. AI Subscription Quota falling into CRIT
  useEffect(() => {
    if (!quotaSummary) return;
    const prev = prevQuotaStateRef.current;
    const nextState = {
      level: quotaSummary.alert_level,
      exhausted: quotaSummary.exhausted_accounts,
    };
    prevQuotaStateRef.current = nextState;

    // Seed baseline on initial fetch without spamming on every page reload
    if (!prev) return;
    if (!prefsRef.current.enabled || !prefsRef.current.clusterCritAlerts) return;

    const enteredCrit = nextState.level === 'crit' && prev.level !== 'crit';
    const moreExhaustedInCrit =
      nextState.level === 'crit' && nextState.exhausted > prev.exhausted;

    if (!enteredCrit && !moreExhaustedInCrit) return;

    const minPctText =
      quotaSummary.min_core_remaining_pct != null
        ? `${quotaSummary.min_core_remaining_pct.toFixed(1)}%`
        : '极低';

    emitNotification({
      dedupeKey: `quota_crit:${quotaSummary.last_synced_at ?? Math.floor(Date.now() / 60000)}:${quotaSummary.exhausted_accounts}:${minPctText}`,
      category: 'crit',
      tone: 'crit',
      title: 'AI 订阅额度告警 (CRIT)',
      body: `主力订阅最低余量 ${minPctText}（耗尽 ${quotaSummary.exhausted_accounts} / 低余量 ${quotaSummary.low_quota_accounts}），点击查看额度台切换路由。`,
      target: { view: 'quotas' },
    });
  }, [emitNotification, quotaSummary]);

  const updatePrefs = useCallback((patch: Partial<DesktopNotifyPrefs>) => {
    setPrefs((prev) => ({ ...prev, ...patch }));
  }, []);

  const requestPermission = useCallback(async (): Promise<NotificationPermissionState> => {
    if (typeof window === 'undefined' || typeof Notification === 'undefined') {
      setPermission('unsupported');
      return 'unsupported';
    }
    try {
      const result = await Notification.requestPermission();
      const next: NotificationPermissionState =
        result === 'granted' || result === 'denied' || result === 'default'
          ? result
          : 'default';
      setPermission(next);
      return next;
    } catch {
      const curr = getNotificationPermission();
      setPermission(curr);
      return curr;
    }
  }, []);

  const toggleMasterEnabled = useCallback(async () => {
    const currPerm = getNotificationPermission();
    setPermission(currPerm);

    if (currPerm === 'unsupported') {
      onToastRef.current?.('当前浏览器不支持系统级桌面通知 API', 'warn');
      return;
    }

    if (currPerm === 'default') {
      const nextPerm = await requestPermission();
      if (nextPerm === 'granted') {
        setPrefs((prev) => ({ ...prev, enabled: true }));
        onToastRef.current?.('已开启系统级桌面事件通知', 'ok');
      } else if (nextPerm === 'denied') {
        onToastRef.current?.('系统通知权限被拦截，请在浏览器站点设置中允许', 'warn');
      }
      return;
    }

    if (currPerm === 'denied') {
      onToastRef.current?.('通知权限已被浏览器拦截，请在站点设置中手动放行', 'warn');
      return;
    }

    setPrefs((prev) => {
      const next = !prev.enabled;
      onToastRef.current?.(next ? '已恢复系统级桌面通知' : '已静音系统级桌面通知', 'info');
      return { ...prev, enabled: next };
    });
  }, [requestPermission]);

  const promptInstall = useCallback(async (): Promise<'accepted' | 'dismissed' | 'unavailable'> => {
    const ev = deferredPromptRef.current;
    if (!ev) return 'unavailable';
    try {
      await ev.prompt();
      const choice = await ev.userChoice;
      if (choice.outcome === 'accepted') {
        deferredPromptRef.current = null;
        setCanInstallPrompt(false);
        return 'accepted';
      }
      return 'dismissed';
    } catch {
      return 'unavailable';
    }
  }, []);

  const sendTestNotification = useCallback(async () => {
    let currPerm = getNotificationPermission();
    setPermission(currPerm);

    if (currPerm === 'unsupported') {
      onToastRef.current?.('当前浏览器不支持系统级桌面通知 API', 'warn');
      return;
    }
    if (currPerm === 'default') {
      currPerm = await requestPermission();
    }
    if (currPerm !== 'granted') {
      onToastRef.current?.('无法发送系统测试通知：请先在浏览器允许通知权限', 'warn');
      return;
    }

    const activeSwarm =
      parseHashSwarmId(typeof window !== 'undefined' ? window.location.hash : '') ||
      preselectedSwarmIdRef.current;

    emitNotification({
      category: 'test',
      tone: 'info',
      title: 'MATRIX /swarm 桌面通知测试',
      body: '系统级事件通知通道正常，点击此通知将自动聚焦并跳转回驾驶舱。',
      target: activeSwarm ? { view: 'swarm', swarmId: activeSwarm } : { view: 'swarm' },
      forcePopup: true,
    });
    onToastRef.current?.('已发送系统测试通知', 'ok');
  }, [emitNotification, requestPermission]);

  const unreadCount = useMemo(
    () => history.reduce((acc, item) => acc + (item.read ? 0 : 1), 0),
    [history]
  );

  const markAllRead = useCallback(() => {
    setHistory((prev) => (prev.some((i) => !i.read) ? prev.map((i) => ({ ...i, read: true })) : prev));
  }, []);

  const clearHistory = useCallback(() => {
    setHistory([]);
  }, []);

  const openNotificationItem = useCallback(
    (item: DesktopNotificationItem) => {
      setHistory((prev) =>
        prev.map((h) => (h.id === item.id ? { ...h, read: true } : h))
      );
      navigateToTarget(item.target);
    },
    [navigateToTarget]
  );

  return {
    isStandalone,
    canInstallPrompt,
    installPlatformHint,
    promptInstall,
    permission,
    prefs,
    updatePrefs,
    toggleMasterEnabled,
    requestPermission,
    sendTestNotification,
    history,
    unreadCount,
    markAllRead,
    clearHistory,
    openNotificationItem,
  };
}
