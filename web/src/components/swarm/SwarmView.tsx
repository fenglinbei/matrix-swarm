import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Check,
  Copy,
  Cpu,
  FileCode,
  Gauge,
  GitBranch,
  GitMerge,
  Hash,
  Layers,
  Link2,
  Lock,
  Play,
  Plus,
  RefreshCw,
  Search,
  Send,
  Square,
  Terminal,
  Trash2,
  X,
} from 'lucide-react';
import { ApiError, api } from '../../api/client';
import type {
  NodeModelCatalogItem,
  OverviewNode,
  SwarmChannel,
  SwarmDetailResponse,
  SwarmEventFrame,
  SwarmMember,
  SwarmMergePolicy,
  SwarmMessage,
  SwarmModelRouting,
  SwarmSummary,
} from '../../types/telemetry';
import {
  NodeQuotaHintStrip,
  SwarmFilterToolbar,
  SwarmViewModeToggle,
  SwarmVisualKanban,
  WorkgroupJoinModal,
  buildQuotaMapFromBindings,
  type SwarmBoardViewMode,
  type SwarmTagFilter,
} from './SwarmBoardVisuals';
import {
  resolveMemberWorkspaceTarget,
  resolveSwarmRepoTarget,
} from '../../utils/ideDeepLink';
import { IdeOpenMenu } from './IdeOpenMenu';
import { SwarmDiffDrawer, familyBadgeStyle } from './SwarmDiffDrawer';
import {
  SwarmExecutiveBanner,
  SwarmReadableStreamList,
} from './SwarmReadableStream';
import { SwarmSwimlaneTimeline } from './SwarmSwimlaneTimeline';
import { SwarmTopologyGraph } from './SwarmTopologyGraph';
import {
  buildExecutiveSummary,
  buildStreamBlocks,
  enrichSwarmMessages,
  type SwarmPairFilter,
  type SwarmPhaseSegment,
} from './swarmVisualEngine';

export interface MatrixSwarmJumpPayload {
  swarmId: string;
  seq?: number | null;
  memberName?: string | null;
  ts: number;
}

const SWARM_JUMP_MAX_AGE_MS = 30_000;

interface ParsedSwarmJumpTarget {
  swarmId: string;
  seq: number | null;
  memberName: string | null;
}

function normalizePositiveSeq(raw: unknown): number | null {
  if (raw == null || raw === '') return null;
  const num = typeof raw === 'number' ? raw : Number.parseInt(String(raw), 10);
  if (!Number.isFinite(num) || num < 1) return null;
  return Math.floor(num);
}

function normalizeJumpMemberName(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim().replace(/^@+/, '');
  return trimmed || null;
}

function parseSwarmParams(rawParams: string): ParsedSwarmJumpTarget | null {
  const cleaned = rawParams.trim();
  if (!cleaned) return null;
  if (!cleaned.includes('&')) {
    let decodedId = cleaned;
    try {
      decodedId = decodeURIComponent(cleaned);
    } catch {
      // keep raw string
    }
    const id = decodedId.trim();
    return id ? { swarmId: id, seq: null, memberName: null } : null;
  }
  const ampIdx = cleaned.indexOf('&');
  let idPart = cleaned.slice(0, ampIdx);
  try {
    idPart = decodeURIComponent(idPart);
  } catch {
    // keep raw string
  }
  const id = idPart.trim();
  if (!id) return null;
  const params = new URLSearchParams(cleaned.slice(ampIdx + 1));
  return {
    swarmId: id,
    seq: normalizePositiveSeq(params.get('seq')),
    memberName: normalizeJumpMemberName(params.get('member')),
  };
}

function parseSwarmHash(hash: string): ParsedSwarmJumpTarget | null {
  if (!hash || !hash.startsWith('#swarm=')) return null;
  return parseSwarmParams(hash.slice('#swarm='.length));
}

function isFreshJumpTimestamp(ts: unknown): boolean {
  if (typeof ts !== 'number' || !Number.isFinite(ts)) return false;
  const age = Date.now() - ts;
  return age <= SWARM_JUMP_MAX_AGE_MS && age >= -5_000;
}

function readAndClearPendingGlobalJump(): MatrixSwarmJumpPayload | null {
  if (typeof window === 'undefined') return null;
  const w = window as Window & { __MX_PENDING_SWARM_JUMP__?: MatrixSwarmJumpPayload | null };
  const pending = w.__MX_PENDING_SWARM_JUMP__;
  if (!pending) return null;
  try {
    delete w.__MX_PENDING_SWARM_JUMP__;
  } catch {
    w.__MX_PENDING_SWARM_JUMP__ = undefined;
  }
  if (typeof pending.swarmId !== 'string' || !pending.swarmId.trim()) return null;
  if (!isFreshJumpTimestamp(pending.ts)) return null;
  return pending;
}

interface SwarmViewProps {
  nodes: OverviewNode[];
  preselectedSwarmId?: string | null;
  subscribeSwarmEvent: (cb: (ev: SwarmEventFrame) => void) => () => void;
  onToast: (msg: string, tone?: 'info' | 'ok' | 'warn' | 'crit') => void;
  onSwarmChanged?: () => void;
  onOpenQuotas?: () => void;
}

function mergeMessagesBySeq(base: SwarmMessage[], extra: SwarmMessage[]): SwarmMessage[] {
  if (extra.length === 0) return base;
  const bySeq = new Map<number, SwarmMessage>();
  for (const m of base) bySeq.set(m.seq, m);
  for (const m of extra) {
    if (!bySeq.has(m.seq)) {
      bySeq.set(m.seq, m);
    }
  }
  return Array.from(bySeq.values()).sort((a, b) => a.seq - b.seq);
}

function applySwarmEventToDetail(
  prev: SwarmDetailResponse,
  ev: SwarmEventFrame
): SwarmDetailResponse {
  if (ev.event === 'swarm_status' && ev.data.swarm && ev.data.swarm.swarm_id === prev.swarm.swarm_id) {
    const updatedSwarm = ev.data.swarm;
    const incomingPresence = ev.data.coordinator_presence;
    return {
      ...prev,
      swarm: { ...prev.swarm, ...updatedSwarm },
      coordinator_presence: incomingPresence ?? prev.coordinator_presence,
    };
  }
  if (ev.swarm_id !== prev.swarm.swarm_id) return prev;
  if (ev.event === 'post' && ev.data.message) {
    const msg = ev.data.message;
    const mergedMessages = prev.messages.some((m) => m.seq === msg.seq)
      ? prev.messages
      : mergeMessagesBySeq(prev.messages, [msg]);
    return {
      ...prev,
      swarm: {
        ...prev.swarm,
        head_seq: Math.max(prev.swarm.head_seq, msg.seq),
        last_activity_at: Math.max(prev.swarm.last_activity_at, msg.created_at),
        status: ev.data.swarm_completed ? 'completed' : prev.swarm.status,
      },
      messages: mergedMessages,
    };
  }
  if ((ev.event === 'member_state' || ev.event === 'artifact') && ev.data.member) {
    const incomingMem = ev.data.member;
    const exists = prev.members.some((m) => m.name === incomingMem.name);
    const nextMembers = exists
      ? prev.members.map((m) =>
          m.name === incomingMem.name
            ? {
                ...m,
                ...incomingMem,
                diff_patch:
                  incomingMem.diff_patch !== undefined ? incomingMem.diff_patch : m.diff_patch,
              }
            : m
        )
      : [...prev.members, incomingMem];
    return { ...prev, members: nextMembers };
  }
  return prev;
}

function memberStateStyle(
  member: SwarmMember,
  isCompletedSwarm: boolean
): { label: string; color: string; bg: string; pulse?: boolean } {
  if (isCompletedSwarm) {
    if (member.merged_commit) {
      return {
        label: `MERGED · ${member.merged_commit.slice(0, 7)}`,
        color: 'var(--mx-ok-text)',
        bg: 'var(--mx-ok-tint)',
      };
    }
    if (member.name === 'coordinator' || member.last_seen_seq > 0 || member.has_diff) {
      return {
        label: 'COMPLETED',
        color: 'var(--mx-text-secondary)',
        bg: 'var(--mx-surface-inset)',
      };
    }
    return {
      label: 'ARCHIVED',
      color: 'var(--mx-text-tertiary)',
      bg: 'var(--mx-surface-inset)',
    };
  }

  const { state, block_reason: blockReason } = member;
  if (state === 'blocked' || blockReason) {
    const label = blockReason ? `BLOCKED · ${blockReason.toUpperCase()}` : 'BLOCKED';
    return { label, color: 'var(--mx-warn-text)', bg: 'var(--mx-warn-tint)' };
  }
  if (member.merged_commit && state !== 'working' && state !== 'spawning' && state !== 'merging') {
    return {
      label: `MERGED · ${member.merged_commit.slice(0, 7)}`,
      color: 'var(--mx-ok-text)',
      bg: 'var(--mx-ok-tint)',
    };
  }
  switch (state) {
    case 'working':
    case 'spawning':
      return {
        label: state.toUpperCase(),
        color: 'var(--mx-ok-text)',
        bg: 'var(--mx-ok-tint)',
        pulse: true,
      };
    case 'merging':
      return {
        label: 'MERGING',
        color: 'var(--mx-accent-text)',
        bg: 'var(--mx-accent-tint)',
        pulse: true,
      };
    case 'waiting':
      return {
        label: 'WAITING (0 TOK)',
        color: 'var(--mx-sleep)',
        bg: 'var(--mx-sleep-tint)',
      };
    case 'killed':
      return {
        label: 'RETIRED',
        color: 'var(--mx-text-tertiary)',
        bg: 'var(--mx-surface-inset)',
      };
    default:
      return {
        label: state.toUpperCase(),
        color: 'var(--mx-text-tertiary)',
        bg: 'var(--mx-surface-inset)',
      };
  }
}

