import React, { useMemo, useState } from 'react';
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Copy,
  Eye,
  EyeOff,
  FileCode,
  GitCommitHorizontal,
  Hash,
  Layers,
  LocateFixed,
  Radio,
  X,
} from 'lucide-react';
import type {
  SwarmDetailResponse,
  SwarmMember,
  SwarmMessage,
} from '../../types/telemetry';
import { formatDateTimeShort } from '../../utils/format';
import { SwarmMarkdownBody } from './SwarmBoardVisuals';
import { familyBadgeStyle } from './SwarmDiffDrawer';
import {
  resolveMemberTier,
  verdictToneStyle,
  type SwarmEnrichedMessage,
  type SwarmEvidenceChip,
  type SwarmPairFilter,
  type SwarmPhaseSegment,
  type SwarmSemanticVerdict,
} from './swarmVisualEngine';

export interface SwarmSwimlaneTimelineProps {
  detail: SwarmDetailResponse;
  enrichedMessages: SwarmEnrichedMessage[];
  phases: SwarmPhaseSegment[];
  hideStallNoise: boolean;
  memberFilter?: string;
  pairFilter?: SwarmPairFilter | null;
  onSelectMemberFilter?: (name: string) => void;
  onClearMemberFilter?: () => void;
  onClearPairFilter?: () => void;
  onToggleHideStallNoise: () => void;
  onJumpToPostInCockpit: (seq: number) => void;
  onInspectMember: (name: string) => void;
}

interface SwimlaneColumn {
  key: string; // lowercase identifier
  name: string;
  tier: 0 | 1 | 2;
  nodeId: string;
  modelFamily: string;
  roleLabel: string;
  member: SwarmMember | null;
  hasDiff: boolean;
  isCoordinator: boolean;
}

const MILESTONE_VERDICTS = new Set<SwarmSemanticVerdict>([
  'closeout',
  'go',
  'merged',
  'no-go',
  'done',
  'checkpoint',
  'epoch',
]);

const LANE_MIN_PX = 128;

function shortRoleLabel(member: SwarmMember | null, name: string): string {
  if (!member) {
    return name.toLowerCase() === 'human' ? '人工介入' : '协作者';
  }
  if (member.role === 'coordinator' || member.name === 'coordinator') return '总控';
  if (member.role === 'verifier') return '审查';
  if (member.role === 'visual-verifier') return '视觉审查';
  if (member.role === 'researcher') return '调研';
  if (
    member.workspace_mode === 'worktree' ||
    member.role === 'author' ||
    member.role === 'sub-author'
  ) {
    return '执行';
  }
  if (member.driver === 'attach') return '外部对等';
  return '执行';
}

function evidenceChipStyle(kind: SwarmEvidenceChip['kind']): {
  color: string;
  bg: string;
  border: string;
} {
  switch (kind) {
    case 'test':
      return {
        color: 'var(--mx-ok-text)',
        bg: 'var(--mx-ok-tint)',
        border: 'rgb(var(--mx-ok-rgb) / 0.35)',
      };
    case 'commit':
      return {
        color: 'var(--mx-accent-text)',
        bg: 'var(--mx-accent-tint)',
        border: 'rgb(var(--mx-accent-rgb) / 0.35)',
      };
    case 'sha256':
      return {
        color: 'var(--mx-sleep)',
        bg: 'var(--mx-sleep-tint)',
        border: 'rgb(var(--mx-sleep-rgb) / 0.32)',
      };
    default:
      return {
        color: 'var(--mx-text-secondary)',
        bg: 'var(--mx-surface-inset)',
        border: 'var(--mx-border-default)',
      };
  }
}

function renderEvidenceIcon(kind: SwarmEvidenceChip['kind']) {
  switch (kind) {
    case 'test':
      return <CheckCircle2 size={10} className="shrink-0" />;
    case 'commit':
      return <GitCommitHorizontal size={10} className="shrink-0" />;
    case 'sha256':
      return <Hash size={10} className="shrink-0" />;
    default:
      return <FileCode size={10} className="shrink-0" />;
  }
}

function pickDefaultMilestone(items: SwarmEnrichedMessage[]): SwarmEnrichedMessage | null {
  for (let i = items.length - 1; i >= 0; i--) {
    const it = items[i];
    if (!it.isStall && !it.isSystem && MILESTONE_VERDICTS.has(it.verdict)) {
      return it;
    }
  }
  for (let i = items.length - 1; i >= 0; i--) {
    if (!items[i].isStall && !items[i].isSystem) return items[i];
  }
  return items[items.length - 1] ?? null;
}

function centerPct(laneIdx: number, laneCount: number): number {
  return ((laneIdx + 0.5) / Math.max(1, laneCount)) * 100;
}

function shaftColorForVerdict(verdict: SwarmSemanticVerdict): string {
  if (verdict === 'discussion') return 'var(--mx-text-secondary)';
  return verdictToneStyle(verdict).color;
}

function isDashedVerdict(verdict: SwarmSemanticVerdict): boolean {
  return verdict === 'checkpoint' || verdict === 'discussion' || verdict === 'epoch';
}

interface TimelineArrowProps {
  item: SwarmEnrichedMessage;
  lanes: SwimlaneColumn[];
  laneIndexByKey: Map<string, number>;
}