export const SwarmView: React.FC<SwarmViewProps> = ({
  nodes,
  preselectedSwarmId,
  subscribeSwarmEvent,
  onToast,
  onSwarmChanged,
  onOpenQuotas,
}) => {
  const [swarms, setSwarms] = useState<SwarmSummary[]>([]);
  const [listFilter, setListFilter] = useState<'active' | 'all'>('all');
  const [swarmSearch, setSwarmSearch] = useState<string>('');
  const [viewMode, setViewMode] = useState<SwarmBoardViewMode>('cockpit');
  const [boardSearch, setBoardSearch] = useState<string>('');
  const [tagFilter, setTagFilter] = useState<SwarmTagFilter>('all');
  const [memberFilter, setMemberFilter] = useState<string>('');
  const [pairFilter, setPairFilter] = useState<SwarmPairFilter | null>(null);
  const [groupRounds, setGroupRounds] = useState<boolean>(true);
  const [activePhaseIndex, setActivePhaseIndex] = useState<number | null>(null);
  const [hideStallNoise, setHideStallNoise] = useState<boolean>(true);
  const [quotaByNodeProv, setQuotaByNodeProv] = useState<Record<string, number | null>>({});
  const [joinModalOpen, setJoinModalOpen] = useState<boolean>(false);
  const [selectedSwarmId, setSelectedSwarmId] = useState<string | null>(() => {
    const parsedPre = preselectedSwarmId ? parseSwarmParams(preselectedSwarmId) : null;
    if (parsedPre?.swarmId) return parsedPre.swarmId;
    if (typeof window !== 'undefined') {
      const fromHash = parseSwarmHash(window.location.hash);
      if (fromHash?.swarmId) return fromHash.swarmId;
    }
    return null;
  });
  const [pendingJump, setPendingJump] = useState<MatrixSwarmJumpPayload | null>(null);
  const [detail, setDetail] = useState<SwarmDetailResponse | null>(null);
  const [selectedChannel, setSelectedChannel] = useState<string>('*');
  const [loadingList, setLoadingList] = useState<boolean>(true);
  const [loadingDetail, setLoadingDetail] = useState<boolean>(false);
  const [detailSyncing, setDetailSyncing] = useState<boolean>(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);

  // Composer state
  const [composerAuthor, setComposerAuthor] = useState<'human' | 'coordinator'>('human');
  const [composerText, setComposerText] = useState<string>('');
  const [highlightedSeq, setHighlightedSeq] = useState<number | null>(null);

  // Modals & Drawer state
  const [drawerMemberName, setDrawerMemberName] = useState<string | null>(null);
  const [createOpen, setCreateOpen] = useState<boolean>(false);
  const [addWorkerOpen, setAddWorkerOpen] = useState<boolean>(false);
  const [mcpGuideOpen, setMcpGuideOpen] = useState<boolean>(false);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [promoteConfirmTarget, setPromoteConfirmTarget] = useState<{
    swarmId: string;
    swarmTitle: string;
    peerName: string;
    nodeId: string;
    agentKind: string;
    providerModel: string;
  } | null>(null);
  const [promotedHandoverHint, setPromotedHandoverHint] = useState<{
    swarmId: string;
    peerName: string;
    epoch: number;
    prompt: string;
  } | null>(null);

  // New Swarm form
  const [newTitle, setNewTitle] = useState<string>('');
  const [newProject, setNewProject] = useState<string>('matrix-swarm');
  const [newRepoRoot, setNewRepoRoot] = useState<string>('');
  const [newHomeNode, setNewHomeNode] = useState<string>(() => nodes[0]?.id || 'local');
  const [newMergePolicy, setNewMergePolicy] = useState<SwarmMergePolicy>('coordinator');
  const [newModelRouting, setNewModelRouting] = useState<SwarmModelRouting>('hetero-review');

  useEffect(() => {
    if (nodes.length > 0 && !nodes.some((n) => n.id === newHomeNode)) {
      setNewHomeNode(nodes[0].id);
    }
  }, [nodes, newHomeNode]);

  // New Channel form
  const [newChannelName, setNewChannelName] = useState<string>('');

  // Add Worker form
  const [wName, setWName] = useState<string>('');
  const [wRole, setWRole] = useState<
    'author' | 'sub-author' | 'verifier' | 'visual-verifier' | 'researcher'
  >('author');
  const [wNode, setWNode] = useState<string>('auto');
  const [wDriver, setWDriver] = useState<'auto' | 'paseo' | 'cli' | 'attach'>('auto');
  const [wModel, setWModel] = useState<string>('');
  const [wEffort, setWEffort] = useState<string>('');
  const [wWorkspace, setWWorkspace] = useState<'worktree' | 'inherit'>('worktree');
  const [wOwnedPaths, setWOwnedPaths] = useState<string>('');
  const [wResources, setWResources] = useState<string>('');
  const [wChannel, setWChannel] = useState<string>('main');
  const [wBrief, setWBrief] = useState<string>('');

  const streamScrollRef = useRef<HTMLDivElement | null>(null);
  const landedSwarmKeyRef = useRef<string | null>(null);
  const userPinnedSeqRef = useRef<{ swarmId: string; seq: number } | null>(null);
  const detailRef = useRef<SwarmDetailResponse | null>(null);
  detailRef.current = detail;
  const selectedSwarmIdRef = useRef<string | null>(selectedSwarmId);
  selectedSwarmIdRef.current = selectedSwarmId;
  const detailReqGenRef = useRef<number>(0);
  const listReqGenRef = useRef<number>(0);
  const jumpGenRef = useRef<number>(0);
  const jumpScrollTimerRef = useRef<number | null>(null);
  const jumpHighlightTimerRef = useRef<number | null>(null);
  const pendingJumpRef = useRef<MatrixSwarmJumpPayload | null>(null);
  const wsMutationGenRef = useRef<number>(0);
  const recentWsEventsRef = useRef<
    Array<{ seq: number; swarmId: string; ev: SwarmEventFrame }>
  >([]);
  const inFlightWsStartsRef = useRef<
    Map<number, { swarmId: string; wsSeqAtStart: number }>
  >(new Map());
  const draftBySwarmRef = useRef<
    Record<string, { text: string; author: 'human' | 'coordinator' }>
  >({});
  const prevSwarmForDraftRef = useRef<string | null>(selectedSwarmId);
  const composerRef = useRef<HTMLTextAreaElement | null>(null);

  const scrollStreamToSeq = useCallback((seq: number, behavior: ScrollBehavior = 'smooth') => {
    const container = streamScrollRef.current;
    if (!container) return;
    let el: HTMLElement | null = document.getElementById(`swarm-post-${seq}`);
    if (!el) {
      const rounds = container.querySelectorAll<HTMLElement>('[data-round-start]');
      for (const r of rounds) {
        const s = Number(r.dataset.roundStart);
        const e = Number(r.dataset.roundEnd);
        if (Number.isFinite(s) && Number.isFinite(e) && seq >= s && seq <= e) {
          el = r;
          break;
        }
      }
    }
    if (!el) return;
    const containerRect = container.getBoundingClientRect();
    const elRect = el.getBoundingClientRect();
    const offsetInside = elRect.top - containerRect.top + container.scrollTop;
    const targetTop = Math.max(0, offsetInside - Math.max(14, container.clientHeight * 0.12));
    container.scrollTo({ top: targetTop, behavior });
  }, []);

  const loadSwarmList = useCallback(
    async (keepSelection = true) => {
      const reqGen = ++listReqGenRef.current;
      try {
        const res = await api.listSwarms(listFilter);
        if (reqGen !== listReqGenRef.current) return;
        setSwarms(res.swarms);
        const parsedPreselected = preselectedSwarmId
          ? parseSwarmParams(preselectedSwarmId)?.swarmId || preselectedSwarmId
          : null;
        setSelectedSwarmId((curr) => {
          if (keepSelection && (curr || pendingJumpRef.current?.swarmId)) {
            return curr || pendingJumpRef.current!.swarmId;
          }
          const nextId =
            parsedPreselected && res.swarms.some((s) => s.swarm_id === parsedPreselected)
              ? parsedPreselected
              : res.swarms[0]?.swarm_id || null;
          return nextId ?? curr;
        });
      } catch (err) {
        if (reqGen === listReqGenRef.current) {
          onToast(err instanceof Error ? err.message : '加载 Swarm 列表失败', 'crit');
        }
      } finally {
        if (reqGen === listReqGenRef.current) {
          setLoadingList(false);
        }
      }
    },
    [listFilter, onToast, preselectedSwarmId]
  );

  const pruneRecentWsEvents = useCallback(() => {
    const buf = recentWsEventsRef.current;
    if (buf.length <= 64) return;
    let minProtectedSeq = Infinity;
    for (const entry of inFlightWsStartsRef.current.values()) {
      if (entry.swarmId === selectedSwarmIdRef.current && entry.wsSeqAtStart < minProtectedSeq) {
        minProtectedSeq = entry.wsSeqAtStart;
      }
    }
    let dropCount = 0;
    while (buf.length - dropCount > 64 && buf[dropCount].seq <= minProtectedSeq) {
      dropCount++;
    }
    if (dropCount > 0) {
      buf.splice(0, dropCount);
    }
  }, []);

  const commitReconciledDetail = useCallback(
    (swarmId: string, snapshot: SwarmDetailResponse, wsSeqAtStart: number) => {
      let reconciled = snapshot;
      for (const item of recentWsEventsRef.current) {
        if (item.swarmId === swarmId && item.seq > wsSeqAtStart) {
          reconciled = applySwarmEventToDetail(reconciled, item.ev);
        }
      }
      setDetail((prev) => {
        if (!prev || prev.swarm.swarm_id !== swarmId) return reconciled;
        const mergedMessages = mergeMessagesBySeq(reconciled.messages, prev.messages);
        const highestMsgSeq = mergedMessages[mergedMessages.length - 1]?.seq ?? 0;
        const prevIsTerminal =
          prev.swarm.status === 'completed' || prev.swarm.status === 'archived';
        const effectiveStatus =
          prevIsTerminal && reconciled.swarm.status === 'active'
            ? prev.swarm.status
            : reconciled.swarm.status;
        return {
          ...reconciled,
          swarm: {
            ...reconciled.swarm,
            status: effectiveStatus,
            head_seq: Math.max(reconciled.swarm.head_seq, prev.swarm.head_seq, highestMsgSeq),
            last_activity_at: Math.max(
              reconciled.swarm.last_activity_at,
              prev.swarm.last_activity_at
            ),
            coordinator_epoch:
              prev.swarm.coordinator_epoch != null && reconciled.swarm.coordinator_epoch != null
                ? Math.max(reconciled.swarm.coordinator_epoch, prev.swarm.coordinator_epoch)
                : reconciled.swarm.coordinator_epoch ?? prev.swarm.coordinator_epoch,
          },
          messages: mergedMessages,
        };
      });
    },
    []
  );

  const loadSwarmDetail = useCallback(
    async (swarmId: string, silent = false) => {
      // Never allow a delayed callback from a previously selected swarm to preempt the active swarm's request generation
      if (selectedSwarmIdRef.current !== null && swarmId !== selectedSwarmIdRef.current) {
        return;
      }
      const reqGen = ++detailReqGenRef.current;
      const wsSeqAtStart = wsMutationGenRef.current;
      inFlightWsStartsRef.current.set(reqGen, { swarmId, wsSeqAtStart });
      setDetailSyncing(true);
      if (!silent) {
        setLoadingDetail(true);
      }
      try {
        let d = await api.getSwarmDetail(swarmId, true);
        if (
          reqGen !== detailReqGenRef.current ||
          selectedSwarmIdRef.current !== swarmId ||
          d.swarm.swarm_id !== swarmId
        ) {
          return;
        }

        // Immediately commit fresh members/artifacts/status BEFORE early-history backfill so stale Diff checkboxes are invalidated at t=0ms
        const firstLoadedSeq = d.messages[0]?.seq ?? 0;
        const prevForSameSwarm =
          detailRef.current?.swarm.swarm_id === swarmId ? detailRef.current : null;
        const existingSeqSet = new Set<number>(
          prevForSameSwarm ? prevForSameSwarm.messages.map((m) => m.seq) : []
        );
        const alreadyHasFullPrefix =
          firstLoadedSeq <= 1 ||
          (existingSeqSet.size > 0 &&
            Array.from({ length: Math.min(firstLoadedSeq - 1, 500) }, (_, idx) => idx + 1).every(
              (s) => existingSeqSet.has(s)
            ));

        let didInsertNewEarlyPosts = false;
        if (firstLoadedSeq > 1 && !alreadyHasFullPrefix) {
          commitReconciledDetail(swarmId, d, wsSeqAtStart);
          try {
            const backfillParams =
              firstLoadedSeq - 1 <= 500
                ? { since: 0, limit: firstLoadedSeq - 1, full: true }
                : { seq: 1, full: true };
            const early = await api.getSwarmMessages(swarmId, backfillParams);
            if (
              Array.isArray(early.messages) &&
              early.messages.length > 0 &&
              reqGen === detailReqGenRef.current &&
              selectedSwarmIdRef.current === swarmId
            ) {
              const liveExistingSeqs = new Set<number>(
                detailRef.current?.swarm.swarm_id === swarmId
                  ? detailRef.current.messages.map((m) => m.seq)
                  : []
              );
              const beforeCutoff = early.messages.filter((m) => m.seq < firstLoadedSeq);
              if (beforeCutoff.some((m) => !liveExistingSeqs.has(m.seq))) {
                didInsertNewEarlyPosts = true;
              }
              if (beforeCutoff.length > 0) {
                d = {
                  ...d,
                  messages: mergeMessagesBySeq(d.messages, beforeCutoff),
                };
              }
            }
          } catch {
            // Graceful fallback when mock/offline endpoint omits /messages backfill
          }
        }

        if (
          reqGen === detailReqGenRef.current &&
          selectedSwarmIdRef.current === swarmId &&
          d.swarm.swarm_id === swarmId
        ) {
          commitReconciledDetail(swarmId, d, wsSeqAtStart);
          // Re-anchor one time ONLY if newly fetched early history was actually prepended while a user jump pin was active, then consume the pin
          const activePin = userPinnedSeqRef.current;
          if (activePin?.swarmId === swarmId) {
            userPinnedSeqRef.current = null;
            if (didInsertNewEarlyPosts) {
              const pinnedSeq = activePin.seq;
              setHighlightedSeq(pinnedSeq);
              window.setTimeout(() => {
                if (selectedSwarmIdRef.current === swarmId) {
                  scrollStreamToSeq(pinnedSeq, 'auto');
                }
              }, 35);
              window.setTimeout(() => {
                setHighlightedSeq((curr) => (curr === pinnedSeq ? null : curr));
              }, 1800);
            }
          }
        }
      } catch (err) {
        if (!silent && reqGen === detailReqGenRef.current && selectedSwarmIdRef.current === swarmId) {
          setDetail((prev) => (prev?.swarm.swarm_id === swarmId ? prev : null));
          onToast(err instanceof Error ? err.message : '加载 Swarm 详情失败', 'crit');
        }
      } finally {
        inFlightWsStartsRef.current.delete(reqGen);
        pruneRecentWsEvents();
        let anyActiveForSelected = false;
        for (const entry of inFlightWsStartsRef.current.values()) {
          if (entry.swarmId === selectedSwarmIdRef.current) {
            anyActiveForSelected = true;
            break;
          }
        }
        if (!anyActiveForSelected) {
          setDetailSyncing(false);
        }
        // Always clear loadingDetail once the latest request generation for the selected swarm settles (even if silent=true won the race)
        if (reqGen === detailReqGenRef.current && selectedSwarmIdRef.current === swarmId) {
          setLoadingDetail(false);
        }
      }
    },
    [commitReconciledDetail, onToast, pruneRecentWsEvents, scrollStreamToSeq]
  );

  const loadQuotaMap = useCallback(async () => {
    try {
      const q = await api.getAiQuotaOverview();
      const pctByAcc: Record<string, number | null> = {};
      for (const acc of q.accounts) {
        pctByAcc[acc.account_id] = acc.effective_remaining_pct;
      }
      setQuotaByNodeProv(buildQuotaMapFromBindings(q.node_bindings, pctByAcc));
    } catch {
      // silent fallback if quota table is warming up
    }
  }, []);

  useEffect(() => {
    void loadSwarmList(true);
    void loadQuotaMap();
  }, [loadSwarmList, loadQuotaMap]);

  const enqueuePendingJump = useCallback((raw: Partial<MatrixSwarmJumpPayload> | null | undefined) => {
    if (!raw || typeof raw.swarmId !== 'string') return;
    const parsed = parseSwarmParams(raw.swarmId);
    if (!parsed?.swarmId) return;
    const seq = normalizePositiveSeq(raw.seq) ?? parsed.seq;
    const memberName = normalizeJumpMemberName(raw.memberName) ?? parsed.memberName;
    const targetSwarmId = parsed.swarmId;

    if (seq != null) {
      userPinnedSeqRef.current = { swarmId: targetSwarmId, seq };
      landedSwarmKeyRef.current = targetSwarmId;
    }
    const nextPending: MatrixSwarmJumpPayload = {
      swarmId: targetSwarmId,
      seq,
      memberName,
      ts: typeof raw.ts === 'number' && Number.isFinite(raw.ts) ? raw.ts : Date.now(),
    };
    pendingJumpRef.current = nextPending;
    setPendingJump(nextPending);
    selectedSwarmIdRef.current = targetSwarmId;
    setSelectedSwarmId((curr) => (curr === targetSwarmId ? curr : targetSwarmId));
    if (
      typeof window !== 'undefined' &&
      window.location.hash.startsWith('#swarm=') &&
      window.location.hash.includes('&')
    ) {
      try {
        window.history.replaceState(null, '', `#swarm=${encodeURIComponent(targetSwarmId)}`);
      } catch {
        // ignore history API errors
      }
    }
  }, []);

  useEffect(() => {
    if (!preselectedSwarmId) return;
    const parsed = parseSwarmParams(preselectedSwarmId);
    if (!parsed?.swarmId) return;
    if (parsed.seq != null || parsed.memberName) {
      enqueuePendingJump({
        swarmId: parsed.swarmId,
        seq: parsed.seq,
        memberName: parsed.memberName,
        ts: Date.now(),
      });
    } else {
      setSelectedSwarmId((curr) => (curr === parsed.swarmId ? curr : parsed.swarmId));
    }
  }, [enqueuePendingJump, preselectedSwarmId]);

  // Consume buffered desktop-notification jump payload (30s TTL) & initial URL hash deep-jump params, and listen for live mx:swarm-jump events
  useEffect(() => {
    const buffered = readAndClearPendingGlobalJump();
    if (buffered) {
      enqueuePendingJump(buffered);
    } else if (typeof window !== 'undefined') {
      const hashTarget = parseSwarmHash(window.location.hash);
      if (hashTarget && (hashTarget.seq != null || hashTarget.memberName)) {
        enqueuePendingJump({
          swarmId: hashTarget.swarmId,
          seq: hashTarget.seq,
          memberName: hashTarget.memberName,
          ts: Date.now(),
        });
      }
    }

    const onJump = (ev: Event) => {
      const payload = (ev as CustomEvent<MatrixSwarmJumpPayload>).detail;
      if (!payload || typeof payload.swarmId !== 'string' || !payload.swarmId.trim()) return;
      if (typeof payload.ts === 'number' && !isFreshJumpTimestamp(payload.ts)) return;
      if (typeof window !== 'undefined') {
        const w = window as Window & { __MX_PENDING_SWARM_JUMP__?: MatrixSwarmJumpPayload | null };
        if (w.__MX_PENDING_SWARM_JUMP__?.ts === payload.ts) {
          try {
            delete w.__MX_PENDING_SWARM_JUMP__;
          } catch {
            w.__MX_PENDING_SWARM_JUMP__ = undefined;
          }
        }
      }
      enqueuePendingJump(payload);
    };

    window.addEventListener('mx:swarm-jump', onJump);
    return () => window.removeEventListener('mx:swarm-jump', onJump);
  }, [enqueuePendingJump]);

  // Publish currently focused swarmId globally so desktop notifications suppress redundant OS popups even on bare #swarm
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const w = window as Window & { __MX_ACTIVE_SWARM_ID__?: string | null };
    w.__MX_ACTIVE_SWARM_ID__ = selectedSwarmId;
    return () => {
      w.__MX_ACTIVE_SWARM_ID__ = null;
    };
  }, [selectedSwarmId]);

  useEffect(() => {
    return () => {
      if (jumpScrollTimerRef.current !== null) {
        window.clearTimeout(jumpScrollTimerRef.current);
      }
      if (jumpHighlightTimerRef.current !== null) {
        window.clearTimeout(jumpHighlightTimerRef.current);
      }
    };
  }, []);

  // Isolate composer text & author draft per swarm
  useEffect(() => {
    const prevId = prevSwarmForDraftRef.current;
    if (prevId === selectedSwarmId) return;
    prevSwarmForDraftRef.current = selectedSwarmId;
    const saved = selectedSwarmId ? draftBySwarmRef.current[selectedSwarmId] : undefined;
    setComposerText(saved?.text ?? '');
    setComposerAuthor(saved?.author ?? 'human');
  }, [selectedSwarmId]);

  useEffect(() => {
    if (selectedSwarmId && prevSwarmForDraftRef.current === selectedSwarmId) {
      draftBySwarmRef.current[selectedSwarmId] = {
        text: composerText,
        author: composerAuthor,
      };
    }
  }, [composerAuthor, composerText, selectedSwarmId]);

  useEffect(() => {
    if (selectedSwarmId) {
      if (userPinnedSeqRef.current?.swarmId !== selectedSwarmId) {
        userPinnedSeqRef.current = null;
      }
      setDetail((prev) => (prev?.swarm.swarm_id === selectedSwarmId ? prev : null));
      setDrawerMemberName(null);
      setSelectedChannel('*');
      setTagFilter('all');
      setMemberFilter('');
      setPairFilter(null);
      setActivePhaseIndex(null);
      setHighlightedSeq(null);
      setBoardSearch('');
      void loadSwarmDetail(selectedSwarmId);
    } else {
      detailReqGenRef.current += 1;
      inFlightWsStartsRef.current.clear();
      userPinnedSeqRef.current = null;
      setDetailSyncing(false);
      setDetail(null);
      setDrawerMemberName(null);
    }
  }, [selectedSwarmId, loadSwarmDetail]);

  // Periodic 60s silent detail refresh while tab is visible so coordinator_presence idle/listening never goes stale
  useEffect(() => {
    if (!selectedSwarmId) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') {
        void loadSwarmDetail(selectedSwarmId, true);
      }
    }, 60_000);
    return () => window.clearInterval(timer);
  }, [selectedSwarmId, loadSwarmDetail]);

  // Real-time WebSocket stream updates
  useEffect(() => {
    return subscribeSwarmEvent((ev) => {
      if (ev.event === 'quota_update') {
        void loadQuotaMap();
        return;
      }
      if (ev.event === 'catalog_update' && Array.isArray(ev.data.models)) {
        const incoming = ev.data.models as NodeModelCatalogItem[];
        const nid = ev.data.node_id;
        setDetail((prev) => {
          if (!prev) return prev;
          const rest = nid
            ? prev.available_models.filter((m) => m.node_id !== nid)
            : [];
          return { ...prev, available_models: [...rest, ...incoming] };
        });
        return;
      }

      const recordWsEvent = (targetId: string) => {
        const nextSeq = ++wsMutationGenRef.current;
        const buf = recentWsEventsRef.current;
        buf.push({ seq: nextSeq, swarmId: targetId, ev });
        pruneRecentWsEvents();
      };

      if (ev.event === 'swarm_status' && ev.data.swarm) {
        const updatedSwarm = ev.data.swarm;
        setSwarms((prev) => {
          const exists = prev.some((s) => s.swarm_id === updatedSwarm.swarm_id);
          return exists
            ? prev.map((s) => (s.swarm_id === updatedSwarm.swarm_id ? { ...s, ...updatedSwarm } : s))
            : [updatedSwarm, ...prev];
        });
        if (updatedSwarm.swarm_id === selectedSwarmId) {
          recordWsEvent(updatedSwarm.swarm_id);
          let epochChanged = false;
          setDetail((prev) => {
            if (!prev) return prev;
            if (
              updatedSwarm.coordinator_epoch != null &&
              prev.swarm.coordinator_epoch != null &&
              updatedSwarm.coordinator_epoch !== prev.swarm.coordinator_epoch
            ) {
              epochChanged = true;
            }
            return applySwarmEventToDetail(prev, ev);
          });
          if (epochChanged) {
            void loadSwarmDetail(updatedSwarm.swarm_id, true);
          }
        }
        onSwarmChanged?.();
        return;
      }

      if (ev.swarm_id !== selectedSwarmId) {
        void loadSwarmList(true);
        return;
      }

      if (ev.event === 'post' && ev.data.message) {
        recordWsEvent(ev.swarm_id);
        const msg = ev.data.message;
        setDetail((prev) => (prev ? applySwarmEventToDetail(prev, ev) : prev));
        setSwarms((prev) =>
          prev.map((s) =>
            s.swarm_id === ev.swarm_id
              ? {
                  ...s,
                  head_seq: Math.max(s.head_seq, msg.seq),
                  last_activity_at: msg.created_at,
                  status: ev.data.swarm_completed ? 'completed' : s.status,
                  blocked_count: ev.data.swarm_completed ? 0 : s.blocked_count,
                }
              : s
          )
        );
      } else if ((ev.event === 'member_state' || ev.event === 'artifact') && ev.data.member) {
        recordWsEvent(ev.swarm_id);
        setDetail((prev) => (prev ? applySwarmEventToDetail(prev, ev) : prev));
        onSwarmChanged?.();
      }
    });
  }, [loadQuotaMap, loadSwarmDetail, loadSwarmList, onSwarmChanged, pruneRecentWsEvents, selectedSwarmId, subscribeSwarmEvent]);

  const filteredSwarms = useMemo(() => {
    const q = swarmSearch.trim().toLowerCase();
    if (!q) return swarms;
    return swarms.filter(
      (s) =>
        s.title.toLowerCase().includes(q) ||
        s.project.toLowerCase().includes(q) ||
        s.swarm_id.toLowerCase().includes(q) ||
        s.home_node.toLowerCase().includes(q)
    );
  }, [swarms, swarmSearch]);

  const { enrichedMessages, phases } = useMemo(() => {
    if (!detail) return { enrichedMessages: [], phases: [] };
    const res = enrichSwarmMessages(detail);
    return { enrichedMessages: res.messages, phases: res.phases };
  }, [detail]);

  const executiveSummary = useMemo(() => {
    if (!detail) return null;
    return buildExecutiveSummary(detail, enrichedMessages, phases);
  }, [detail, enrichedMessages, phases]);

  const isCompletedSwarm = Boolean(executiveSummary?.isCompleted);

  const { visibleEnrichedMessages, channelTotalCount, hiddenStallCount } = useMemo(() => {
    if (!detail) return { visibleEnrichedMessages: [], channelTotalCount: 0, hiddenStallCount: 0 };
    const chMsgs =
      selectedChannel === '*'
        ? enrichedMessages
        : enrichedMessages.filter((item) => item.raw.channel === selectedChannel);

    const attachPeerSet = new Set(
      detail.members.filter((m) => m.driver === 'attach').map((m) => m.name.toLowerCase())
    );
    attachPeerSet.add('coordinator');
    attachPeerSet.add('human');

    let stallSkipped = 0;
    const q = boardSearch.trim().toLowerCase();

    const filtered = chMsgs.filter((item) => {
      const msg = item.raw;
      if (hideStallNoise && item.isStall && tagFilter !== 'alerts' && !q && highlightedSeq !== item.seq) {
        stallSkipped++;
        return false;
      }

      if (pairFilter) {
        const aLow = pairFilter.a.toLowerCase();
        const bLow = pairFilter.b.toLowerCase();
        const authorLow = item.author.toLowerCase();
        const ab = authorLow === aLow && item.targets.includes(bLow);
        const ba = authorLow === bLow && item.targets.includes(aLow);
        if (!ab && !ba) return false;
      }

      if (memberFilter) {
        const mLow = memberFilter.toLowerCase();
        const hitAuthor = item.author.toLowerCase() === mLow;
        const hitTarget = item.targets.includes(mLow);
        const hitMention = msg.mentions.some((x) => x.toLowerCase() === mLow);
        if (!hitAuthor && !hitTarget && !hitMention) return false;
      }

      if (tagFilter === 'milestones') {
        const isMilestoneVerdict = [
          'closeout',
          'go',
          'merged',
          'no-go',
          'done',
          'checkpoint',
          'epoch',
        ].includes(item.verdict);
        if (
          !isMilestoneVerdict &&
          msg.tag !== '[checkpoint]' &&
          msg.tag !== '[done]' &&
          msg.tag !== '[merged]' &&
          msg.kind !== 'decision' &&
          msg.seq !== 1
        ) {
          return false;
        }
      } else if (tagFilter === 'briefs') {
        if (msg.kind !== 'brief' && item.verdict !== 'dispatch') return false;
      } else if (tagFilter === 'peers') {
        if (!attachPeerSet.has(item.author.toLowerCase())) return false;
      } else if (tagFilter === 'alerts') {
        if (
          item.verdict !== 'alert' &&
          item.verdict !== 'no-go' &&
          !item.isStall &&
          msg.tag !== '[stall]' &&
          msg.tag !== '[quota]' &&
          msg.tag !== '[blocked]' &&
          msg.tag !== '[out-of-scope]' &&
          msg.kind !== 'alert' &&
          msg.kind !== 'stall'
        ) {
          return false;
        }
      }

      if (q) {
        const seqMatch = `#${msg.seq}` === q || String(msg.seq) === q;
        const bodyMatch = msg.body.toLowerCase().includes(q);
        const headlineMatch = item.headline.toLowerCase().includes(q);
        const authorMatch = `@${msg.author.toLowerCase()}`.includes(q);
        const tagMatch =
          (msg.tag || '').toLowerCase().includes(q) ||
          item.verdictLabel.toLowerCase().includes(q);
        const evidenceMatch = item.evidence.some((ev) =>
          ev.label.toLowerCase().includes(q) || ev.copyValue.toLowerCase().includes(q)
        );
        if (!seqMatch && !bodyMatch && !headlineMatch && !authorMatch && !tagMatch && !evidenceMatch) {
          return false;
        }
      }
      return true;
    });

    return {
      visibleEnrichedMessages: filtered,
      channelTotalCount: chMsgs.length,
      hiddenStallCount: stallSkipped,
    };
  }, [
    boardSearch,
    detail,
    enrichedMessages,
    hideStallNoise,
    highlightedSeq,
    memberFilter,
    pairFilter,
    selectedChannel,
    tagFilter,
  ]);

  const hasActiveStreamFilter = Boolean(
    boardSearch.trim() ||
      memberFilter ||
      pairFilter ||
      tagFilter !== 'all' ||
      selectedChannel !== '*'
  );

  const streamBlocks = useMemo(
    () =>
      buildStreamBlocks(visibleEnrichedMessages, {
        groupRounds,
        hasActiveFilter: hasActiveStreamFilter,
        highlightedSeq,
        compactSeq: detail?.swarm.compact_seq,
      }),
    [
      detail?.swarm.compact_seq,
      groupRounds,
      hasActiveStreamFilter,
      highlightedSeq,
      visibleEnrichedMessages,
    ]
  );

  // Automatic initial landing on the latest active stage for long boards (>12 substantive posts)
  useEffect(() => {
    if (viewMode !== 'cockpit' || loadingDetail || !detail || !executiveSummary) return;
    if (detail.swarm.swarm_id !== selectedSwarmId) return;
    if (landedSwarmKeyRef.current === detail.swarm.swarm_id) return;
    if (userPinnedSeqRef.current?.swarmId === detail.swarm.swarm_id) {
      landedSwarmKeyRef.current = detail.swarm.swarm_id;
      return;
    }
    const targetSwarmId = detail.swarm.swarm_id;
    const landingSeq = executiveSummary.recommendedLandingSeq;
    const rafId = window.requestAnimationFrame(() => {
      if (!streamScrollRef.current || selectedSwarmIdRef.current !== targetSwarmId) return;
      landedSwarmKeyRef.current = targetSwarmId;
      if (landingSeq != null) {
        scrollStreamToSeq(landingSeq, 'auto');
      } else {
        streamScrollRef.current.scrollTo({ top: 0, behavior: 'auto' });
      }
    });
    return () => window.cancelAnimationFrame(rafId);
  }, [detail, executiveSummary, loadingDetail, scrollStreamToSeq, selectedSwarmId, viewMode]);

  const drawerMember = useMemo(
    () => detail?.members.find((m) => m.name === drawerMemberName) || null,
    [detail?.members, drawerMemberName]
  );

  const workerModelOptions = useMemo(() => {
    const models = detail?.available_models || [];
    const out: string[] = [];
    for (const item of models) {
      if ((wNode === 'auto' || item.node_id === wNode) && item.status === 'available') {
        for (const m of item.models) {
          const v = `${item.provider}/${m}`;
          if (!out.includes(v)) out.push(v);
        }
      }
    }
    if (out.length === 0) {
      for (const item of models) {
        if (item.status === 'available') {
          for (const m of item.models) {
            const v = `${item.provider}/${m}`;
            if (!out.includes(v)) out.push(v);
          }
        }
      }
    }
    if (out.length === 0) {
      out.push(
        'claude/claude-sonnet-4-5',
        'claude/claude-opus-4-1',
        'codex/gpt-5-codex',
        'codex/o3',
        'antigravity/gemini-2.5-pro',
        'antigravity/gemini-4-neon-xhigh',
        'antigravity/gemini-4-carbon-high',
        'antigravity/gemini-helium-xhigh',
        'codex/gpt-6.3-astra@max',
        'claude/claude-opus-5-6@max',
        'claude/claude-opus-5-5@max'
      );
    }
    return out;
  }, [detail?.available_models, wNode]);

  const jumpToSeq = useCallback(
    (seq: number) => {
      if (!Number.isFinite(seq) || seq < 1) return;
      const myGen = ++jumpGenRef.current;
      if (jumpScrollTimerRef.current !== null) {
        window.clearTimeout(jumpScrollTimerRef.current);
        jumpScrollTimerRef.current = null;
      }
      if (jumpHighlightTimerRef.current !== null) {
        window.clearTimeout(jumpHighlightTimerRef.current);
        jumpHighlightTimerRef.current = null;
      }

      const activeId = detail?.swarm.swarm_id || selectedSwarmId;
      if (activeId) {
        // Explicit user jump supersedes automatic initial landing; only arm one-shot prepend pin if early history is still syncing or truncated
        landedSwarmKeyRef.current = activeId;
        const earlyPending =
          !detail ||
          detailSyncing ||
          loadingDetail ||
          (detail.messages.length > 0 && detail.messages[0].seq > 1);
        userPinnedSeqRef.current = earlyPending ? { swarmId: activeId, seq } : null;
      }
      const alreadyLoaded = Boolean(detail?.messages.some((m) => m.seq === seq));

      if (viewMode !== 'cockpit') setViewMode('cockpit');
      setSelectedChannel('*');
      setTagFilter('all');
      setMemberFilter('');
      setPairFilter(null);
      setBoardSearch('');
      const matchedPhase = phases.find((p) => seq >= p.startSeq && seq <= p.endSeq);
      if (matchedPhase) {
        setActivePhaseIndex(matchedPhase.index);
      }

      const performHighlightAndScroll = () => {
        if (myGen !== jumpGenRef.current) return;
        setHighlightedSeq(seq);
        jumpScrollTimerRef.current = window.setTimeout(() => {
          jumpScrollTimerRef.current = null;
          if (myGen !== jumpGenRef.current) return;
          scrollStreamToSeq(seq, 'smooth');
        }, 65);
        jumpHighlightTimerRef.current = window.setTimeout(() => {
          jumpHighlightTimerRef.current = null;
          if (myGen !== jumpGenRef.current) return;
          setHighlightedSeq((curr) => (curr === seq ? null : curr));
        }, 2600);
      };

      if (alreadyLoaded || !activeId) {
        performHighlightAndScroll();
        return;
      }

      // Lazy-fetch a specific #seq outside the currently loaded message window
      void api
        .getSwarmMessages(activeId, { seq, full: true })
        .then((res) => {
          if (myGen !== jumpGenRef.current || selectedSwarmIdRef.current !== activeId) return;
          const hit = (res.messages || []).filter((m) => m.seq === seq);
          if (hit.length === 0) {
            onToast(`目标楼层 #${seq} 不在当前可用历史中`, 'warn');
            return;
          }
          setDetail((prev) => {
            if (!prev || prev.swarm.swarm_id !== activeId) return prev;
            return {
              ...prev,
              messages: mergeMessagesBySeq(prev.messages, hit),
            };
          });
          performHighlightAndScroll();
        })
        .catch(() => {
          if (myGen === jumpGenRef.current && selectedSwarmIdRef.current === activeId) {
            onToast(`目标楼层 #${seq} 位于已截断的早期历史窗口之外`, 'warn');
          }
        });
    },
    [detail, detailSyncing, loadingDetail, onToast, phases, scrollStreamToSeq, selectedSwarmId, viewMode]
  );

  // Execute queued notification / URL-hash deep jump once the target swarm detail has finished loading
  useEffect(() => {
    if (!pendingJump || !detail || loadingDetail) return;
    if (detail.swarm.swarm_id !== pendingJump.swarmId) return;
    const toRun = pendingJump;
    pendingJumpRef.current = null;
    setPendingJump(null);
    if (toRun.seq != null && toRun.seq >= 1) {
      jumpToSeq(toRun.seq);
    }
    if (toRun.memberName) {
      const wantLow = toRun.memberName.toLowerCase();
      const matched =
        detail.members.find((m) => m.name === toRun.memberName) ||
        detail.members.find((m) => m.name.toLowerCase() === wantLow);
      if (matched) {
        setDrawerMemberName(matched.name);
      } else {
        onToast(`未找到目标成员 @${toRun.memberName}`, 'warn');
      }
    }
  }, [detail, jumpToSeq, loadingDetail, onToast, pendingJump]);

  const handleSelectPhase = useCallback(
    (phase: SwarmPhaseSegment) => {
      setActivePhaseIndex(phase.index);
      jumpToSeq(phase.startSeq);
    },
    [jumpToSeq]
  );

  const handleJumpLatestStage = useCallback(() => {
    if (!detail || !executiveSummary) return;
    setActivePhaseIndex(executiveSummary.activePhaseIndex);
    const targetSeq =
      executiveSummary.recommendedLandingSeq ??
      phases[phases.length - 1]?.startSeq ??
      detail.swarm.head_seq;
    if (targetSeq > 0) {
      jumpToSeq(targetSeq);
    }
  }, [detail, executiveSummary, jumpToSeq, phases]);

  const insertMention = (name: string, refSeq?: number) => {
    if (viewMode !== 'cockpit') setViewMode('cockpit');
    const prefix = refSeq ? `@${name} 参考 #${refSeq}：` : `@${name} `;
    setComposerText((prev) => (prev.startsWith(`@${name}`) ? prev : `${prefix}${prev}`));
    window.setTimeout(() => composerRef.current?.focus(), 40);
  };

  const handleSendMessage = async () => {
    const targetSwarmId = detail?.swarm.swarm_id;
    const textToSend = composerText.trim();
    const authorToSend = composerAuthor;
    if (!targetSwarmId || targetSwarmId !== selectedSwarmId || !textToSend) return;
    setBusyAction('post');
    try {
      const ch = selectedChannel === '*' ? 'main' : selectedChannel;
      const res = await api.postSwarmMessage(targetSwarmId, {
        author: authorToSend,
        channel: ch,
        text: textToSend,
      });
      draftBySwarmRef.current[targetSwarmId] = { text: '', author: authorToSend };
      if (selectedSwarmIdRef.current === targetSwarmId) {
        setComposerText('');
      }
      setDetail((prev) => {
        if (!prev || prev.swarm.swarm_id !== targetSwarmId) return prev;
        if (prev.messages.some((m) => m.seq === res.message.seq)) return prev;
        return { ...prev, messages: mergeMessagesBySeq(prev.messages, [res.message]) };
      });
      if (selectedSwarmIdRef.current === targetSwarmId) {
        window.setTimeout(() => {
          if (selectedSwarmIdRef.current !== targetSwarmId) return;
          const container = streamScrollRef.current;
          if (container) {
            container.scrollTo({ top: container.scrollHeight, behavior: 'smooth' });
          }
        }, 45);
      }
    } catch (err) {
      onToast(err instanceof Error ? err.message : '发送黑板指令失败', 'crit');
    } finally {
      setBusyAction(null);
    }
  };

  const handleCreateSwarm = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newTitle.trim() || !newProject.trim()) return;
    setBusyAction('create_swarm');
    try {
      const created = await api.createSwarm({
        title: newTitle.trim(),
        project: newProject.trim(),
        repo_root: newRepoRoot.trim(),
        home_node: newHomeNode,
        merge_policy: newMergePolicy,
        model_routing: newModelRouting,
      });
      setCreateOpen(false);
      setNewTitle('');
      detailReqGenRef.current += 1;
      selectedSwarmIdRef.current = created.swarm.swarm_id;
      setDetail(created);
      setSelectedSwarmId(created.swarm.swarm_id);
      await loadSwarmList(true);
      onSwarmChanged?.();
      onToast(`已创建 Swarm ${created.swarm.swarm_id}`, 'ok');
    } catch (err) {
      onToast(err instanceof Error ? err.message : '创建 Swarm 失败', 'crit');
    } finally {
      setBusyAction(null);
    }
  };

  const handleAddChannel = async () => {
    const targetSwarmId = detail?.swarm.swarm_id;
    if (!targetSwarmId || targetSwarmId !== selectedSwarmId || !newChannelName.trim()) return;
    try {
      const res = await api.swarmChannelOp(targetSwarmId, {
        op: 'create',
        channel: newChannelName.trim().toLowerCase(),
      });
      setDetail((prev) =>
        prev && prev.swarm.swarm_id === targetSwarmId ? { ...prev, channels: res.channels } : prev
      );
      setNewChannelName('');
      onToast('已创建频道', 'ok');
    } catch (err) {
      onToast(err instanceof Error ? err.message : '创建频道失败', 'crit');
    }
  };

  const handleAddWorker = async (e: React.FormEvent) => {
    e.preventDefault();
    const targetSwarmId = detail?.swarm.swarm_id;
    if (!targetSwarmId || targetSwarmId !== selectedSwarmId || !wName.trim()) return;
    setBusyAction('add_worker');
    try {
      const owned = wOwnedPaths
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean);
      const resources = wResources
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean);
      await api.addSwarmMember(targetSwarmId, {
        name: wName.trim().toLowerCase(),
        node_id: wNode,
        role: wRole,
        driver: wDriver,
        provider_model: wModel.trim(),
        reasoning_effort: wEffort || undefined,
        workspace_mode:
          wRole === 'verifier' || wRole === 'visual-verifier' || wRole === 'researcher'
            ? 'inherit'
            : wWorkspace,
        owned_paths: owned,
        resources,
        channels: wChannel && wChannel !== 'main' ? [wChannel] : [],
        brief: wBrief.trim(),
      });
      setAddWorkerOpen(false);
      setWName('');
      setWOwnedPaths('');
      setWResources('');
      setWBrief('');
      if (selectedSwarmIdRef.current === targetSwarmId) {
        await loadSwarmDetail(targetSwarmId);
      }
      onSwarmChanged?.();
      onToast(`成员 @${wName.trim().toLowerCase()} 已加入黑板`, 'ok');
    } catch (err) {
      onToast(err instanceof Error ? err.message : '添加 Worker 失败', 'crit');
    } finally {
      setBusyAction(null);
    }
  };

  const handleMemberAction = async (
    memberName: string,
    action:
      | 'wake'
      | 'stop'
      | 'kill'
      | 'switch_model'
      | 'refresh_diff'
      | 'approve_merge'
      | 'clear_block',
    extra?: { provider_model?: string; force?: boolean }
  ) => {
    const targetSwarmId = detail?.swarm.swarm_id;
    if (!targetSwarmId || targetSwarmId !== selectedSwarmId) return;
    if (action === 'approve_merge' && (loadingDetail || detailSyncing)) return;
    setBusyAction(action);
    try {
      await api.triggerSwarmMemberAction(targetSwarmId, memberName, {
        action,
        provider_model: extra?.provider_model,
        force: extra?.force,
      });
      if (selectedSwarmIdRef.current === targetSwarmId) {
        await loadSwarmDetail(targetSwarmId);
      }
      onSwarmChanged?.();
      const labels: Record<string, string> = {
        wake: `已发送门铃唤醒 @${memberName}`,
        stop: `已请求暂停 @${memberName}`,
        kill: `已退役 @${memberName} 并释放关联租约`,
        switch_model: `已将 @${memberName} 热切至 ${extra?.provider_model}`,
        refresh_diff: `已向节点下发 @${memberName} Diff 采集指令`,
        approve_merge: `已向主场节点下发 @${memberName} 切片合入任务`,
        clear_block: `已解除 @${memberName} 阻塞标记`,
      };
      onToast(labels[action] || '操作成功', 'ok');
    } catch (err) {
      onToast(err instanceof Error ? err.message : '成员控制指令失败', 'crit');
    } finally {
      setBusyAction(null);
    }
  };

  const handlePromoteToCoordinator = async (
    targetSwarmId: string,
    targetSwarmTitle: string,
    peerName: string,
    nodeId: string,
    agentKind: string,
    providerModel: string,
    force = false
  ) => {
    if (!targetSwarmId) return;
    if (!force && detail?.swarm.swarm_id === targetSwarmId && detail?.coordinator_presence?.is_online) {
      setPromoteConfirmTarget({
        swarmId: targetSwarmId,
        swarmTitle: targetSwarmTitle,
        peerName,
        nodeId,
        agentKind,
        providerModel,
      });
      return;
    }
    setBusyAction('takeover');
    try {
      const ak = (['antigravity', 'claude', 'codex', 'human', 'cli'].includes(agentKind)
        ? agentKind
        : 'codex') as 'antigravity' | 'claude' | 'codex' | 'human' | 'cli';
      const res = await api.takeoverSwarmCoordinator(targetSwarmId, {
        from_member: peerName,
        node_id: nodeId,
        agent_kind: ak,
        provider_model: providerModel,
        force,
        reason: 'web_promote_peer_to_coordinator',
      });
      setPromoteConfirmTarget(null);
      const notifyPrompt = `你在工作群 ${targetSwarmId}（${targetSwarmTitle}）中的对等席位 @${peerName} 已被看板移交升格为新总控 @coordinator（epoch #${res.coordinator_epoch}）；若你尚未在 swarm_wait 中自动换绑，请调用 matrix-swarm(action="join", swarm_id="${targetSwarmId}", name="claim:${peerName}:${res.coordinator_epoch}") 同步认领该代际总控身份并继续统筹。`;
      setPromotedHandoverHint({
        swarmId: targetSwarmId,
        peerName,
        epoch: res.coordinator_epoch,
        prompt: notifyPrompt,
      });
      if (selectedSwarmIdRef.current === targetSwarmId) {
        await loadSwarmDetail(targetSwarmId);
      }
      onSwarmChanged?.();
      onToast(
        `已将 @${peerName} 升格为总控 @coordinator (EPOCH #${res.coordinator_epoch})`,
        'ok'
      );
    } catch (err) {
      const msg = err instanceof Error ? err.message : '移交总控失败';
      const errCode = err instanceof ApiError ? err.code : undefined;
      if (!force && (errCode === 'COORDINATOR_STILL_ACTIVE' || msg.includes('COORDINATOR_STILL_ACTIVE'))) {
        setPromoteConfirmTarget({
          swarmId: targetSwarmId,
          swarmTitle: targetSwarmTitle,
          peerName,
          nodeId,
          agentKind,
          providerModel,
        });
      } else {
        onToast(msg, 'crit');
      }
    } finally {
      setBusyAction(null);
    }
  };

  const handleCopy = (key: string, text: string) => {
    void navigator.clipboard.writeText(text);
    setCopiedKey(key);
    window.setTimeout(() => setCopiedKey((c) => (c === key ? null : c)), 1800);
  };

  const activeSwarm = detail?.swarm || null;
  const selectableNodes = nodes.length > 0 ? nodes.map((n) => n.id) : ['local'];
  const hubOrigin =
    typeof window !== 'undefined' && window.location.origin
      ? window.location.origin
      : 'http://127.0.0.1:18770';

  return (
    <div className="space-y-3">
      {/* Top Action Strip */}
      <div
        className="px-3.5 py-2.5 rounded-[4px] border flex flex-wrap items-center justify-between gap-2"
        style={{
          backgroundColor: 'var(--mx-surface)',
          borderColor: 'var(--mx-border-default)',
        }}
      >
        <div className="flex items-center gap-2.5">
          <Layers size={15} style={{ color: 'var(--mx-accent-text)' }} />
          <span
            className="mx-mono text-[13px] font-semibold"
            style={{ color: 'var(--mx-text-primary)' }}
          >
            MATRIX SWARM
          </span>
          <span
            className="text-[12px] hidden sm:inline"
            style={{ color: 'var(--mx-text-secondary)' }}
          >
            跨会话 / 异构模型 (Gemini · Claude · Codex) 共享黑板与 Worktree 协同驾驶舱
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <SwarmViewModeToggle mode={viewMode} onChange={setViewMode} />
          {activeSwarm && (
            <button
              type="button"
              onClick={() => setJoinModalOpen(true)}
              className="h-7 px-2.5 rounded-[4px] border mx-mono text-[11px] inline-flex items-center gap-1.5 hover:opacity-95"
              style={{
                backgroundColor: 'var(--mx-surface-raised)',
                borderColor: 'var(--mx-accent)',
                color: 'var(--mx-accent-text)',
              }}
              title="生成一键口令，让另一个正在讨论的新会话接入当前工作群"
            >
              <Link2 size={12} />
              <span>外部会话接入工作群</span>
            </button>
          )}
          {onOpenQuotas && (
            <button
              type="button"
              onClick={onOpenQuotas}
              className="h-7 px-2.5 rounded-[4px] border mx-mono text-[11px] inline-flex items-center gap-1.5 hover:opacity-90"
              style={{
                backgroundColor: 'var(--mx-surface-inset)',
                borderColor: 'var(--mx-border-default)',
                color: 'var(--mx-text-secondary)',
              }}
            >
              <Gauge size={12} />
              <span>AI 额度台</span>
            </button>
          )}
          <button
            type="button"
            onClick={() => setMcpGuideOpen(true)}
            className="h-7 px-2.5 rounded-[4px] border mx-mono text-[11px] inline-flex items-center gap-1.5 hover:opacity-90"
            style={{
              backgroundColor: 'var(--mx-surface-inset)',
              borderColor: 'var(--mx-border-default)',
              color: 'var(--mx-text-secondary)',
            }}
          >
            <Terminal size={12} />
            <span>MCP 配置</span>
          </button>
          <button
            type="button"
            onClick={() => setCreateOpen(true)}
            className="h-7 px-2.5 rounded-[4px] border mx-mono text-[11px] font-medium inline-flex items-center gap-1.5 hover:opacity-95"
            style={{
              backgroundColor: 'var(--mx-accent-tint)',
              borderColor: 'var(--mx-accent)',
              color: 'var(--mx-accent-text)',
            }}
          >
            <Plus size={12} />
            <span>新建工作群</span>
          </button>
        </div>
      </div>

      {/* Interactive Collapsible Directed Collaboration Topology Graph */}
      {detail && detail.swarm.swarm_id === selectedSwarmId && detail.members.length > 0 && (
        <SwarmTopologyGraph
          key={detail.swarm.swarm_id}
          detail={detail}
          enrichedMessages={enrichedMessages}
          quotaByNodeProv={quotaByNodeProv}
          selectedMemberFilter={memberFilter}
          pairFilter={pairFilter}
          onSelectMemberFilter={(m) => {
            setMemberFilter(m);
            if (m) {
              setPairFilter(null);
              if (viewMode === 'kanban') setViewMode('cockpit');
            }
          }}
          onSelectPairFilter={(pair) => {
            setPairFilter(pair);
            if (pair) {
              setMemberFilter('');
              if (viewMode === 'kanban') setViewMode('cockpit');
            }
          }}
          onInspectMember={(m) => setDrawerMemberName(m)}
          onJumpSeq={(seq) => jumpToSeq(seq)}
          defaultExpanded={true}
        />
      )}

      {/* Compact Active Workgroup Quick-Switcher Bar when in Full-Width Timeline or Kanban Mode */}
      {viewMode !== 'cockpit' && (
        <div
          className="px-3 py-2 rounded-[4px] border flex flex-wrap items-center justify-between gap-2"
          style={{
            backgroundColor: 'var(--mx-surface)',
            borderColor: 'var(--mx-border-default)',
          }}
        >
          <div className="flex flex-wrap items-center gap-2 min-w-0 flex-1">
            <span
              className="mx-mono text-[10.5px] uppercase tracking-wider shrink-0"
              style={{ color: 'var(--mx-text-tertiary)' }}
            >
              当前工作群:
            </span>
            <select
              value={selectedSwarmId || ''}
              onChange={(e) => {
                const nextId = e.target.value;
                if (nextId) {
                  setPendingJump((curr) => (curr?.swarmId === nextId ? curr : null));
                  setSelectedSwarmId(nextId);
                  history.replaceState(null, '', `#swarm=${encodeURIComponent(nextId)}`);
                }
              }}
              className="h-7 px-2 rounded-[4px] border mx-mono text-[11.5px] max-w-full sm:max-w-[460px]"
              style={{
                backgroundColor: 'var(--mx-surface-inset)',
                borderColor: 'var(--mx-border-default)',
                color: 'var(--mx-text-primary)',
              }}
            >
              {swarms.map((s) => (
                <option key={s.swarm_id} value={s.swarm_id}>
                  {s.title} (#{s.head_seq} · {s.project} ·{' '}
                  {s.status === 'archived'
                    ? '已归档'
                    : s.status === 'completed'
                    ? '已结项'
                    : '活跃'}
                  )
                </option>
              ))}
            </select>
            {activeSwarm && (
              <span className="mx-mono text-[10.5px] truncate" style={{ color: 'var(--mx-text-tertiary)' }}>
                {activeSwarm.swarm_id} · {activeSwarm.home_node} · #{activeSwarm.head_seq} 楼
              </span>
            )}
          </div>
          {selectedSwarmId && (
            <button
              type="button"
              onClick={() => void loadSwarmDetail(selectedSwarmId)}
              className="h-7 px-2 rounded-[4px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90 shrink-0"
              style={{
                backgroundColor: 'var(--mx-surface-inset)',
                borderColor: 'var(--mx-border-default)',
                color: 'var(--mx-text-secondary)',
              }}
            >
              <RefreshCw size={11} />
              <span>刷新</span>
            </button>
          )}
        </div>
      )}

      {viewMode !== 'cockpit' && (!detail || detail.swarm.swarm_id !== selectedSwarmId) ? (
        <div
          className="p-10 rounded-[4px] border text-center mx-mono text-[12px]"
          style={{
            backgroundColor: 'var(--mx-surface)',
            borderColor: 'var(--mx-border-default)',
            color: 'var(--mx-text-tertiary)',
          }}
        >
          {loadingDetail
            ? '正在加载工作群详情...'
            : '当前工作群详情未就绪，请点击右上角「刷新」重试或在上方切换其他工作群'}
        </div>
      ) : viewMode === 'timeline' && detail ? (
        <SwarmSwimlaneTimeline
          key={detail.swarm.swarm_id}
          detail={detail}
          enrichedMessages={enrichedMessages}
          phases={phases}
          hideStallNoise={hideStallNoise}
          memberFilter={memberFilter}
          pairFilter={pairFilter}
          onSelectMemberFilter={(m) => {
            setMemberFilter(m);
            if (m) setPairFilter(null);
          }}
          onClearMemberFilter={() => setMemberFilter('')}
          onClearPairFilter={() => setPairFilter(null)}
          onToggleHideStallNoise={() => setHideStallNoise((v) => !v)}
          onJumpToPostInCockpit={(seq) => jumpToSeq(seq)}
          onInspectMember={(m) => setDrawerMemberName(m)}
        />
      ) : viewMode === 'kanban' && detail ? (
        <SwarmVisualKanban
          detail={detail}
          quotaByNodeProv={quotaByNodeProv}
          onInspectMember={(m) => setDrawerMemberName(m)}
          onMemberAction={(m, act, extra) => void handleMemberAction(m, act, extra)}
          onJumpToPostInStream={(seq) => jumpToSeq(seq)}
          onMentionInStream={(m) => insertMention(m)}
          onOpenJoinModal={() => setJoinModalOpen(true)}
          onOpenAddWorker={() => {
            setWNode('auto');
            setAddWorkerOpen(true);
          }}
          busyPromote={busyAction !== null || loadingDetail}
          onToast={onToast}
          onPromoteToCoordinator={(m) =>
            void handlePromoteToCoordinator(
              m.swarm_id,
              detail.swarm.title,
              m.name,
              m.node_id,
              m.agent_kind,
              m.provider_model,
              false
            )
          }
        />
      ) : (
      /* Three-Pane Cockpit */
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-3 items-start">
        {/* Left Column: Swarms & Channels (3 cols) */}
        <div className="lg:col-span-3 space-y-3">
          <div
            className="rounded-[4px] border overflow-hidden"
            style={{
              backgroundColor: 'var(--mx-surface)',
              borderColor: 'var(--mx-border-default)',
            }}
          >
            <div
              className="px-3 py-2 border-b flex items-center justify-between"
              style={{ borderColor: 'var(--mx-border-subtle)' }}
            >
              <span
                className="mx-mono text-[11px] uppercase tracking-wider"
                style={{ color: 'var(--mx-text-tertiary)' }}
              >
                Swarms ({swarms.length})
              </span>
              <div className="flex items-center gap-1 mx-mono text-[11px]">
                <button
                  type="button"
                  onClick={() => setListFilter('active')}
                  className="px-1.5 py-0.5 rounded-[2px]"
                  style={{
                    backgroundColor:
                      listFilter === 'active' ? 'var(--mx-accent-tint)' : 'transparent',
                    color:
                      listFilter === 'active' ? 'var(--mx-accent-text)' : 'var(--mx-text-tertiary)',
                  }}
                >
                  活跃
                </button>
                <button
                  type="button"
                  onClick={() => setListFilter('all')}
                  className="px-1.5 py-0.5 rounded-[2px]"
                  style={{
                    backgroundColor:
                      listFilter === 'all' ? 'var(--mx-accent-tint)' : 'transparent',
                    color:
                      listFilter === 'all' ? 'var(--mx-accent-text)' : 'var(--mx-text-tertiary)',
                  }}
                >
                  全部
                </button>
              </div>
            </div>

            <div
              className="p-2 border-b"
              style={{ borderColor: 'var(--mx-border-subtle)' }}
            >
              <div className="relative">
                <Search
                  size={11}
                  className="absolute left-2 top-1/2 -translate-y-1/2"
                  style={{ color: 'var(--mx-text-tertiary)' }}
                />
                <input
                  type="text"
                  value={swarmSearch}
                  onChange={(e) => setSwarmSearch(e.target.value)}
                  placeholder="筛选工作群 / 项目名..."
                  className="w-full h-6 pl-6 pr-2 rounded-[3px] border text-[11px] focus:outline-none"
                  style={{
                    backgroundColor: 'var(--mx-surface-inset)',
                    borderColor: 'var(--mx-border-default)',
                    color: 'var(--mx-text-primary)',
                  }}
                />
              </div>
            </div>

            <div className="max-h-[320px] overflow-y-auto divide-y" style={{ borderColor: 'var(--mx-border-subtle)' }}>
              {loadingList ? (
                <div className="p-4 text-center mx-mono text-[11px]" style={{ color: 'var(--mx-text-tertiary)' }}>
                  加载中...
                </div>
              ) : filteredSwarms.length === 0 ? (
                <div className="p-5 text-center space-y-2">
                  <div className="mx-mono text-[11.5px]" style={{ color: 'var(--mx-text-secondary)' }}>
                    暂无匹配工作群
                  </div>
                  <div className="text-[11px]" style={{ color: 'var(--mx-text-tertiary)' }}>
                    点击右上角「新建工作群」或在 AGY / Claude / Codex 中调用 swarm(action=&quot;init&quot;)
                  </div>
                </div>
              ) : (
                filteredSwarms.map((s) => {
                  const selected = s.swarm_id === selectedSwarmId;
                  return (
                    <button
                      key={s.swarm_id}
                      type="button"
                      onClick={() => {
                        setPendingJump((curr) => (curr?.swarmId === s.swarm_id ? curr : null));
                        setSelectedSwarmId(s.swarm_id);
                        history.replaceState(null, '', `#swarm=${encodeURIComponent(s.swarm_id)}`);
                      }}
                      className="w-full text-left px-3 py-2.5 transition-colors hover:opacity-95"
                      style={{
                        backgroundColor: selected ? 'var(--mx-surface-raised)' : 'transparent',
                        borderLeft: selected
                          ? '2px solid var(--mx-accent)'
                          : '2px solid transparent',
                      }}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span
                          className="text-[12.5px] font-medium truncate"
                          style={{ color: 'var(--mx-text-primary)' }}
                        >
                          {s.title}
                        </span>
                        <span
                          className="mx-mono text-[10px] px-1.5 py-[1px] rounded-[2px] shrink-0"
                          style={{
                            backgroundColor:
                              s.status === 'active'
                                ? 'var(--mx-ok-tint)'
                                : 'var(--mx-surface-inset)',
                            color:
                              s.status === 'active'
                                ? 'var(--mx-ok-text)'
                                : 'var(--mx-text-tertiary)',
                          }}
                        >
                          #{s.head_seq}
                        </span>
                      </div>
                      <div
                        className="mt-1 flex items-center justify-between mx-mono text-[10.5px]"
                        style={{ color: 'var(--mx-text-tertiary)' }}
                      >
                        <span className="truncate">
                          {s.project} · {s.home_node}
                        </span>
                        <span className="shrink-0">
                          {s.blocked_count && s.status === 'active' ? (
                            <span style={{ color: 'var(--mx-warn-text)' }}>!{s.blocked_count} 阻塞</span>
                          ) : s.status === 'archived' ? (
                            <span>已归档 · {s.member_count ?? 1} 成员</span>
                          ) : s.status === 'completed' ? (
                            <span>已结项 · {s.member_count ?? 1} 成员</span>
                          ) : (
                            <span>{s.member_count ?? 1} 成员</span>
                          )}
                        </span>
                      </div>
                    </button>
                  );
                })
              )}
            </div>
          </div>

          {/* Channels Box */}
          {detail && (
            <div
              className="rounded-[4px] border overflow-hidden"
              style={{
                backgroundColor: 'var(--mx-surface)',
                borderColor: 'var(--mx-border-default)',
              }}
            >
              <div
                className="px-3 py-2 border-b mx-mono text-[11px] uppercase tracking-wider"
                style={{
                  borderColor: 'var(--mx-border-subtle)',
                  color: 'var(--mx-text-tertiary)',
                }}
              >
                Channels
              </div>
              <div className="p-2 space-y-1">
                <button
                  type="button"
                  onClick={() => setSelectedChannel('*')}
                  className="w-full px-2.5 py-1.5 rounded-[3px] mx-mono text-[11.5px] flex items-center justify-between"
                  style={{
                    backgroundColor:
                      selectedChannel === '*' ? 'var(--mx-accent-tint)' : 'transparent',
                    color:
                      selectedChannel === '*' ? 'var(--mx-accent-text)' : 'var(--mx-text-secondary)',
                  }}
                >
                  <span>* 全部频道视图</span>
                  <span>{detail.messages.length}</span>
                </button>
                {detail.channels.map((ch: SwarmChannel) => (
                  <button
                    key={ch.channel}
                    type="button"
                    onClick={() => setSelectedChannel(ch.channel)}
                    className="w-full px-2.5 py-1.5 rounded-[3px] mx-mono text-[11.5px] flex items-center justify-between"
                    style={{
                      backgroundColor:
                        selectedChannel === ch.channel ? 'var(--mx-accent-tint)' : 'transparent',
                      color:
                        selectedChannel === ch.channel
                          ? 'var(--mx-accent-text)'
                          : 'var(--mx-text-secondary)',
                    }}
                  >
                    <span className="inline-flex items-center gap-1 truncate">
                      <Hash size={11} />
                      <span>{ch.channel}</span>
                      {ch.archived && <span className="text-[9.5px] opacity-60">(archived)</span>}
                    </span>
                  </button>
                ))}

                <div className="pt-1.5 flex items-center gap-1">
                  <input
                    type="text"
                    value={newChannelName}
                    onChange={(e) => setNewChannelName(e.target.value)}
                    placeholder="新建子频道 (如 backend)"
                    className="flex-1 h-7 px-2 rounded-[3px] border mx-mono text-[11px] focus:outline-none"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  />
                  <button
                    type="button"
                    onClick={() => void handleAddChannel()}
                    className="h-7 px-2 rounded-[3px] border mx-mono text-[11px]"
                    style={{
                      backgroundColor: 'var(--mx-surface-raised)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  >
                    +
                  </button>
                </div>
              </div>
            </div>
          )}
        </div>

        {/* Center Column: #seq Live Shared Message Board (5 cols) */}
        <div
          className="lg:col-span-5 rounded-[4px] border flex flex-col min-h-[720px]"
          style={{
            backgroundColor: 'var(--mx-surface)',
            borderColor: 'var(--mx-border-default)',
          }}
        >
          {!activeSwarm ? (
            <div
              className="flex-1 flex items-center justify-center p-6 text-center mx-mono text-[12px]"
              style={{ color: 'var(--mx-text-tertiary)' }}
            >
              {loadingDetail ? '加载黑板数据...' : '在左侧选择或新建一个 Swarm 开始多模型协作'}
            </div>
          ) : (
            <>
              {/* Board Header */}
              <div
                className="px-3.5 py-2.5 border-b flex flex-wrap items-center justify-between gap-2"
                style={{ borderColor: 'var(--mx-border-subtle)' }}
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span
                      className="text-[13.5px] font-semibold truncate"
                      style={{ color: 'var(--mx-text-primary)' }}
                    >
                      {activeSwarm.title}
                    </span>
                    <span
                      className="mx-mono text-[10px] px-1.5 py-[1px] rounded-[2px]"
                      style={{
                        backgroundColor: 'var(--mx-surface-inset)',
                        color: 'var(--mx-accent-text)',
                      }}
                    >
                      {activeSwarm.model_routing}
                    </span>
                  </div>
                  <div
                    className="mx-mono text-[10.5px] truncate"
                    style={{ color: 'var(--mx-text-tertiary)' }}
                  >
                    {activeSwarm.swarm_id} · {activeSwarm.repo_root || activeSwarm.project} · 合入:{' '}
                    {activeSwarm.merge_policy}
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-1.5">
                  <IdeOpenMenu
                    target={resolveSwarmRepoTarget(activeSwarm)}
                    compact
                    onToast={onToast}
                    align="right"
                  />
                  <button
                    type="button"
                    onClick={() => void loadSwarmDetail(activeSwarm.swarm_id)}
                    className="p-1.5 rounded-[4px] border hover:opacity-90"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-secondary)',
                    }}
                    title="刷新黑板"
                  >
                    <RefreshCw size={12} />
                  </button>
                  {activeSwarm.status === 'active' && (
                    <button
                      type="button"
                      onClick={() => {
                        const closingSwarmId = activeSwarm.swarm_id;
                        void api
                          .updateSwarm(closingSwarmId, { status: 'completed' })
                          .then((res) => {
                            setSwarms((prev) =>
                              prev.map((s) =>
                                s.swarm_id === closingSwarmId
                                  ? { ...s, ...res.swarm, status: 'completed', blocked_count: 0 }
                                  : s
                              )
                            );
                            if (selectedSwarmIdRef.current === closingSwarmId) {
                              return loadSwarmDetail(closingSwarmId);
                            }
                            return undefined;
                          });
                      }}
                      className="h-7 px-2 rounded-[4px] border mx-mono text-[10.5px] hover:opacity-90"
                      style={{
                        backgroundColor: 'var(--mx-surface-inset)',
                        borderColor: 'var(--mx-border-default)',
                        color: 'var(--mx-text-secondary)',
                      }}
                    >
                      结项释放锁
                    </button>
                  )}
                </div>
              </div>

              {/* Pinned 3-Second Executive Situation Card & Phase Scrubber */}
              {detail && executiveSummary && (
                <SwarmExecutiveBanner
                  detail={detail}
                  summary={executiveSummary}
                  activePhaseIndex={activePhaseIndex}
                  onSelectPhase={handleSelectPhase}
                  onJumpSeq={jumpToSeq}
                  onJumpLatestStage={handleJumpLatestStage}
                />
              )}

              {/* Multi-Filter & Search Toolbar */}
              <SwarmFilterToolbar
                searchQuery={boardSearch}
                onSearchChange={setBoardSearch}
                tagFilter={tagFilter}
                onTagFilterChange={setTagFilter}
                memberFilter={memberFilter}
                onMemberFilterChange={(m) => {
                  setMemberFilter(m);
                  if (m) setPairFilter(null);
                }}
                hideStallNoise={hideStallNoise}
                onToggleHideStallNoise={() => setHideStallNoise((v) => !v)}
                hiddenStallCount={hiddenStallCount}
                members={detail?.members || []}
                totalCount={channelTotalCount}
                shownCount={visibleEnrichedMessages.length}
              />

              {/* #seq Readable Stream (guaranteed >=360px reading height even on 1024px / crowded headers) */}
              <div
                ref={streamScrollRef}
                onWheel={() => {
                  userPinnedSeqRef.current = null;
                }}
                onTouchMove={() => {
                  userPinnedSeqRef.current = null;
                }}
                className="flex-1 min-h-[360px] max-h-[560px] overflow-y-auto p-3"
                style={{ backgroundColor: 'var(--mx-bg-canvas)' }}
              >
                {channelTotalCount === 0 && !pairFilter && !boardSearch && !memberFilter ? (
                  <div
                    className="p-8 text-center mx-mono text-[11.5px]"
                    style={{ color: 'var(--mx-text-tertiary)' }}
                  >
                    黑板尚无消息，添加 Worker 或在下方输入 @mention 派发任务
                  </div>
                ) : (
                  <SwarmReadableStreamList
                    blocks={streamBlocks}
                    highlightedSeq={highlightedSeq}
                    copiedKey={copiedKey}
                    pairFilter={pairFilter}
                    groupRounds={groupRounds}
                    onToggleGroupRounds={() => setGroupRounds((v) => !v)}
                    onClearPairFilter={() => setPairFilter(null)}
                    onJumpSeq={jumpToSeq}
                    onSelectMember={(m) => {
                      setMemberFilter((curr) => (curr === m ? '' : m));
                      setPairFilter(null);
                    }}
                    onQuoteReply={(author, seq) => insertMention(author, seq)}
                    onCopy={handleCopy}
                  />
                )}
              </div>

              {/* Human Steering Composer */}
              <div
                className="p-2.5 border-t space-y-2"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: 'var(--mx-border-subtle)',
                }}
              >
                <div className="flex items-start justify-between gap-1.5 mx-mono text-[10.5px]">
                  <div className="flex flex-wrap items-center gap-1 max-h-[46px] overflow-y-auto pr-1">
                    <span style={{ color: 'var(--mx-text-tertiary)' }}>门铃唤醒:</span>
                    {detail?.members
                      .filter((m) => m.state !== 'killed')
                      .map((m) => (
                        <button
                          key={m.name}
                          type="button"
                          onClick={() => insertMention(m.name)}
                          className="px-1.5 py-[1px] rounded-[2px] border hover:opacity-90"
                          style={{
                            backgroundColor: 'var(--mx-surface-inset)',
                            borderColor: 'var(--mx-border-subtle)',
                            color: 'var(--mx-text-secondary)',
                          }}
                        >
                          @{m.name}
                        </button>
                      ))}
                    <button
                      type="button"
                      onClick={() => insertMention('all')}
                      className="px-1.5 py-[1px] rounded-[2px] border hover:opacity-90"
                      style={{
                        backgroundColor: 'var(--mx-surface-inset)',
                        borderColor: 'var(--mx-border-subtle)',
                        color: 'var(--mx-warn-text)',
                      }}
                    >
                      @all
                    </button>
                  </div>

                  <select
                    value={composerAuthor}
                    onChange={(e) =>
                      setComposerAuthor(e.target.value as 'human' | 'coordinator')
                    }
                    className="h-6 px-1.5 rounded-[3px] border mx-mono text-[10.5px]"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-secondary)',
                    }}
                  >
                    <option value="human">身份: @human</option>
                    <option value="coordinator">身份: @coordinator</option>
                  </select>
                </div>

                <div className="flex items-end gap-2">
                  <textarea
                    ref={composerRef}
                    rows={2}
                    value={composerText}
                    onChange={(e) => setComposerText(e.target.value)}
                    onKeyDown={(e) => {
                      if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
                        e.preventDefault();
                        void handleSendMessage();
                      }
                    }}
                    placeholder={`在 #${
                      selectedChannel === '*' ? 'main' : selectedChannel
                    } 插话派活，如 "@verifier 补跑边界单测，参考 #3" (Ctrl+Enter 发送)`}
                    className="flex-1 p-2 rounded-[4px] border text-[12px] resize-none focus:outline-none"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  />
                  <button
                    type="button"
                    disabled={busyAction === 'post' || !composerText.trim()}
                    onClick={() => void handleSendMessage()}
                    className="h-9 px-3 rounded-[4px] border mx-mono text-[11.5px] font-medium inline-flex items-center gap-1.5 disabled:opacity-45"
                    style={{
                      backgroundColor: 'var(--mx-accent-solid)',
                      borderColor: 'var(--mx-accent-solid)',
                      color: 'var(--mx-on-accent)',
                    }}
                  >
                    <Send size={12} />
                    <span>发送</span>
                  </button>
                </div>
              </div>
            </>
          )}
        </div>

        {/* Right Column: Roster, Leases & Slice Controls (4 cols) */}
        <div className="lg:col-span-4 space-y-3">
          <div
            className="rounded-[4px] border overflow-hidden"
            style={{
              backgroundColor: 'var(--mx-surface)',
              borderColor: 'var(--mx-border-default)',
            }}
          >
            <div
              className="px-3.5 py-2.5 border-b flex items-center justify-between"
              style={{ borderColor: 'var(--mx-border-subtle)' }}
            >
              <span
                className="mx-mono text-[11px] uppercase tracking-wider"
                style={{ color: 'var(--mx-text-tertiary)' }}
              >
                Roster & Worktrees ({detail?.members.length ?? 0})
              </span>
              {activeSwarm && activeSwarm.status === 'active' && (
                <button
                  type="button"
                  onClick={() => {
                    setWNode('auto');
                    setAddWorkerOpen(true);
                  }}
                  className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90"
                  style={{
                    backgroundColor: 'var(--mx-surface-raised)',
                    borderColor: 'var(--mx-border-default)',
                    color: 'var(--mx-text-primary)',
                  }}
                >
                  <Plus size={11} />
                  <span>添加 Worker</span>
                </button>
              )}
            </div>

            <div className="max-h-[685px] overflow-y-auto p-2.5 space-y-2.5">
              {!detail ? (
                <div
                  className="p-6 text-center mx-mono text-[11.5px]"
                  style={{ color: 'var(--mx-text-tertiary)' }}
                >
                  未选择 Swarm
                </div>
              ) : (
                detail.members.map((m) => {
                  const fam = familyBadgeStyle(m.model_family);
                  const st = memberStateStyle(m, isCompletedSwarm);
                  const oosCount = m.out_of_scope_files?.length || 0;
                  const showWarnBorder = !isCompletedSwarm && Boolean(m.block_reason || oosCount > 0);
                  const canMutateMember = !isCompletedSwarm && m.state !== 'killed';
                  const isDimmedRetired = m.state === 'killed' && !isCompletedSwarm;
                  return (
                    <div
                      key={m.name}
                      className="p-3 rounded-[4px] border space-y-2"
                      style={{
                        backgroundColor: 'var(--mx-surface-raised)',
                        borderColor: showWarnBorder
                          ? 'var(--mx-warn)'
                          : 'var(--mx-border-subtle)',
                      }}
                    >
                      <div
                        className="space-y-2"
                        style={{ opacity: isDimmedRetired ? 0.65 : isCompletedSwarm && m.state === 'killed' ? 0.92 : 1 }}
                      >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5 min-w-0">
                          <button
                            type="button"
                            onClick={() => {
                              setMemberFilter((curr) => (curr === m.name ? '' : m.name));
                              setPairFilter(null);
                            }}
                            className="mx-mono text-[12.5px] font-semibold truncate hover:underline"
                            style={{ color: 'var(--mx-text-primary)' }}
                            title="点击按该成员筛选黑板消息"
                          >
                            @{m.name}
                          </button>
                          <span
                            className="mx-mono text-[9.5px] px-1.5 py-[0.5px] rounded-[2px] font-semibold shrink-0"
                            style={{ backgroundColor: fam.bg, color: fam.color }}
                          >
                            {fam.label}
                          </span>
                          <span
                            className="mx-mono text-[10px] px-1 py-[0.5px] rounded-[2px] shrink-0"
                            style={{
                              backgroundColor: 'var(--mx-surface-inset)',
                              color: 'var(--mx-text-tertiary)',
                            }}
                          >
                            {m.role}
                          </span>
                        </div>

                        <span
                          className="mx-mono text-[10px] px-1.5 py-[1px] rounded-[2px] inline-flex items-center gap-1 shrink-0"
                          style={{ backgroundColor: st.bg, color: st.color }}
                        >
                          <span
                            className={`w-1.5 h-1.5 rounded-full ${
                              st.pulse ? 'mx-live-dot' : ''
                            }`}
                            style={{ backgroundColor: st.color }}
                          />
                          {st.label}
                        </span>
                      </div>

                      <div
                        className="mx-mono text-[10.5px] flex flex-wrap items-center gap-x-3 gap-y-1"
                        style={{ color: 'var(--mx-text-secondary)' }}
                      >
                        <span className="inline-flex items-center gap-1">
                          <Cpu size={11} />
                          {m.node_id} · {m.driver}
                        </span>
                        <span className="truncate">{m.provider_model || m.agent_kind}</span>
                        <span title="成员已读进度 / 当前黑板最高楼层">
                          cursor #{m.last_seen_seq}/#{detail.swarm.head_seq}
                        </span>
                        {!isCompletedSwarm && m.name === 'coordinator' && detail.coordinator_presence && (
                          <span
                            className="mx-mono text-[9.5px] px-1.5 py-[0.5px] rounded-[2px] shrink-0"
                            style={{
                              backgroundColor:
                                detail.coordinator_presence.pending_attach ||
                                !detail.coordinator_presence.is_online
                                  ? 'var(--mx-warn-tint)'
                                  : 'var(--mx-ok-tint)',
                              color:
                                detail.coordinator_presence.pending_attach ||
                                !detail.coordinator_presence.is_online
                                  ? 'var(--mx-warn-text)'
                                  : 'var(--mx-ok-text)',
                            }}
                            title={
                              detail.coordinator_presence.listening
                                ? '总控正在长轮询实时监听门铃'
                                : detail.coordinator_presence.pending_attach
                                ? `已由看板移交 @${detail.coordinator_presence.pending_from || '新会话'}，等待该窗口首次响应接手`
                                : detail.coordinator_presence.is_online
                                ? '总控在岗活跃（10m 内有心跳）'
                                : '原总控已离线超过 10m，新会话进群将自动接管'
                            }
                          >
                            E{detail.coordinator_presence.epoch} ·{' '}
                            {detail.coordinator_presence.listening
                              ? '监听中'
                              : detail.coordinator_presence.pending_attach
                              ? '待接手'
                              : detail.coordinator_presence.is_online
                              ? '在岗'
                              : '已离线'}
                          </span>
                        )}
                      </div>

                      {(m.branch_name || m.owned_paths.length > 0 || m.lease_ids.length > 0) && (
                        <div
                          className="p-2 rounded-[3px] mx-mono text-[10.5px] space-y-1"
                          style={{
                            backgroundColor: 'var(--mx-surface-inset)',
                            color: 'var(--mx-text-tertiary)',
                          }}
                        >
                          {m.branch_name && (
                            <div className="flex items-center justify-between gap-2">
                              <span className="inline-flex items-center gap-1 truncate">
                                <GitBranch size={11} style={{ color: 'var(--mx-accent-text)' }} />
                                {m.branch_name}
                              </span>
                              {m.merged_commit ? (
                                <span style={{ color: 'var(--mx-ok-text)' }}>已合入</span>
                              ) : (
                                <span>
                                  <span style={{ color: 'var(--mx-ok-text)' }}>
                                    +{m.diff_stat?.insertions ?? 0}
                                  </span>{' '}
                                  <span style={{ color: 'var(--mx-crit-text)' }}>
                                    -{m.diff_stat?.deletions ?? 0}
                                  </span>
                                </span>
                              )}
                            </div>
                          )}
                          {m.owned_paths.length > 0 && (
                            <div className="truncate">
                              <Lock size={10} className="inline mr-1" />
                              切片: {m.owned_paths.join(', ')}
                            </div>
                          )}
                          {!isCompletedSwarm && m.lease_ids.length > 0 && (
                            <div className="truncate" style={{ color: 'var(--mx-accent-text)' }}>
                              GPU/资源租约: {m.lease_ids.length} 项绑定中
                            </div>
                          )}
                          {!isCompletedSwarm && oosCount > 0 && (
                            <div style={{ color: 'var(--mx-warn-text)' }}>
                              <AlertTriangle size={10} className="inline mr-1" />
                              越界修改 {oosCount} 个文件
                            </div>
                          )}
                        </div>
                      )}

                      {isCompletedSwarm && m.block_reason && (
                        <div
                          className="mx-mono text-[10px] truncate"
                          style={{ color: 'var(--mx-text-tertiary)' }}
                          title={`结项前历史状态记录: ${m.block_reason}`}
                        >
                          结项前历史记录: {m.block_reason}
                        </div>
                      )}
                      </div>

                      {/* Control Actions (kept at full opacity 1.0 so interactive IDE / Diff buttons meet WCAG AA) */}
                      <div className="pt-0.5 flex flex-wrap items-center justify-between gap-1.5">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <button
                            type="button"
                            onClick={() => setDrawerMemberName(m.name)}
                            className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90"
                            style={{
                              backgroundColor: 'var(--mx-surface)',
                              borderColor: 'var(--mx-border-default)',
                              color: 'var(--mx-text-primary)',
                            }}
                          >
                            <FileCode size={11} />
                            <span>
                              审阅 Diff / 日志
                              {m.diff_stat?.files_count ? ` (${m.diff_stat.files_count})` : ''}
                            </span>
                          </button>
                          <IdeOpenMenu
                            target={resolveMemberWorkspaceTarget(m, activeSwarm)}
                            compact
                            onToast={onToast}
                            align="right"
                          />
                        </div>

                        {canMutateMember && m.name !== 'coordinator' && (
                          <div className="flex items-center gap-1">
                            {m.driver === 'attach' && detail.swarm.status === 'active' && (
                              <button
                                type="button"
                                disabled={busyAction !== null || loadingDetail}
                                onClick={() =>
                                  void handlePromoteToCoordinator(
                                    m.swarm_id,
                                    detail.swarm.title,
                                    m.name,
                                    m.node_id,
                                    m.agent_kind,
                                    m.provider_model,
                                    false
                                  )
                                }
                                className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90 disabled:opacity-50 disabled:cursor-not-allowed"
                                style={{
                                  backgroundColor: 'var(--mx-accent-tint)',
                                  borderColor: 'var(--mx-accent)',
                                  color: 'var(--mx-accent-text)',
                                }}
                                title="将该外部交互会话平滑升格为新总控 (@coordinator)，递增 epoch 防双总控脑裂"
                              >
                                <span>设为总控</span>
                              </button>
                            )}
                            {m.has_diff && !m.merged_commit && (
                              <button
                                type="button"
                                disabled={busyAction !== null}
                                onClick={() => setDrawerMemberName(m.name)}
                                className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1"
                                style={{
                                  backgroundColor: 'var(--mx-ok-tint)',
                                  borderColor: 'var(--mx-ok)',
                                  color: 'var(--mx-ok-text)',
                                }}
                                title="审阅并合入主分支"
                              >
                                <GitMerge size={11} />
                                <span>合入</span>
                              </button>
                            )}
                            <button
                              type="button"
                              disabled={busyAction !== null}
                              onClick={() => void handleMemberAction(m.name, 'wake')}
                              className="p-1 rounded-[3px] border hover:opacity-90"
                              style={{
                                backgroundColor: 'var(--mx-surface)',
                                borderColor: 'var(--mx-border-default)',
                                color: 'var(--mx-ok-text)',
                              }}
                              title="发送 @mention 门铃唤醒"
                            >
                              <Play size={11} />
                            </button>
                            <button
                              type="button"
                              disabled={busyAction !== null}
                              onClick={() => void handleMemberAction(m.name, 'stop')}
                              className="p-1 rounded-[3px] border hover:opacity-90"
                              style={{
                                backgroundColor: 'var(--mx-surface)',
                                borderColor: 'var(--mx-border-default)',
                                color: 'var(--mx-warn-text)',
                              }}
                              title="暂停当前运行回合"
                            >
                              <Square size={11} />
                            </button>
                            <button
                              type="button"
                              disabled={busyAction !== null}
                              onClick={() =>
                                void handleMemberAction(m.name, 'kill', { force: true })
                              }
                              className="p-1 rounded-[3px] border hover:opacity-90"
                              style={{
                                backgroundColor: 'var(--mx-surface)',
                                borderColor: 'var(--mx-border-default)',
                                color: 'var(--mx-crit-text)',
                              }}
                              title="退役成员并释放锁"
                            >
                              <Trash2 size={11} />
                            </button>
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          </div>
        </div>
      </div>
      )}

      {/* External Session Workgroup Join Modal */}
      <WorkgroupJoinModal
        open={joinModalOpen}
        swarm={activeSwarm}
        coordinatorPresence={detail?.coordinator_presence}
        onClose={() => setJoinModalOpen(false)}
        copiedKey={copiedKey}
        onCopy={handleCopy}
      />

      {/* Promote Peer to Coordinator Confirmation Modal (when current coordinator is still online) */}
      {promoteConfirmTarget && detail?.coordinator_presence && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-4"
          style={{ backgroundColor: 'var(--mx-scrim)' }}
          onClick={() => setPromoteConfirmTarget(null)}
        >
          <div
            className="w-full max-w-md rounded-[6px] border p-4 space-y-3"
            style={{
              backgroundColor: 'var(--mx-surface)',
              borderColor: 'var(--mx-warn)',
            }}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between">
              <span className="mx-mono text-[13px] font-semibold" style={{ color: 'var(--mx-warn-text)' }}>
                确认强制移交总控席位 (@coordinator)？
              </span>
              <button type="button" onClick={() => setPromoteConfirmTarget(null)} style={{ color: 'var(--mx-text-tertiary)' }}>
                <X size={15} />
              </button>
            </div>
            <div className="text-[12px] space-y-1.5" style={{ color: 'var(--mx-text-secondary)' }}>
              <p>
                目标工作群：<strong className="mx-mono">{promoteConfirmTarget.swarmTitle}</strong>（<code className="mx-mono">{promoteConfirmTarget.swarmId}</code>）
              </p>
              <p>
                当前总控 <strong className="mx-mono">@coordinator</strong>（节点{' '}
                <code className="mx-mono">{detail.coordinator_presence.node_id}/{detail.coordinator_presence.agent_kind}</code> ·{' '}
                <code className="mx-mono">EPOCH #{detail.coordinator_presence.epoch}</code>）仍处于
                {detail.coordinator_presence.listening ? '长轮询监听中' : '在线活跃状态'}。
              </p>
              <p>
                将 <strong className="mx-mono">@{promoteConfirmTarget.peerName}</strong> 强制升格为新总控后，总控代际将递增至{' '}
                <code className="mx-mono">EPOCH #{detail.coordinator_presence.epoch + 1}</code>，原总控会话将被防脑裂护栏自动退位。
              </p>
            </div>
            <div className="flex items-center justify-end gap-2 pt-1">
              <button
                type="button"
                onClick={() => setPromoteConfirmTarget(null)}
                className="h-8 px-3 rounded-[4px] border mx-mono text-[11.5px]"
                style={{
                  backgroundColor: 'var(--mx-surface-inset)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-secondary)',
                }}
              >
                取消
              </button>
              <button
                type="button"
                disabled={busyAction === 'takeover'}
                onClick={() =>
                  void handlePromoteToCoordinator(
                    promoteConfirmTarget.swarmId,
                    promoteConfirmTarget.swarmTitle,
                    promoteConfirmTarget.peerName,
                    promoteConfirmTarget.nodeId,
                    promoteConfirmTarget.agentKind,
                    promoteConfirmTarget.providerModel,
                    true
                  )
                }
                className="h-8 px-3.5 rounded-[4px] border mx-mono text-[11.5px] font-medium disabled:opacity-50"
                style={{
                  backgroundColor: 'var(--mx-warn-tint)',
                  borderColor: 'var(--mx-warn)',
                  color: 'var(--mx-warn-text)',
                }}
              >
                确认强制移交总控
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Post-Promotion Rebind Prompt Modal */}
      {promotedHandoverHint && promotedHandoverHint.swarmId === selectedSwarmId && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-4"
          style={{ backgroundColor: 'var(--mx-scrim)' }}
          onClick={() => setPromotedHandoverHint(null)}
        >
          <div
            className="w-full max-w-lg rounded-[6px] border p-4 space-y-3"
            style={{
              backgroundColor: 'var(--mx-surface)',
              borderColor: 'var(--mx-accent)',
            }}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between">
              <span className="mx-mono text-[13px] font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
                总控移交已生效 (EPOCH #{promotedHandoverHint.epoch}) · 通知目标会话换绑
              </span>
              <button type="button" onClick={() => setPromotedHandoverHint(null)} style={{ color: 'var(--mx-text-tertiary)' }}>
                <X size={15} />
              </button>
            </div>
            <div className="text-[11.5px]" style={{ color: 'var(--mx-text-secondary)' }}>
              若 <code className="mx-mono">@{promotedHandoverHint.peerName}</code> 正在后台{' '}
              <code className="mx-mono">swarm_wait</code> 挂起，中枢已自动唤醒其换绑为{' '}
              <code className="mx-mono">@coordinator</code>；若该窗口当前处于等待你输入状态，可复制下方口令粘贴过去立即生效：
            </div>
            <div
              className="p-2.5 rounded-[4px] border mx-mono text-[11px] flex items-start justify-between gap-2"
              style={{
                backgroundColor: 'var(--mx-terminal)',
                borderColor: 'var(--mx-border-default)',
                color: '#2DD4E6',
              }}
            >
              <code className="whitespace-pre-wrap break-all leading-[1.45]">{promotedHandoverHint.prompt}</code>
              <button
                type="button"
                onClick={() => handleCopy('promoted-rebind', promotedHandoverHint.prompt)}
                className="px-2 py-1 rounded border inline-flex items-center gap-1 hover:opacity-85 shrink-0 text-[10.5px]"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: 'var(--mx-border-subtle)',
                  color: 'var(--mx-text-primary)',
                }}
              >
                {copiedKey === 'promoted-rebind' ? <Check size={12} /> : <Copy size={12} />}
                <span>{copiedKey === 'promoted-rebind' ? '已复制' : '复制'}</span>
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Inline Diff & Model Switcher Drawer (unmounts when closed and keys by swarm/member/diff to prevent cross-swarm forceMerge carryover) */}
      {drawerMember && (
        <SwarmDiffDrawer
          key={`${detail?.swarm.swarm_id || ''}:${drawerMember.name}:${drawerMember.head_commit || ''}:${(drawerMember.out_of_scope_files || []).join('|')}`}
          member={drawerMember}
          swarm={activeSwarm}
          availableModels={detail?.available_models || []}
          busyAction={busyAction}
          syncing={loadingDetail || detailSyncing}
          readOnly={isCompletedSwarm}
          onClose={() => setDrawerMemberName(null)}
          onRefreshDiff={(mName) => void handleMemberAction(mName, 'refresh_diff')}
          onApproveMerge={(mName, force) =>
            void handleMemberAction(mName, 'approve_merge', { force })
          }
          onSwitchModel={(mName, pm) =>
            void handleMemberAction(mName, 'switch_model', { provider_model: pm, force: true })
          }
          onRequestChanges={(mName) => insertMention(mName)}
          onToast={onToast}
        />
      )}

      {/* Create Swarm Modal */}
      {createOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-4"
          style={{ backgroundColor: 'var(--mx-scrim)' }}
          onClick={() => setCreateOpen(false)}
        >
          <form
            onSubmit={(e) => void handleCreateSwarm(e)}
            className="w-full max-w-lg rounded-[6px] border p-4 space-y-3"
            style={{
              backgroundColor: 'var(--mx-surface)',
              borderColor: 'var(--mx-border-default)',
            }}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between">
              <span className="mx-mono text-[13px] font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
                新建跨模型 Matrix Swarm
              </span>
              <button type="button" onClick={() => setCreateOpen(false)} style={{ color: 'var(--mx-text-tertiary)' }}>
                <X size={15} />
              </button>
            </div>

            <div className="space-y-2 text-[12px]">
              <div>
                <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                  任务标题
                </label>
                <input
                  required
                  value={newTitle}
                  onChange={(e) => setNewTitle(e.target.value)}
                  placeholder="例如：重构告警引擎并补充集成测试"
                  className="w-full h-8 px-2.5 rounded-[4px] border focus:outline-none"
                  style={{
                    backgroundColor: 'var(--mx-surface-inset)',
                    borderColor: 'var(--mx-border-default)',
                    color: 'var(--mx-text-primary)',
                  }}
                />
              </div>

              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    项目名
                  </label>
                  <input
                    required
                    value={newProject}
                    onChange={(e) => setNewProject(e.target.value)}
                    className="w-full h-8 px-2.5 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  />
                </div>
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    主场节点 (Home Node)
                  </label>
                  <select
                    value={newHomeNode}
                    onChange={(e) => setNewHomeNode(e.target.value)}
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  >
                    {selectableNodes.map((nid) => (
                      <option key={nid} value={nid}>
                        {nid}
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              <div>
                <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                  主场仓库路径 (repo_root)
                </label>
                <input
                  value={newRepoRoot}
                  onChange={(e) => setNewRepoRoot(e.target.value)}
                  placeholder="/path/to/git/repo"
                  className="w-full h-8 px-2.5 rounded-[4px] border mx-mono"
                  style={{
                    backgroundColor: 'var(--mx-surface-inset)',
                    borderColor: 'var(--mx-border-default)',
                    color: 'var(--mx-text-primary)',
                  }}
                />
              </div>

              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    默认模型路由策略
                  </label>
                  <select
                    value={newModelRouting}
                    onChange={(e) => setNewModelRouting(e.target.value as SwarmModelRouting)}
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  >
                    <option value="hetero-review">hetero-review (异构交叉互审)</option>
                    <option value="uniform">uniform (跟随主控同家族)</option>
                    <option value="manual">manual (纯手动指定)</option>
                  </select>
                </div>
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    切片合入策略
                  </label>
                  <select
                    value={newMergePolicy}
                    onChange={(e) => setNewMergePolicy(e.target.value as SwarmMergePolicy)}
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  >
                    <option value="coordinator">Coordinator 验收后可合入</option>
                    <option value="human_approve">强制人工网页确认后合入</option>
                  </select>
                </div>
              </div>
            </div>

            <div className="pt-2 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setCreateOpen(false)}
                className="h-8 px-3 rounded-[4px] border mx-mono text-[11.5px]"
                style={{
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-secondary)',
                }}
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busyAction === 'create_swarm'}
                className="h-8 px-3.5 rounded-[4px] border mx-mono text-[11.5px] font-medium"
                style={{
                  backgroundColor: 'var(--mx-accent-solid)',
                  borderColor: 'var(--mx-accent-solid)',
                  color: 'var(--mx-on-accent)',
                }}
              >
                创建 Swarm
              </button>
            </div>
          </form>
        </div>
      )}

      {/* Add Worker Modal */}
      {addWorkerOpen && activeSwarm && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-4"
          style={{ backgroundColor: 'var(--mx-scrim)' }}
          onClick={() => setAddWorkerOpen(false)}
        >
          <form
            onSubmit={(e) => void handleAddWorker(e)}
            className="w-full max-w-lg rounded-[6px] border p-4 space-y-3"
            style={{
              backgroundColor: 'var(--mx-surface)',
              borderColor: 'var(--mx-border-default)',
            }}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between">
              <span className="mx-mono text-[13px] font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
                添加 Swarm Worker 成员
              </span>
              <button type="button" onClick={() => setAddWorkerOpen(false)} style={{ color: 'var(--mx-text-tertiary)' }}>
                <X size={15} />
              </button>
            </div>

            <div className="space-y-2 text-[12px]">
              <div className="grid grid-cols-3 gap-2">
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    成员名 (@name)
                  </label>
                  <input
                    required
                    value={wName}
                    onChange={(e) => setWName(e.target.value)}
                    placeholder="api / verifier"
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  />
                </div>
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    角色
                  </label>
                  <select
                    value={wRole}
                    onChange={(e) =>
                      setWRole(
                        e.target.value as
                          | 'author'
                          | 'sub-author'
                          | 'verifier'
                          | 'visual-verifier'
                          | 'researcher'
                      )
                    }
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  >
                    <option value="author">author (主执行 · Worktree 独立分支)</option>
                    <option value="sub-author">sub-author (副执行 · 并行切片)</option>
                    <option value="verifier">verifier (代码红队审查 · 只读)</option>
                    <option value="visual-verifier">visual-verifier (视觉与体验审查 · 只读)</option>
                    <option value="researcher">researcher (只读调研)</option>
                  </select>
                </div>
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    运行节点
                  </label>
                  <select
                    value={wNode}
                    onChange={(e) => setWNode(e.target.value)}
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  >
                    <option value="auto">auto (智能按额度择优 · 防踩空)</option>
                    {selectableNodes.map((nid) => (
                      <option key={nid} value={nid}>
                        {nid}
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              <NodeQuotaHintStrip selectedNode={wNode} quotaByNodeProv={quotaByNodeProv} />
              {wModel.toLowerCase().includes('opus-5-6') && (
                <div
                  className="px-2.5 py-1.5 rounded-[4px] border mx-mono text-[11px]"
                  style={{
                    backgroundColor: 'var(--mx-warn-tint)',
                    borderColor: 'rgb(var(--mx-warn-rgb) / 0.35)',
                    color: 'var(--mx-warn-text)',
                  }}
                >
                  ⚠️ 合规守卫提示：若任务命中 models.yaml 中的 keyword_model_guards 规则，中枢将自动回退至合规备选模型。
                </div>
              )}

              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    执行驱动
                  </label>
                  <select
                    value={wDriver}
                    onChange={(e) =>
                      setWDriver(e.target.value as 'auto' | 'paseo' | 'cli' | 'attach')
                    }
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  >
                    <option value="auto">auto (原生 CLI 优先 / Paseo 自动探测)</option>
                    <option value="cli">cli (原生子进程)</option>
                    <option value="paseo">paseo (后台守护)</option>
                    <option value="attach">attach (手动挂载窗口)</option>
                  </select>
                </div>
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    指定模型 (留空按策略自动)
                  </label>
                  <input
                    list="swarm-node-models"
                    value={wModel}
                    onChange={(e) => setWModel(e.target.value)}
                    placeholder="按 models.yaml 自动异构"
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  />
                  <datalist id="swarm-node-models">
                    {workerModelOptions.map((m) => (
                      <option key={m} value={m} />
                    ))}
                  </datalist>
                </div>
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    推理挡位 (Thinking)
                  </label>
                  <select
                    value={wEffort}
                    onChange={(e) => setWEffort(e.target.value)}
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  >
                    <option value="">默认按策略推荐</option>
                    <option value="max">max (最高推理强度)</option>
                    <option value="ultra">ultra (极限深度推理)</option>
                    <option value="xhigh">xhigh (极高挡)</option>
                    <option value="high">high (均衡高挡)</option>
                    <option value="medium">medium (中挡省流)</option>
                    <option value="low">low (快速低挡)</option>
                  </select>
                </div>
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    工作区隔离
                  </label>
                  <select
                    value={
                      wRole === 'verifier' ||
                      wRole === 'visual-verifier' ||
                      wRole === 'researcher'
                        ? 'inherit'
                        : wWorkspace
                    }
                    disabled={
                      wRole === 'verifier' ||
                      wRole === 'visual-verifier' ||
                      wRole === 'researcher'
                    }
                    onChange={(e) => setWWorkspace(e.target.value as 'worktree' | 'inherit')}
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  >
                    <option value="worktree">worktree (独立分支)</option>
                    <option value="inherit">inherit (共享目录)</option>
                  </select>
                </div>
              </div>

              <div className="grid grid-cols-3 gap-2">
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    独占切片路径 (逗号分隔)
                  </label>
                  <input
                    value={wOwnedPaths}
                    onChange={(e) => setWOwnedPaths(e.target.value)}
                    placeholder="src/api, tests/api"
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  />
                </div>
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    绑定硬件租约 (可选)
                  </label>
                  <input
                    value={wResources}
                    onChange={(e) => setWResources(e.target.value)}
                    placeholder="gpu:local:0"
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  />
                </div>
                <div>
                  <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                    初始频道
                  </label>
                  <select
                    value={wChannel}
                    onChange={(e) => setWChannel(e.target.value)}
                    className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                    style={{
                      backgroundColor: 'var(--mx-surface-inset)',
                      borderColor: 'var(--mx-border-default)',
                      color: 'var(--mx-text-primary)',
                    }}
                  >
                    {(detail?.channels || [{ channel: 'main' }]).map((ch) => (
                      <option key={ch.channel} value={ch.channel}>
                        #{ch.channel}
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              <div>
                <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                  公开任务说明书 (Brief)
                </label>
                <textarea
                  rows={3}
                  value={wBrief}
                  onChange={(e) => setWBrief(e.target.value)}
                  placeholder="写清拥有路径、接口契约、验证命令，以及完成后向谁发送 [done]..."
                  className="w-full p-2 rounded-[4px] border text-[12px]"
                  style={{
                    backgroundColor: 'var(--mx-surface-inset)',
                    borderColor: 'var(--mx-border-default)',
                    color: 'var(--mx-text-primary)',
                  }}
                />
              </div>
            </div>

            <div className="pt-2 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setAddWorkerOpen(false)}
                className="h-8 px-3 rounded-[4px] border mx-mono text-[11.5px]"
                style={{
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-secondary)',
                }}
              >
                取消
              </button>
              <button
                type="submit"
                disabled={busyAction === 'add_worker'}
                className="h-8 px-3.5 rounded-[4px] border mx-mono text-[11.5px] font-medium"
                style={{
                  backgroundColor: 'var(--mx-accent-solid)',
                  borderColor: 'var(--mx-accent-solid)',
                  color: 'var(--mx-on-accent)',
                }}
              >
                加入并派发 Brief
              </button>
            </div>
          </form>
        </div>
      )}

      {/* MCP Quick Onboarding Modal */}
      {mcpGuideOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-4"
          style={{ backgroundColor: 'var(--mx-scrim)' }}
          onClick={() => setMcpGuideOpen(false)}
        >
          <div
            className="w-full max-w-2xl rounded-[6px] border p-4 space-y-3"
            style={{
              backgroundColor: 'var(--mx-surface)',
              borderColor: 'var(--mx-border-default)',
            }}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between">
              <span className="mx-mono text-[13px] font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
                多会话 / 多 Agent MCP 挂载与节点守护启动指引
              </span>
              <button type="button" onClick={() => setMcpGuideOpen(false)} style={{ color: 'var(--mx-text-tertiary)' }}>
                <X size={15} />
              </button>
            </div>

            <div className="space-y-2.5 text-[12px]" style={{ color: 'var(--mx-text-secondary)' }}>
              {[
                {
                  key: 'wire',
                  label: '1. 一键挂载本地 AI 客户端 MCP (Claude Code / Codex / Antigravity / Cursor / Windsurf)',
                  cmd: `uvx matrix-swarm wire --hub ${hubOrigin}`,
                },
                {
                  key: 'up',
                  label: '2. 一键启动本机 Hub 中枢、Web 驾驶舱与本地 Worker 守护进程',
                  cmd: 'uvx matrix-swarm up',
                },
                {
                  key: 'join-node',
                  label: '3. 通过 SSH 将远端 Linux / macOS / GPU 服务器组网接入 Hub',
                  cmd: `uvx matrix-swarm node join ssh://user@gpu-host --hub ${hubOrigin}`,
                },
                {
                  key: 'daemon',
                  label: '4. 独立启动节点侧 matrix-swarmd (支持原生 CLI 驱动与 nvidia-smi 显存心跳)',
                  cmd: 'uvx --from matrix-swarm matrix-swarmd',
                },
              ].map((item) => (
                <div key={item.key} className="space-y-1">
                  <div className="font-medium" style={{ color: 'var(--mx-text-primary)' }}>
                    {item.label}
                  </div>
                  <div
                    className="p-2 rounded-[4px] border mx-mono text-[11px] flex items-center justify-between gap-2"
                    style={{
                      backgroundColor: 'var(--mx-terminal)',
                      borderColor: 'var(--mx-border-default)',
                      color: '#2DD4E6',
                    }}
                  >
                    <code className="truncate">{item.cmd}</code>
                    <button
                      type="button"
                      onClick={() => handleCopy(item.key, item.cmd)}
                      className="p-1 rounded hover:opacity-80 shrink-0"
                      style={{ color: 'var(--mx-text-secondary)' }}
                    >
                      {copiedKey === item.key ? <Check size={13} /> : <Copy size={13} />}
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