const TimelineArrowTrack: React.FC<TimelineArrowProps> = ({
  item,
  lanes,
  laneIndexByKey,
}) => {
  const laneCount = lanes.length;
  const fromIdx = laneIndexByKey.get(item.author.toLowerCase());
  const tone = verdictToneStyle(item.verdict);
  const strokeColor = shaftColorForVerdict(item.verdict);
  const dashed = isDashedVerdict(item.verdict);

  if (fromIdx === undefined || laneCount === 0) {
    return (
      <div className="relative h-7 flex items-center px-2">
        <span
          className="px-1.5 py-[1px] rounded-[3px] border mx-mono text-[10px]"
          style={{
            backgroundColor: tone.bg,
            borderColor: tone.border,
            color: tone.color,
          }}
        >
          {item.verdictLabel}
        </span>
      </div>
    );
  }

  const targetIdxs = Array.from(
    new Set(
      item.targets
        .map((t) => laneIndexByKey.get(t.toLowerCase()))
        .filter((idx): idx is number => idx !== undefined && idx !== fromIdx)
    )
  ).sort((a, b) => a - b);

  const fromPct = centerPct(fromIdx, laneCount);

  // Case 1: Broadcast (@all) fan-out across resolved post-time recipients
  if (item.isBroadcast) {
    const broadcastIdxs = targetIdxs;
    const allSpanIdxs = [fromIdx, ...broadcastIdxs];
    const leftEdgeIdx = Math.min(...allSpanIdxs);
    const rightEdgeIdx = Math.max(...allSpanIdxs);
    const leftPct = centerPct(leftEdgeIdx, laneCount);
    const rightPct = centerPct(rightEdgeIdx, laneCount);
    const spanWidth = Math.max(0, rightPct - leftPct);
    const badgeOffsetPx = fromPct > 82 ? -24 : 24;

    return (
      <div className="relative h-7 w-full">
        {broadcastIdxs.length > 0 && (
          <div
            className="absolute top-1/2 -translate-y-1/2 border-t-2 border-dashed"
            style={{
              left: `${leftPct}%`,
              width: `${spanWidth}%`,
              borderColor: strokeColor,
              opacity: 0.78,
            }}
          />
        )}
        {broadcastIdxs.map((idx) => {
          const ln = lanes[idx];
          const pct = centerPct(idx, laneCount);
          const dirRight = idx > fromIdx;
          return (
            <React.Fragment key={ln.key}>
              <div
                className="absolute top-1/2 -translate-y-1/2 -translate-x-1/2 w-2.5 h-2.5 rounded-full border-[1.5px]"
                style={{
                  left: `${pct}%`,
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: strokeColor,
                }}
              />
              <svg
                width="7"
                height="9"
                viewBox="0 0 7 9"
                className="absolute top-1/2 -translate-y-1/2 pointer-events-none"
                style={{
                  left: `${pct}%`,
                  transform: dirRight
                    ? 'translate(calc(-50% - 8px), -50%)'
                    : 'translate(calc(-50% + 8px), -50%) rotate(180deg)',
                  color: strokeColor,
                }}
              >
                <path d="M0 0.5 L6.5 4.5 L0 8.5 Z" fill="currentColor" />
              </svg>
            </React.Fragment>
          );
        })}
        {/* Broadcast origin node */}
        <div
          className="absolute top-1/2 -translate-y-1/2 -translate-x-1/2 z-10 flex items-center justify-center w-4 h-4 rounded-full border-2 shadow-sm"
          style={{
            left: `${fromPct}%`,
            backgroundColor: strokeColor,
            borderColor: 'var(--mx-surface)',
            color: 'var(--mx-surface)',
          }}
          title={`@${item.author} 广播 @all`}
        >
          <Radio size={9} />
        </div>
        {/* Side-mounted opaque @all pill so it never overlaps the origin circle vertically */}
        <span
          className="absolute top-1/2 z-10 mx-mono text-[9px] leading-[12px] font-semibold px-1 py-[0.5px] rounded-[2px] whitespace-nowrap pointer-events-none"
          style={{
            left: `calc(${fromPct}% + ${badgeOffsetPx}px)`,
            transform: 'translate(-50%, -50%)',
            backgroundColor: 'var(--mx-surface)',
            color: tone.color,
            border: `1px solid ${tone.border}`,
          }}
        >
          @all
        </span>
      </div>
    );
  }

  // Case 2: No-target milestone / standalone node
  if (targetIdxs.length === 0) {
    const isDiamond =
      item.verdict === 'closeout' ||
      item.verdict === 'epoch' ||
      item.verdict === 'go' ||
      item.verdict === 'merged' ||
      item.verdict === 'checkpoint';
    return (
      <div className="relative h-7 w-full">
        {isDiamond ? (
          <div
            className="absolute top-1/2 -translate-y-1/2 -translate-x-1/2 flex items-center"
            style={{ left: `${fromPct}%` }}
          >
            <div
              className="w-3.5 h-3.5 rotate-45 rounded-[2px] border-2"
              style={{
                backgroundColor:
                  item.verdict === 'closeout' || item.verdict === 'go' || item.verdict === 'merged'
                    ? strokeColor
                    : 'var(--mx-surface)',
                borderColor: strokeColor,
                boxShadow:
                  item.verdict === 'closeout'
                    ? `0 0 0 3px ${tone.bg}`
                    : undefined,
              }}
            />
          </div>
        ) : (
          <div
            className="absolute top-1/2 -translate-y-1/2 -translate-x-1/2 w-3 h-3 rounded-full border-2"
            style={{
              left: `${fromPct}%`,
              backgroundColor: strokeColor,
              borderColor: 'var(--mx-surface)',
            }}
          />
        )}
      </div>
    );
  }

  // Case 3: Directed arrow(s) from author lane to one or more target lanes
  const leftTargets = targetIdxs.filter((idx) => idx < fromIdx);
  const rightTargets = targetIdxs.filter((idx) => idx > fromIdx);
  const minLeftPct = leftTargets.length > 0 ? centerPct(leftTargets[0], laneCount) : fromPct;
  const maxRightPct =
    rightTargets.length > 0
      ? centerPct(rightTargets[rightTargets.length - 1], laneCount)
      : fromPct;

  return (
    <div className="relative h-7 w-full">
      {/* Leftward shaft */}
      {leftTargets.length > 0 && (
        <div
          className={`absolute top-1/2 -translate-y-1/2 border-t-2 ${dashed ? 'border-dashed' : 'border-solid'}`}
          style={{
            left: `${minLeftPct}%`,
            width: `${Math.max(0, fromPct - minLeftPct)}%`,
            borderColor: strokeColor,
            opacity: item.verdict === 'discussion' ? 0.72 : 0.95,
          }}
        />
      )}
      {/* Rightward shaft */}
      {rightTargets.length > 0 && (
        <div
          className={`absolute top-1/2 -translate-y-1/2 border-t-2 ${dashed ? 'border-dashed' : 'border-solid'}`}
          style={{
            left: `${fromPct}%`,
            width: `${Math.max(0, maxRightPct - fromPct)}%`,
            borderColor: strokeColor,
            opacity: item.verdict === 'discussion' ? 0.72 : 0.95,
          }}
        />
      )}

      {/* Target rings and non-distorted arrowheads */}
      {targetIdxs.map((tIdx) => {
        const tPct = centerPct(tIdx, laneCount);
        const dirRight = tIdx > fromIdx;
        return (
          <React.Fragment key={`t-${tIdx}`}>
            <div
              className="absolute top-1/2 -translate-y-1/2 -translate-x-1/2 w-2.5 h-2.5 rounded-full border-[1.5px]"
              style={{
                left: `${tPct}%`,
                backgroundColor: 'var(--mx-surface)',
                borderColor: strokeColor,
              }}
              title={`→ @${lanes[tIdx].name}`}
            />
            <svg
              width="8"
              height="10"
              viewBox="0 0 8 10"
              className="absolute top-1/2 pointer-events-none"
              style={{
                left: `${tPct}%`,
                transform: dirRight
                  ? 'translate(calc(-50% - 9px), -50%)'
                  : 'translate(calc(-50% + 9px), -50%) rotate(180deg)',
                color: strokeColor,
              }}
            >
              <path d="M0 0.5 L7.5 5 L0 9.5 Z" fill="currentColor" />
            </svg>
          </React.Fragment>
        );
      })}

      {/* Origin solid dot */}
      <div
        className="absolute top-1/2 -translate-y-1/2 -translate-x-1/2 w-3 h-3 rounded-full border-2"
        style={{
          left: `${fromPct}%`,
          backgroundColor: strokeColor,
          borderColor: 'var(--mx-surface)',
        }}
        title={`@${item.author}`}
      />
    </div>
  );
};

export const SwarmSwimlaneTimeline: React.FC<SwarmSwimlaneTimelineProps> = ({
  detail,
  enrichedMessages,
  phases,
  hideStallNoise,
  memberFilter = '',
  pairFilter = null,
  onSelectMemberFilter,
  onClearMemberFilter,
  onClearPairFilter,
  onToggleHideStallNoise,
  onJumpToPostInCockpit,
  onInspectMember,
}) => {
  const [selectedPhaseIndex, setSelectedPhaseIndex] = useState<number | null>(null);
  const [selectedSeq, setSelectedSeq] = useState<number | null>(null);
  const [localCopiedKey, setLocalCopiedKey] = useState<string | null>(null);

  const handleLocalCopy = (key: string, value: string) => {
    void navigator.clipboard?.writeText(value).catch(() => {});
    setLocalCopiedKey(key);
    window.setTimeout(() => {
      setLocalCopiedKey((curr) => (curr === key ? null : curr));
    }, 1500);
  };

  const hiddenStallCount = useMemo(
    () => enrichedMessages.filter((m) => m.isStall).length,
    [enrichedMessages]
  );

  const visibleEvents = useMemo(() => {
    const mLow = memberFilter.trim().toLowerCase();
    const aLow = pairFilter?.a.toLowerCase() || '';
    const bLow = pairFilter?.b.toLowerCase() || '';

    return enrichedMessages.filter((m) => {
      if (hideStallNoise && m.isStall) return false;
      if (selectedPhaseIndex !== null && m.phaseIndex !== selectedPhaseIndex) return false;
      if (pairFilter) {
        const auth = m.author.toLowerCase();
        const ab = auth === aLow && m.targets.includes(bLow);
        const ba = auth === bLow && m.targets.includes(aLow);
        if (!ab && !ba) return false;
      }
      if (mLow) {
        const hitAuth = m.author.toLowerCase() === mLow;
        const hitTgt = m.targets.includes(mLow);
        const hitMention = m.raw.mentions.some((x) => x.toLowerCase() === mLow);
        if (!hitAuth && !hitTgt && !hitMention) return false;
      }
      return true;
    });
  }, [enrichedMessages, hideStallNoise, memberFilter, pairFilter, selectedPhaseIndex]);

  const memberByKey = useMemo(() => {
    const map = new Map<string, SwarmMember>();
    for (const m of detail.members) {
      map.set(m.name.toLowerCase(), m);
    }
    return map;
  }, [detail.members]);

  // Build ordered swimlane columns: coordinator / peers -> executors -> verifiers
  const lanes = useMemo<SwimlaneColumn[]>(() => {
    const activeActors = new Set<string>();
    for (const msg of enrichedMessages) {
      if (msg.isStall || msg.isSystem) continue;
      activeActors.add(msg.author.toLowerCase());
      for (const t of msg.targets) activeActors.add(t.toLowerCase());
    }

    const cols: SwimlaneColumn[] = [];
    const seen = new Set<string>();

    const sortedMembers = [...detail.members].sort((a, b) => {
      const ta = resolveMemberTier(a);
      const tb = resolveMemberTier(b);
      if (ta !== tb) return ta - tb;
      if (a.name === 'coordinator' && b.name !== 'coordinator') return -1;
      if (b.name === 'coordinator' && a.name !== 'coordinator') return 1;
      return 0;
    });

    for (const m of sortedMembers) {
      const key = m.name.toLowerCase();
      if (m.state === 'killed' && !activeActors.has(key) && !m.merged_commit && !m.has_diff) {
        continue;
      }
      if (seen.has(key)) continue;
      seen.add(key);
      cols.push({
        key,
        name: m.name,
        tier: resolveMemberTier(m),
        nodeId: m.node_id,
        modelFamily: m.model_family,
        roleLabel: shortRoleLabel(m, m.name),
        member: m,
        hasDiff: m.has_diff || (m.diff_stat?.files_count ?? 0) > 0,
        isCoordinator: m.role === 'coordinator' || m.name === 'coordinator',
      });
    }

    // Add synthetic lane for human interventions if present in messages
    if (activeActors.has('human') && !seen.has('human')) {
      seen.add('human');
      const humanCol: SwimlaneColumn = {
        key: 'human',
        name: 'human',
        tier: 0,
        nodeId: 'web',
        modelFamily: 'other',
        roleLabel: '人工介入',
        member: null,
        hasDiff: false,
        isCoordinator: true,
      };
      const firstNonTier0 = cols.findIndex((c) => c.tier > 0);
      if (firstNonTier0 === -1) cols.push(humanCol);
      else cols.splice(firstNonTier0, 0, humanCol);
    }

    // Ensure coordinator exists if messages mention it even when missing from members
    if (activeActors.has('coordinator') && !seen.has('coordinator')) {
      cols.unshift({
        key: 'coordinator',
        name: 'coordinator',
        tier: 0,
        nodeId: detail.swarm.home_node || 'hub',
        modelFamily: 'other',
        roleLabel: '总控',
        member: null,
        hasDiff: false,
        isCoordinator: true,
      });
    }

    return cols;
  }, [detail.members, detail.swarm.home_node, enrichedMessages]);

  const laneIndexByKey = useMemo(() => {
    const map = new Map<string, number>();
    lanes.forEach((ln, idx) => map.set(ln.key, idx));
    return map;
  }, [lanes]);

  const defaultMilestone = useMemo(
    () => pickDefaultMilestone(visibleEvents),
    [visibleEvents]
  );

  const selectedItem = useMemo(() => {
    if (selectedSeq !== null) {
      const hit = visibleEvents.find((m) => m.seq === selectedSeq);
      if (hit) return hit;
    }
    return defaultMilestone;
  }, [defaultMilestone, selectedSeq, visibleEvents]);

  const phaseByIndex = useMemo(() => {
    const map = new Map<number, SwarmPhaseSegment>();
    for (const p of phases) map.set(p.index, p);
    return map;
  }, [phases]);

  // Pre-build render rows interspersed with phase divider banners
  const timelineEntries = useMemo(() => {
    const out: Array<
      | { kind: 'phase'; key: string; phase: SwarmPhaseSegment }
      | { kind: 'event'; key: string; item: SwarmEnrichedMessage }
    > = [];
    let lastPhaseIdx = -1;
    for (const item of visibleEvents) {
      if (item.phaseIndex !== lastPhaseIdx) {
        lastPhaseIdx = item.phaseIndex;
        const phase = phaseByIndex.get(item.phaseIndex);
        if (phase) {
          out.push({ kind: 'phase', key: `phase-${phase.index}`, phase });
        }
      }
      out.push({ kind: 'event', key: `ev-${item.seq}`, item });
    }
    return out;
  }, [phaseByIndex, visibleEvents]);

  const messageSeqSet = useMemo(
    () => new Set(enrichedMessages.map((m) => m.seq)),
    [enrichedMessages]
  );

  const handleInspectorJumpSeq = (targetSeq: number) => {
    if (!messageSeqSet.has(targetSeq)) {
      onJumpToPostInCockpit(targetSeq);
      return;
    }
    const targetMsg = enrichedMessages.find((m) => m.seq === targetSeq);
    if (targetMsg) {
      if (selectedPhaseIndex !== null && targetMsg.phaseIndex !== selectedPhaseIndex) {
        setSelectedPhaseIndex(null);
      }
      if (targetMsg.isStall && hideStallNoise) {
        onToggleHideStallNoise();
      }
      const inCurrentVisible = visibleEvents.some((m) => m.seq === targetSeq);
      if (!inCurrentVisible) {
        if (memberFilter) onClearMemberFilter?.();
        if (pairFilter) onClearPairFilter?.();
      }
      setSelectedSeq(targetSeq);
    }
  };

  const trackMinWidth = Math.max(560, lanes.length * LANE_MIN_PX);
  const selectedMember = selectedItem
    ? memberByKey.get(selectedItem.author.toLowerCase()) ?? null
    : null;
  const selectedTone = selectedItem ? verdictToneStyle(selectedItem.verdict) : null;

  return (
    <div className="space-y-3">
      {/* Top Toolbar: Phase Pills + Noise Toggle + Semantic Legend */}
      <div
        className="px-3 py-2.5 rounded-[6px] border space-y-2"
        style={{
          backgroundColor: 'var(--mx-surface)',
          borderColor: 'var(--mx-border-default)',
        }}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <span
              className="mx-mono text-[10px] uppercase tracking-wider inline-flex items-center gap-1 mr-0.5"
              style={{ color: 'var(--mx-text-tertiary)' }}
            >
              <Layers size={11} />
              <span>阶段筛选</span>
            </span>
            <button
              type="button"
              onClick={() => setSelectedPhaseIndex(null)}
              className="px-2 py-0.5 rounded-[4px] border mx-mono text-[11px] transition-colors hover:opacity-90"
              style={{
                backgroundColor:
                  selectedPhaseIndex === null ? 'var(--mx-accent-tint)' : 'var(--mx-surface-inset)',
                borderColor:
                  selectedPhaseIndex === null ? 'var(--mx-accent)' : 'var(--mx-border-subtle)',
                color:
                  selectedPhaseIndex === null ? 'var(--mx-accent-text)' : 'var(--mx-text-secondary)',
              }}
            >
              全部阶段
            </button>
            {phases.map((p) => {
              const active = selectedPhaseIndex === p.index;
              const pTone = verdictToneStyle(p.verdict);
              return (
                <button
                  key={p.index}
                  type="button"
                  onClick={() => setSelectedPhaseIndex((curr) => (curr === p.index ? null : p.index))}
                  className="px-2 py-0.5 rounded-[4px] border mx-mono text-[10.5px] inline-flex items-center gap-1 transition-colors hover:opacity-90"
                  style={{
                    backgroundColor: active ? 'var(--mx-accent-tint)' : 'var(--mx-surface-inset)',
                    borderColor: active ? 'var(--mx-accent)' : 'var(--mx-border-subtle)',
                    color: active ? 'var(--mx-accent-text)' : 'var(--mx-text-secondary)',
                  }}
                  title={`${p.label} · ${p.title}（${p.postCount} 条关键交互）`}
                >
                  <span
                    className="w-1.5 h-1.5 rounded-full shrink-0"
                    style={{ backgroundColor: pTone.color }}
                  />
                  <span>{p.label}</span>
                  <span style={{ color: active ? 'var(--mx-accent-text)' : 'var(--mx-text-tertiary)' }}>
                    #{p.startSeq}–#{p.endSeq}
                  </span>
                </button>
              );
            })}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {memberFilter && (
              <button
                type="button"
                onClick={onClearMemberFilter}
                className="h-7 px-2 rounded-[4px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-85"
                style={{
                  backgroundColor: 'var(--mx-accent-tint)',
                  borderColor: 'var(--mx-accent)',
                  color: 'var(--mx-accent-text)',
                }}
              >
                <span>成员: @{memberFilter}</span>
                <X size={11} />
              </button>
            )}
            {pairFilter && (
              <button
                type="button"
                onClick={onClearPairFilter}
                className="h-7 px-2 rounded-[4px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-85"
                style={{
                  backgroundColor: 'var(--mx-accent-tint)',
                  borderColor: 'var(--mx-accent)',
                  color: 'var(--mx-accent-text)',
                }}
              >
                <span>
                  对话: @{pairFilter.a} ↔ @{pairFilter.b}
                </span>
                <X size={11} />
              </button>
            )}
            <span className="mx-mono text-[10.5px]" style={{ color: 'var(--mx-text-tertiary)' }}>
              {visibleEvents.length} / {enrichedMessages.length} 事件
            </span>
            <button
              type="button"
              onClick={onToggleHideStallNoise}
              className="h-7 px-2.5 rounded-[4px] border mx-mono text-[10.5px] inline-flex items-center gap-1.5 transition-colors hover:opacity-90"
              style={{
                backgroundColor: hideStallNoise
                  ? 'var(--mx-accent-tint)'
                  : 'var(--mx-surface-inset)',
                borderColor: hideStallNoise ? 'var(--mx-accent)' : 'var(--mx-border-default)',
                color: hideStallNoise ? 'var(--mx-accent-text)' : 'var(--mx-text-secondary)',
              }}
            >
              {hideStallNoise ? <EyeOff size={11} /> : <Eye size={11} />}
              <span>
                隐藏巡检噪音{hiddenStallCount > 0 ? ` (${hiddenStallCount})` : ''}
              </span>
            </button>
          </div>
        </div>

        {/* Semantic Legend */}
        <div
          className="pt-1.5 border-t flex flex-wrap items-center gap-x-4 gap-y-1 mx-mono text-[10.5px]"
          style={{
            borderColor: 'var(--mx-border-subtle)',
            color: 'var(--mx-text-secondary)',
          }}
        >
          <span style={{ color: 'var(--mx-text-tertiary)' }}>图例:</span>
          <span className="inline-flex items-center gap-1.5">
            <span
              className="inline-flex items-center w-4 border-t-2"
              style={{ borderColor: 'var(--mx-accent)' }}
            />
            <span>派单指派</span>
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span
              className="inline-flex items-center w-4 border-t-2 border-dashed"
              style={{ borderColor: 'var(--mx-text-secondary)' }}
            />
            <span>阶段汇报</span>
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span
              className="inline-flex items-center w-4 border-t-2"
              style={{ borderColor: 'var(--mx-warn)' }}
            />
            <span style={{ color: 'var(--mx-warn-text)' }}>NO-GO 退回</span>
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span
              className="inline-flex items-center w-4 border-t-2"
              style={{ borderColor: 'var(--mx-ok)' }}
            />
            <span style={{ color: 'var(--mx-ok-text)' }}>GO 通过</span>
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span
              className="w-2.5 h-2.5 rotate-45 rounded-[1px] inline-block border"
              style={{
                backgroundColor: 'var(--mx-ok)',
                borderColor: 'var(--mx-ok)',
              }}
            />
            <span style={{ color: 'var(--mx-ok-text)' }}>结项收口</span>
          </span>
        </div>
      </div>

      {/* Main Split Grid: Swimlane Canvas (8 cols) + Linked Inspector (4 cols) */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-3 items-start">
        {/* Left: Swimlane Canvas */}
        <div
          className="lg:col-span-8 rounded-[6px] border overflow-hidden"
          style={{
            backgroundColor: 'var(--mx-surface)',
            borderColor: 'var(--mx-border-default)',
            containerType: 'inline-size',
          }}
        >
          <div className="overflow-x-auto max-h-[72vh] overflow-y-auto">
            <div style={{ minWidth: `${trackMinWidth}px` }} className="relative">
              {/* Sticky Member Lane Headers */}
              <div
                className="sticky top-0 z-20 border-b grid"
                style={{
                  gridTemplateColumns: `repeat(${Math.max(1, lanes.length)}, minmax(0, 1fr))`,
                  backgroundColor: 'var(--mx-surface-raised)',
                  borderColor: 'var(--mx-border-default)',
                }}
              >
                {lanes.length === 0 ? (
                  <div
                    className="px-3 py-2.5 mx-mono text-[11px]"
                    style={{ color: 'var(--mx-text-tertiary)' }}
                  >
                    暂无参与成员泳道
                  </div>
                ) : (
                  lanes.map((ln) => {
                    const fam = familyBadgeStyle(ln.modelFamily);
                    const tierColor =
                      ln.tier === 0
                        ? 'var(--mx-accent-text)'
                        : ln.tier === 2
                        ? 'var(--mx-ok-text)'
                        : 'var(--mx-text-secondary)';
                    return (
                      <div
                        key={ln.key}
                        className="px-2 py-2 border-r last:border-r-0 flex flex-col items-center gap-1 text-center min-w-0"
                        style={{ borderColor: 'var(--mx-border-subtle)' }}
                      >
                        <div className="flex items-center justify-center gap-1 max-w-full min-w-0">
                          <span
                            className="mx-mono text-[11.5px] font-semibold truncate"
                            style={{ color: 'var(--mx-text-primary)' }}
                            title={`@${ln.name} (${ln.roleLabel})`}
                          >
                            @{ln.name}
                          </span>
                          {!ln.isCoordinator && ln.member && (
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                onInspectMember(ln.name);
                              }}
                              className="p-0.5 rounded hover:opacity-80 shrink-0"
                              style={{
                                color: ln.hasDiff ? 'var(--mx-ok-text)' : 'var(--mx-text-tertiary)',
                              }}
                              title={`查看 @${ln.name} 的切片 Diff 与终端日志`}
                            >
                              <FileCode size={11} />
                            </button>
                          )}
                        </div>
                        <div className="flex items-center justify-center gap-1 flex-wrap max-w-full">
                          <span
                            className="mx-mono text-[9.5px] px-1 py-[0.5px] rounded-[2px] font-medium"
                            style={{ backgroundColor: fam.bg, color: fam.color }}
                          >
                            {fam.label}
                          </span>
                          <span
                            className="mx-mono text-[9.5px] truncate max-w-[74px]"
                            style={{ color: 'var(--mx-text-tertiary)' }}
                            title={ln.nodeId}
                          >
                            {ln.nodeId}
                          </span>
                        </div>
                        <span
                          className="mx-mono text-[9px] uppercase tracking-wider"
                          style={{ color: tierColor }}
                        >
                          {ln.roleLabel}
                        </span>
                      </div>
                    );
                  })
                )}
              </div>

              {/* Event Rows with Continuous Dashed Vertical Lifelines */}
              <div className="relative">
                {/* Continuous Vertical Dashed Lifelines Background Layer */}
                {lanes.length > 0 && (
                  <div
                    className="pointer-events-none absolute inset-0 z-0 grid"
                    style={{
                      gridTemplateColumns: `repeat(${lanes.length}, minmax(0, 1fr))`,
                    }}
                  >
                    {lanes.map((ln) => (
                      <div key={`line-${ln.key}`} className="relative h-full">
                        <div
                          className="absolute top-0 bottom-0 left-1/2 -translate-x-1/2 border-l border-dashed"
                          style={{
                            borderColor:
                              ln.isCoordinator
                                ? 'rgb(var(--mx-accent-rgb) / 0.25)'
                                : 'var(--mx-border-default)',
                          }}
                        />
                      </div>
                    ))}
                  </div>
                )}

                {timelineEntries.length === 0 ? (
                  <div
                    className="relative z-10 px-4 py-12 text-center mx-mono text-[12px]"
                    style={{ color: 'var(--mx-text-tertiary)' }}
                  >
                    当前筛选条件下暂无时序事件（可点击上方「全部阶段」或取消「隐藏巡检噪音」查看）
                  </div>
                ) : (
                  timelineEntries.map((entry) => {
                    if (entry.kind === 'phase') {
                      const { phase } = entry;
                      const pTone = verdictToneStyle(phase.verdict);
                      return (
                        <div
                          key={entry.key}
                          className="relative z-10 px-3 py-1.5 border-y flex items-center gap-2"
                          style={{
                            backgroundColor: 'var(--mx-surface-inset)',
                            borderColor: 'var(--mx-border-default)',
                          }}
                        >
                          <div
                            className="sticky left-3 flex flex-wrap items-center gap-2"
                            style={{ maxWidth: 'calc(100cqi - 24px)' }}
                          >
                            <span
                              className="w-2 h-2 rounded-full shrink-0"
                              style={{ backgroundColor: pTone.color }}
                            />
                            <span
                              className="mx-mono text-[11px] font-semibold"
                              style={{ color: 'var(--mx-text-primary)' }}
                            >
                              {phase.label} · {phase.title}
                            </span>
                            <span
                              className="mx-mono text-[10px] px-1.5 py-[0.5px] rounded-[3px] border"
                              style={{
                                backgroundColor: pTone.bg,
                                borderColor: pTone.border,
                                color: pTone.color,
                              }}
                            >
                              #{phase.startSeq}–#{phase.endSeq}
                            </span>
                            <span
                              className="mx-mono text-[10px]"
                              style={{ color: 'var(--mx-text-tertiary)' }}
                            >
                              {phase.postCount} 条关键交互
                            </span>
                          </div>
                        </div>
                      );
                    }

                    const { item } = entry;
                    const isSelected = selectedItem?.seq === item.seq;
                    const tone = verdictToneStyle(item.verdict);
                    const isNoiseRow =
                      (item.isStall || item.isSystem) &&
                      !laneIndexByKey.has(item.author.toLowerCase());

                    return (
                      <div
                        key={entry.key}
                        role="button"
                        tabIndex={0}
                        onClick={() => setSelectedSeq(item.seq)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter' || e.key === ' ') {
                            e.preventDefault();
                            setSelectedSeq(item.seq);
                          }
                        }}
                        className="relative z-10 border-b cursor-pointer transition-colors focus:outline-none focus-visible:ring-1"
                        style={{
                          borderColor: 'var(--mx-border-subtle)',
                          backgroundColor: isSelected
                            ? 'var(--mx-accent-tint)'
                            : isNoiseRow
                            ? 'rgb(var(--mx-surface-inset-rgb) / 0.55)'
                            : 'transparent',
                          boxShadow: isSelected
                            ? 'inset 3px 0 0 var(--mx-accent)'
                            : undefined,
                        }}
                      >
                        {/* Graphic swimlane arrow row */}
                        {isNoiseRow ? (
                          <div className="px-3 pt-1.5 pb-0.5 flex items-center gap-2 mx-mono text-[10.5px]">
                            <span style={{ color: 'var(--mx-warn-text)' }}>
                              {item.isStall ? '静默巡检' : '系统事件'}
                            </span>
                            <span style={{ color: 'var(--mx-text-tertiary)' }}>
                              @{item.author}
                            </span>
                          </div>
                        ) : (
                          <div className="pt-1.5">
                            <TimelineArrowTrack
                              item={item}
                              lanes={lanes}
                              laneIndexByKey={laneIndexByKey}
                            />
                          </div>
                        )}

                        {/* Compact caption line pinned to left viewport on horizontal scroll */}
                        <div className="px-3 pb-1.5 flex items-center">
                          <div
                            className="sticky left-3 flex items-center gap-1.5 min-w-0 pr-2"
                            style={{ maxWidth: 'calc(100cqi - 24px)' }}
                          >
                            <span
                              className="mx-mono text-[10.5px] font-semibold shrink-0"
                              style={{ color: 'var(--mx-accent-text)' }}
                            >
                              #{item.seq}
                            </span>
                            <span
                              className="mx-mono text-[9.5px] px-1.5 py-[0.5px] rounded-[2px] border font-medium shrink-0"
                              style={{
                                backgroundColor: tone.bg,
                                borderColor: tone.border,
                                color: tone.color,
                              }}
                            >
                              {item.verdictLabel}
                            </span>
                            <span
                              className="text-[11.5px] truncate min-w-0"
                              style={{
                                color: isNoiseRow
                                  ? 'var(--mx-text-tertiary)'
                                  : isSelected
                                  ? 'var(--mx-text-primary)'
                                  : 'var(--mx-text-secondary)',
                              }}
                              title={item.headline}
                            >
                              {item.headline}
                            </span>
                            <span
                              className="mx-mono text-[10px] shrink-0 ml-1"
                              style={{ color: 'var(--mx-text-tertiary)' }}
                            >
                              {formatDateTimeShort(item.raw.created_at)}
                            </span>
                          </div>
                        </div>
                      </div>
                    );
                  })
                )}
              </div>
            </div>
          </div>
        </div>

        {/* Right: Linked Original Post Inspector */}
        <div
          className="lg:col-span-4 rounded-[6px] border flex flex-col overflow-hidden lg:sticky lg:top-3 lg:max-h-[72vh]"
          style={{
            backgroundColor: 'var(--mx-surface)',
            borderColor: 'var(--mx-border-default)',
          }}
        >
          {!selectedItem ? (
            <div
              className="p-6 text-center mx-mono text-[12px]"
              style={{ color: 'var(--mx-text-tertiary)' }}
            >
              点击左侧任意时序事件查看原帖详情与证据
            </div>
          ) : (
            <>
              {/* Inspector Header */}
              <div
                className="px-3 py-2.5 border-b space-y-2 shrink-0"
                style={{
                  backgroundColor: 'var(--mx-surface-raised)',
                  borderColor: 'var(--mx-border-subtle)',
                }}
              >
                <div className="flex flex-wrap items-center justify-between gap-1.5">
                  <div className="flex flex-wrap items-center gap-1.5 mx-mono text-[11px]">
                    <span className="font-semibold" style={{ color: 'var(--mx-accent-text)' }}>
                      #{selectedItem.seq}
                    </span>
                    <span
                      className="px-1.5 py-[0.5px] rounded-[2px]"
                      style={{
                        backgroundColor: 'var(--mx-surface-inset)',
                        color: 'var(--mx-text-tertiary)',
                      }}
                    >
                      #{selectedItem.raw.channel}
                    </span>
                    <span className="font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
                      @{selectedItem.author}
                    </span>
                    {selectedMember && (
                      <span
                        className="text-[9.5px] px-1 py-[0.5px] rounded-[2px]"
                        style={{
                          backgroundColor: familyBadgeStyle(selectedMember.model_family).bg,
                          color: familyBadgeStyle(selectedMember.model_family).color,
                        }}
                      >
                        {familyBadgeStyle(selectedMember.model_family).label}
                      </span>
                    )}
                  </div>
                  <span className="mx-mono text-[10px]" style={{ color: 'var(--mx-text-tertiary)' }}>
                    {formatDateTimeShort(selectedItem.raw.created_at)}
                  </span>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2">
                  {selectedTone && (
                    <span
                      className="mx-mono text-[10px] px-1.5 py-[1px] rounded-[3px] border font-semibold inline-flex items-center gap-1"
                      style={{
                        backgroundColor: selectedTone.bg,
                        borderColor: selectedTone.border,
                        color: selectedTone.color,
                      }}
                    >
                      {selectedItem.verdict === 'no-go' || selectedItem.verdict === 'alert' ? (
                        <AlertTriangle size={10} />
                      ) : null}
                      <span>{selectedItem.verdictLabel}</span>
                    </span>
                  )}

                  <div className="flex items-center gap-1.5">
                    {selectedItem.author !== 'coordinator' && selectedMember && (
                      <button
                        type="button"
                        onClick={() => onInspectMember(selectedItem.author)}
                        className="px-2 py-0.5 rounded-[3px] border mx-mono text-[10px] inline-flex items-center gap-1 hover:opacity-85"
                        style={{
                          backgroundColor: 'var(--mx-surface-inset)',
                          borderColor: 'var(--mx-border-default)',
                          color: selectedMember.has_diff
                            ? 'var(--mx-ok-text)'
                            : 'var(--mx-text-secondary)',
                        }}
                        title={`打开 @${selectedItem.author} 的 Diff 抽屉`}
                      >
                        <FileCode size={10} />
                        <span>Diff</span>
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() =>
                        handleLocalCopy(`inspector-post-${selectedItem.seq}`, selectedItem.raw.body)
                      }
                      className="px-2 py-0.5 rounded-[3px] border mx-mono text-[10px] inline-flex items-center gap-1 hover:opacity-85"
                      style={{
                        backgroundColor: 'var(--mx-surface-inset)',
                        borderColor: 'var(--mx-border-default)',
                        color: 'var(--mx-text-secondary)',
                      }}
                    >
                      {localCopiedKey === `inspector-post-${selectedItem.seq}` ? (
                        <Check size={10} style={{ color: 'var(--mx-ok-text)' }} />
                      ) : (
                        <Copy size={10} />
                      )}
                      <span>
                        {localCopiedKey === `inspector-post-${selectedItem.seq}` ? '已复制' : '复制'}
                      </span>
                    </button>
                  </div>
                </div>
              </div>

              {/* Inspector Body */}
              <div className="flex-1 overflow-y-auto p-3 space-y-3">
                {/* Headline strip */}
                <div
                  className="px-2.5 py-1.5 rounded-[4px] border-l-2 text-[12px] font-semibold leading-[1.45]"
                  style={{
                    backgroundColor: 'var(--mx-surface-inset)',
                    borderColor: selectedTone?.color ?? 'var(--mx-accent)',
                    color: 'var(--mx-text-primary)',
                  }}
                >
                  {selectedItem.headline}
                </div>

                {/* Full Markdown Body */}
                <div className="min-w-0">
                  <SwarmMarkdownBody
                    key={`tl-md-${selectedItem.seq}`}
                    body={selectedItem.raw.body}
                    seq={selectedItem.seq}
                    defaultCollapsed={false}
                    onJumpSeq={handleInspectorJumpSeq}
                    onSelectMember={(name) => {
                      if (!name) {
                        onClearMemberFilter?.();
                        onClearPairFilter?.();
                        return;
                      }
                      if (onSelectMemberFilter) {
                        onSelectMemberFilter(
                          memberFilter.toLowerCase() === name.toLowerCase() ? '' : name
                        );
                        onClearPairFilter?.();
                        return;
                      }
                      const mem = memberByKey.get(name.toLowerCase());
                      if (mem && mem.name !== 'coordinator') {
                        onInspectMember(mem.name);
                      }
                    }}
                  />
                </div>

                {/* Evidence Pills */}
                {selectedItem.evidence.length > 0 && (
                  <div
                    className="pt-2 border-t space-y-1.5"
                    style={{ borderColor: 'var(--mx-border-subtle)' }}
                  >
                    <div
                      className="mx-mono text-[10px] uppercase tracking-wider"
                      style={{ color: 'var(--mx-text-tertiary)' }}
                    >
                      技术证据（点击复制）
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {selectedItem.evidence.map((chip, idx) => {
                        const cKey = `tl-ev-${selectedItem.seq}-${idx}`;
                        const st = evidenceChipStyle(chip.kind);
                        const isCopied = localCopiedKey === cKey;
                        return (
                          <button
                            key={cKey}
                            type="button"
                            onClick={() => handleLocalCopy(cKey, chip.copyValue)}
                            className="px-2 py-0.5 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-85 transition-opacity max-w-full"
                            style={{
                              backgroundColor: isCopied ? 'var(--mx-ok-tint)' : st.bg,
                              borderColor: isCopied ? 'rgb(var(--mx-ok-rgb) / 0.45)' : st.border,
                              color: isCopied ? 'var(--mx-ok-text)' : st.color,
                            }}
                            title={`点击复制: ${chip.copyValue}`}
                          >
                            {isCopied ? <Check size={10} /> : renderEvidenceIcon(chip.kind)}
                            <span className="truncate">{isCopied ? '已复制' : chip.label}</span>
                          </button>
                        );
                      })}
                    </div>
                  </div>
                )}

                {/* Mentions & #refs */}
                <InspectorRefsStrip
                  raw={selectedItem.raw}
                  inferredTargets={selectedItem.inferredTargetFromRef ? selectedItem.targets : []}
                  onJumpSeq={handleInspectorJumpSeq}
                />
              </div>

              {/* Footer Action */}
              <div
                className="px-3 py-2.5 border-t shrink-0"
                style={{
                  backgroundColor: 'var(--mx-surface-raised)',
                  borderColor: 'var(--mx-border-subtle)',
                }}
              >
                <button
                  type="button"
                  onClick={() => onJumpToPostInCockpit(selectedItem.seq)}
                  className="w-full h-8 px-3 rounded-[4px] border mx-mono text-[11.5px] font-medium inline-flex items-center justify-center gap-1.5 hover:opacity-90 transition-opacity"
                  style={{
                    backgroundColor: 'var(--mx-accent-tint)',
                    borderColor: 'rgb(var(--mx-accent-rgb) / 0.45)',
                    color: 'var(--mx-accent-text)',
                  }}
                >
                  <LocateFixed size={13} />
                  <span>在分栏黑板中定位 #{selectedItem.seq}</span>
                </button>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
};

interface InspectorRefsStripProps {
  raw: SwarmMessage;
  inferredTargets: string[];
  onJumpSeq: (seq: number) => void;
}

const InspectorRefsStrip: React.FC<InspectorRefsStripProps> = ({
  raw,
  inferredTargets,
  onJumpSeq,
}) => {
  const uniqueMentions = Array.from(new Set(raw.mentions || []));
  const uniqueRefs = Array.from(new Set((raw.refs || []).filter((r) => r !== raw.seq))).sort(
    (a, b) => a - b
  );
  if (uniqueMentions.length === 0 && inferredTargets.length === 0 && uniqueRefs.length === 0) {
    return null;
  }

  return (
    <div
      className="pt-2 border-t flex flex-wrap items-center gap-1.5 mx-mono text-[10px]"
      style={{ borderColor: 'var(--mx-border-subtle)' }}
    >
      {uniqueMentions.map((m) => (
        <span
          key={`m-${m}`}
          className="px-1.5 py-[1px] rounded-[2px] border"
          style={{
            backgroundColor:
              m.toLowerCase() === 'all' ? 'var(--mx-warn-tint)' : 'var(--mx-accent-tint)',
            borderColor:
              m.toLowerCase() === 'all'
                ? 'rgb(var(--mx-warn-rgb) / 0.35)'
                : 'rgb(var(--mx-accent-rgb) / 0.32)',
            color: m.toLowerCase() === 'all' ? 'var(--mx-warn-text)' : 'var(--mx-accent-text)',
          }}
        >
          @{m}
        </span>
      ))}
      {inferredTargets.map((t) => (
        <span
          key={`inf-${t}`}
          className="px-1.5 py-[1px] rounded-[2px] border border-dashed"
          style={{
            backgroundColor: 'var(--mx-surface-inset)',
            borderColor: 'var(--mx-border-default)',
            color: 'var(--mx-text-secondary)',
          }}
          title="根据引用帖推断的协作回复对象"
        >
          → @{t} (推断)
        </span>
      ))}
      {uniqueRefs.map((r) => (
        <button
          key={`r-${r}`}
          type="button"
          onClick={() => onJumpSeq(r)}
          className="px-1.5 py-[1px] rounded-[2px] border hover:opacity-85"
          style={{
            backgroundColor: 'var(--mx-surface-inset)',
            borderColor: 'var(--mx-border-subtle)',
            color: 'var(--mx-accent-text)',
          }}
        >
          #{r}
        </button>
      ))}
    </div>
  );
};
