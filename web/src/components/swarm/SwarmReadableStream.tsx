import React, { useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  ArrowDown,
  ArrowRightLeft,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  Copy,
  FileCode,
  GitCommitHorizontal,
  Hash,
  Layers,
  List,
  MessageSquareReply,
  Radio,
  X,
} from 'lucide-react';
import type { SwarmDetailResponse } from '../../types/telemetry';
import { formatDateTimeShort } from '../../utils/format';
import { SwarmMarkdownBody } from './SwarmBoardVisuals';
import {
  verdictToneStyle,
  type SwarmBatonSummary,
  type SwarmEnrichedMessage,
  type SwarmEvidenceChip,
  type SwarmExecutiveSummary,
  type SwarmPairFilter,
  type SwarmPhaseSegment,
  type SwarmSemanticVerdict,
  type SwarmStreamBlock,
} from './swarmVisualEngine';

const SEMANTIC_VERDICT_LABELS: Record<SwarmSemanticVerdict, string> = {
  go: 'GO 通过',
  'no-go': 'NO-GO 退回',
  closeout: '全群结项',
  done: '任务完成',
  merged: '切片已合入',
  checkpoint: '阶段检查点',
  dispatch: '派单指派',
  epoch: '阶段基线',
  alert: '阻塞告警',
  stall: '静默巡检',
  system: '系统事件',
  discussion: '协作同步',
};

function batonToneStyle(state: SwarmBatonSummary['state']): {
  color: string;
  bg: string;
  border: string;
} {
  switch (state) {
    case 'completed':
    case 'working':
      return {
        color: 'var(--mx-ok-text)',
        bg: 'var(--mx-ok-tint)',
        border: 'rgb(var(--mx-ok-rgb) / 0.42)',
      };
    case 'attention':
      return {
        color: 'var(--mx-warn-text)',
        bg: 'var(--mx-warn-tint)',
        border: 'rgb(var(--mx-warn-rgb) / 0.45)',
      };
    case 'awaiting_coordinator':
      return {
        color: 'var(--mx-accent-text)',
        bg: 'var(--mx-accent-tint)',
        border: 'rgb(var(--mx-accent-rgb) / 0.40)',
      };
    default:
      return {
        color: 'var(--mx-sleep)',
        bg: 'var(--mx-sleep-tint)',
        border: 'rgb(var(--mx-sleep-rgb) / 0.35)',
      };
  }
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
        border: 'rgb(var(--mx-ok-rgb) / 0.36)',
      };
    case 'commit':
      return {
        color: 'var(--mx-accent-text)',
        bg: 'var(--mx-accent-tint)',
        border: 'rgb(var(--mx-accent-rgb) / 0.36)',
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

function isHeadlineRedundantWithBody(headline: string, body: string): boolean {
  const trimmed = (body || '').trim();
  if (!trimmed || trimmed.includes('\n')) return false;
  const normalize = (s: string) =>
    s
      .replace(/^#{1,4}\s+/, '')
      .replace(/^(?:@[a-z0-9][a-z0-9_-]{0,23}\s+)+/gi, '')
      .replace(/^\[(?:checkpoint|done|merged|epoch|stall|quota|blocked|out-of-scope|backlog)\]\s*/i, '')
      .replace(/^(?:@[a-z0-9][a-z0-9_-]{0,23}\s+)+/gi, '')
      .replace(/[`*_#>\-]/g, '')
      .replace(/\s+/g, '')
      .toLowerCase();
  const h = normalize(headline);
  const b = normalize(trimmed);
  if (!h || !b) return false;
  return h === b || (b.length <= h.length + 14 && b.includes(h));
}

/* ============================================================================
 * 1. SwarmExecutiveBanner：置顶 3 秒态势速览卡 + 交互式阶段进度跳轴
 * ========================================================================== */

export interface SwarmExecutiveBannerProps {
  detail: SwarmDetailResponse;
  summary: SwarmExecutiveSummary;
  activePhaseIndex: number | null;
  onSelectPhase: (phase: SwarmPhaseSegment) => void;
  onJumpSeq: (seq: number) => void;
  onJumpLatestStage: () => void;
}

export const SwarmExecutiveBanner: React.FC<SwarmExecutiveBannerProps> = ({
  detail,
  summary,
  activePhaseIndex,
  onSelectPhase,
  onJumpSeq,
  onJumpLatestStage,
}) => {
  const batonStyle = batonToneStyle(summary.isCompleted ? 'completed' : summary.baton.state);
  const milestoneVerdict = summary.latestMilestoneVerdict ?? 'checkpoint';
  const milestoneTone = verdictToneStyle(milestoneVerdict);
  const milestoneLabel = SEMANTIC_VERDICT_LABELS[milestoneVerdict];
  const hasMilestone = summary.latestMilestoneSeq != null && summary.latestMilestoneSeq > 1;
  const headSeq = detail.swarm.head_seq;

  return (
    <div
      className="px-3 py-2.5 border-b space-y-2"
      style={{
        backgroundColor: 'var(--mx-surface-raised)',
        borderColor: 'var(--mx-border-default)',
      }}
    >
      {/* Row 1: Status / Baton Capsule + Diff/Block Reminders + Quick Jumps */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5 min-w-0">
          {summary.isCompleted ? (
            <button
              type="button"
              disabled={summary.baton.refSeq == null}
              onClick={() => summary.baton.refSeq != null && onJumpSeq(summary.baton.refSeq)}
              className="px-2 py-0.5 rounded-[4px] border mx-mono text-[11px] font-semibold inline-flex items-center gap-1.5 hover:opacity-90 disabled:cursor-default"
              style={{
                backgroundColor: 'var(--mx-ok-tint)',
                borderColor: 'rgb(var(--mx-ok-rgb) / 0.42)',
                color: 'var(--mx-ok-text)',
              }}
              title={summary.baton.headline}
            >
              <CheckCircle2 size={12} className="shrink-0" />
              <span>已结项收口</span>
              {summary.baton.refSeq != null && (
                <span className="opacity-80">#{summary.baton.refSeq}</span>
              )}
            </button>
          ) : (
            <button
              type="button"
              disabled={summary.baton.refSeq == null}
              onClick={() => summary.baton.refSeq != null && onJumpSeq(summary.baton.refSeq)}
              className="px-2 py-0.5 rounded-[4px] border mx-mono text-[11px] font-semibold inline-flex items-center gap-1.5 max-w-full hover:opacity-90 disabled:cursor-default"
              style={{
                backgroundColor: batonStyle.bg,
                borderColor: batonStyle.border,
                color: batonStyle.color,
              }}
              title={summary.baton.headline}
            >
              {summary.baton.state === 'working' ? (
                <span
                  className="w-2 h-2 rounded-full shrink-0 animate-pulse"
                  style={{ backgroundColor: batonStyle.color }}
                />
              ) : summary.baton.state === 'attention' ? (
                <AlertTriangle size={11} className="shrink-0" />
              ) : (
                <Radio size={11} className="shrink-0" />
              )}
              <span className="truncate">{summary.baton.headline}</span>
            </button>
          )}

          {summary.pendingDiffMembers.length > 0 && (
            <span
              className="px-2 py-0.5 rounded-[4px] border mx-mono text-[10.5px] inline-flex items-center gap-1 max-w-full"
              style={{
                backgroundColor: 'var(--mx-accent-tint)',
                borderColor: 'rgb(var(--mx-accent-rgb) / 0.35)',
                color: 'var(--mx-accent-text)',
              }}
              title={`待审 Diff: ${summary.pendingDiffMembers.map((m) => `@${m}`).join(', ')}`}
            >
              <FileCode size={11} className="shrink-0" />
              <span className="truncate">
                待审 Diff:{' '}
                {summary.pendingDiffMembers
                  .slice(0, 3)
                  .map((m) => `@${m}`)
                  .join(', ')}
                {summary.pendingDiffMembers.length > 3
                  ? ` +${summary.pendingDiffMembers.length - 3}`
                  : ''}
              </span>
            </span>
          )}

          {summary.blockedMembers.length > 0 && (
            <span
              className="px-2 py-0.5 rounded-[4px] border mx-mono text-[10.5px] inline-flex items-center gap-1 max-w-full"
              style={{
                backgroundColor: 'var(--mx-crit-tint)',
                borderColor: 'rgb(var(--mx-crit-rgb) / 0.38)',
                color: 'var(--mx-crit-text)',
              }}
              title={`阻塞成员: ${summary.blockedMembers.map((m) => `@${m}`).join(', ')}`}
            >
              <AlertTriangle size={11} className="shrink-0" />
              <span className="truncate">
                阻塞:{' '}
                {summary.blockedMembers
                  .slice(0, 3)
                  .map((m) => `@${m}`)
                  .join(', ')}
                {summary.blockedMembers.length > 3
                  ? ` +${summary.blockedMembers.length - 3}`
                  : ''}
              </span>
            </span>
          )}
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          <button
            type="button"
            onClick={onJumpLatestStage}
            className="h-6 px-2 rounded-[4px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90 transition-opacity"
            style={{
              backgroundColor: 'var(--mx-accent-tint)',
              borderColor: 'rgb(var(--mx-accent-rgb) / 0.40)',
              color: 'var(--mx-accent-text)',
            }}
          >
            <ArrowDown size={11} />
            <span>最新活跃阶段</span>
          </button>
          <button
            type="button"
            disabled={headSeq < 1}
            onClick={() => onJumpSeq(1)}
            className="h-6 px-2 rounded-[4px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90 transition-opacity disabled:opacity-45"
            style={{
              backgroundColor: 'var(--mx-surface-inset)',
              borderColor: 'var(--mx-border-default)',
              color: 'var(--mx-text-secondary)',
            }}
            title={
              summary.goalSeq === 1
                ? '跳转至 #1 立项契约原帖'
                : '按需拉取并跳转至早期 #1 立项契约原帖'
            }
          >
            <span>{summary.goalSeq === 1 ? '#1 立项原帖' : '补读 #1 原帖'}</span>
          </button>
        </div>
      </div>

      {/* Row 2: Goal Summary + Latest Milestone */}
      <div className="flex flex-col sm:flex-row sm:items-start gap-2 text-[12px] leading-[1.45]">
        <div className="flex-1 min-w-0 flex items-start gap-1.5">
          <span
            className="mx-mono text-[10px] px-1.5 py-[1px] rounded-[2px] border shrink-0 mt-[1px]"
            style={{
              backgroundColor: 'var(--mx-surface-inset)',
              borderColor: 'var(--mx-border-subtle)',
              color: 'var(--mx-text-tertiary)',
            }}
          >
            目标摘要
          </span>
          <span
            className="font-medium line-clamp-2 break-words min-w-0"
            style={{ color: 'var(--mx-text-primary)' }}
            title={summary.goalHeadline || detail.swarm.title}
          >
            {summary.goalHeadline || detail.swarm.title}
          </span>
        </div>

        {hasMilestone && summary.latestMilestoneSeq != null && (
          <div
            className="sm:max-w-[48%] min-w-0 flex items-start gap-1.5 px-2 py-1 rounded-[4px] border"
            style={{
              backgroundColor: 'var(--mx-surface-inset)',
              borderColor: 'var(--mx-border-subtle)',
            }}
          >
            <button
              type="button"
              onClick={() => onJumpSeq(summary.latestMilestoneSeq!)}
              className="mx-mono text-[10px] font-semibold shrink-0 hover:underline"
              style={{ color: 'var(--mx-accent-text)' }}
              title={`跳转至最新里程碑 #${summary.latestMilestoneSeq}`}
            >
              #{summary.latestMilestoneSeq}
              {summary.latestMilestoneAuthor ? ` @${summary.latestMilestoneAuthor}` : ''}
            </button>
            <span
              className="mx-mono text-[9.5px] px-1 py-[0.5px] rounded-[2px] border font-semibold shrink-0"
              style={{
                backgroundColor: milestoneTone.bg,
                borderColor: milestoneTone.border,
                color: milestoneTone.color,
              }}
            >
              {milestoneLabel}
            </span>
            <span
              className="text-[11.5px] truncate min-w-0"
              style={{ color: 'var(--mx-text-secondary)' }}
              title={summary.latestMilestoneHeadline || undefined}
            >
              {summary.latestMilestoneHeadline}
            </span>
          </div>
        )}
      </div>

      {/* Bottom: Interactive Phase Scrubber */}
      {summary.phases.length > 0 && (
        <div
          className="pt-1.5 border-t flex items-center gap-2"
          style={{ borderColor: 'var(--mx-border-subtle)' }}
        >
          <span
            className="mx-mono text-[10px] uppercase tracking-wider shrink-0"
            style={{ color: 'var(--mx-text-tertiary)' }}
          >
            阶段跳轴
          </span>
          <div className="flex-1 min-w-0 overflow-x-auto pb-0.5">
            <div className="inline-flex items-center gap-0 min-w-max">
              {summary.phases.map((phase, idx) => {
                const isExplicitSelected = activePhaseIndex === phase.index;
                const isFrontier = phase.index === summary.activePhaseIndex;
                const isActiveNode =
                  activePhaseIndex !== null ? isExplicitSelected : isFrontier;
                const isPassed =
                  phase.index < (activePhaseIndex ?? summary.activePhaseIndex);
                const pTone = verdictToneStyle(phase.verdict);

                return (
                  <React.Fragment key={phase.index}>
                    {idx > 0 && (
                      <div
                        className="w-5 h-[2px] shrink-0 mx-0.5"
                        style={{
                          backgroundColor: isPassed || isActiveNode
                            ? 'rgb(var(--mx-accent-rgb) / 0.50)'
                            : 'var(--mx-border-default)',
                        }}
                      />
                    )}
                    <button
                      type="button"
                      onClick={() => onSelectPhase(phase)}
                      className="px-2 py-0.5 rounded-[4px] border mx-mono text-[10.5px] inline-flex items-center gap-1.5 transition-colors hover:opacity-90 shrink-0"
                      style={{
                        backgroundColor: isActiveNode
                          ? 'var(--mx-accent-tint)'
                          : 'var(--mx-surface)',
                        borderColor: isActiveNode
                          ? 'var(--mx-accent)'
                          : 'var(--mx-border-default)',
                        color: isActiveNode
                          ? 'var(--mx-accent-text)'
                          : 'var(--mx-text-secondary)',
                        boxShadow: isExplicitSelected
                          ? '0 0 0 1px rgb(var(--mx-accent-rgb) / 0.30)'
                          : undefined,
                      }}
                      title={`${phase.label}: ${phase.title} (#${phase.startSeq}–#${phase.endSeq} · ${phase.postCount} 条关键交互)`}
                    >
                      <span
                        className="w-2 h-2 rounded-full shrink-0"
                        style={{
                          backgroundColor: isActiveNode ? pTone.color : isPassed ? 'var(--mx-ok)' : 'var(--mx-border-strong)',
                        }}
                      />
                      <span className="font-semibold">
                        {phase.label}: {phase.title}
                      </span>
                      <span
                        className="text-[9.5px]"
                        style={{
                          color: isActiveNode
                            ? 'var(--mx-accent-text)'
                            : 'var(--mx-text-tertiary)',
                        }}
                      >
                        #{phase.startSeq}–#{phase.endSeq}
                      </span>
                    </button>
                  </React.Fragment>
                );
              })}
            </div>
          </div>
          {headSeq > 0 && (
            <span
              className="mx-mono text-[10px] shrink-0 hidden sm:inline"
              style={{ color: 'var(--mx-text-tertiary)' }}
            >
              HEAD #{headSeq}
            </span>
          )}
        </div>
      )}
    </div>
  );
};

/* ============================================================================
 * 2. SwarmReadableStreamList：回合折叠手风琴 + 人读友好帖子卡 + 证据胶囊
 * ========================================================================== */

interface ReadablePostCardProps {
  item: SwarmEnrichedMessage;
  highlightedSeq: number | null;
  copiedKey: string | null;
  nested?: boolean;
  onJumpSeq: (seq: number) => void;
  onSelectMember: (member: string) => void;
  onQuoteReply: (author: string, seq: number) => void;
  onCopy: (key: string, text: string) => void;
}

const ReadablePostCard: React.FC<ReadablePostCardProps> = ({
  item,
  highlightedSeq,
  copiedKey,
  nested = false,
  onJumpSeq,
  onSelectMember,
  onQuoteReply,
  onCopy,
}) => {
  const rawBody = item.raw.body || '';
  const lineCount = useMemo(() => rawBody.split('\n').length, [rawBody]);
  const isLongPost = lineCount > 8 || rawBody.length > 480;
  const [bodyExpanded, setBodyExpanded] = useState<boolean>(!isLongPost);

  const isHighlighted = highlightedSeq === item.seq;
  const isRedundant = useMemo(
    () => !isLongPost && isHeadlineRedundantWithBody(item.headline, rawBody),
    [isLongPost, item.headline, rawBody]
  );

  const tone = verdictToneStyle(item.verdict);
  const copyPostKey = `post-${item.seq}`;
  const isPostCopied = copiedKey === copyPostKey;
  const uniqueRefs = useMemo(
    () =>
      Array.from(new Set((item.raw.refs || []).filter((r) => r !== item.seq))).sort(
        (a, b) => a - b
      ),
    [item.raw.refs, item.seq]
  );
  const isMutedNoise = item.isStall || item.isSystem;
  const cardSurfaceBg = isHighlighted
    ? 'color-mix(in srgb, var(--mx-accent) 10%, var(--mx-surface))'
    : isMutedNoise
    ? 'var(--mx-surface-inset)'
    : 'var(--mx-surface)';

  return (
    <div
      id={`swarm-post-${item.seq}`}
      className={`${nested ? 'p-2' : 'p-2.5'} rounded-[5px] border transition-colors`}
      style={{
        backgroundColor: cardSurfaceBg,
        borderColor: isHighlighted
          ? 'var(--mx-accent)'
          : isMutedNoise
          ? 'var(--mx-border-subtle)'
          : 'var(--mx-border-default)',
        boxShadow: isHighlighted
          ? '0 0 0 1px rgb(var(--mx-accent-rgb) / 0.35)'
          : undefined,
      }}
    >
      {/* Top Bar */}
      <div className="flex flex-wrap items-center justify-between gap-1.5 mb-1.5">
        <div className="flex flex-wrap items-center gap-1.5 mx-mono text-[11px] min-w-0">
          <span className="font-semibold" style={{ color: 'var(--mx-accent-text)' }}>
            #{item.seq}
          </span>
          <span
            className="px-1.5 py-[0.5px] rounded-[2px]"
            style={{
              backgroundColor: 'var(--mx-surface-inset)',
              color: 'var(--mx-text-tertiary)',
            }}
          >
            #{item.raw.channel}
          </span>
          <button
            type="button"
            onClick={() => onSelectMember(item.author)}
            className="font-semibold hover:underline"
            style={{ color: 'var(--mx-text-primary)' }}
            title={`点击按 @${item.author} 筛选`}
          >
            @{item.author}
          </button>
          <span
            className="px-1.5 py-[0.5px] rounded-[3px] border text-[10px] font-semibold"
            style={{
              backgroundColor: tone.bg,
              borderColor: tone.border,
              color: tone.color,
            }}
          >
            {item.verdictLabel}
          </span>

          {/* Target Direction Capsules */}
          {item.isBroadcast ? (
            <span
              className="px-1.5 py-[0.5px] rounded-[2px] border text-[10px]"
              style={{
                backgroundColor: 'var(--mx-warn-tint)',
                borderColor: 'rgb(var(--mx-warn-rgb) / 0.35)',
                color: 'var(--mx-warn-text)',
              }}
            >
              → @all
            </span>
          ) : (
            item.targets.map((target) => (
              <button
                key={`tgt-${target}`}
                type="button"
                onClick={() => onSelectMember(target)}
                className={`px-1.5 py-[0.5px] rounded-[2px] border text-[10px] hover:opacity-85 ${
                  item.inferredTargetFromRef ? 'border-dashed' : ''
                }`}
                style={{
                  backgroundColor: 'var(--mx-surface-inset)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-secondary)',
                }}
                title={
                  item.inferredTargetFromRef
                    ? `根据引用帖推断 → @${target}（点击筛选）`
                    : `点击按 @${target} 筛选`
                }
              >
                → @{target}
              </button>
            ))
          )}
        </div>

        <div
          className="flex items-center gap-1.5 mx-mono text-[10px] shrink-0"
          style={{ color: 'var(--mx-text-tertiary)' }}
        >
          <button
            type="button"
            onClick={() => onQuoteReply(item.author, item.seq)}
            className="px-1.5 py-[1px] rounded-[2px] border inline-flex items-center gap-1 hover:opacity-85"
            style={{
              backgroundColor: 'var(--mx-surface-inset)',
              borderColor: 'var(--mx-border-subtle)',
              color: 'var(--mx-text-secondary)',
            }}
            title={`引用 #${item.seq} 并 @${item.author} 回复`}
          >
            <MessageSquareReply size={10} />
            <span>引用</span>
          </button>
          <button
            type="button"
            onClick={() => onCopy(copyPostKey, rawBody)}
            className="p-0.5 rounded hover:opacity-85"
            title="复制全文"
          >
            {isPostCopied ? (
              <Check size={11} style={{ color: 'var(--mx-ok-text)' }} />
            ) : (
              <Copy size={11} />
            )}
          </button>
          <span>{formatDateTimeShort(item.raw.created_at)}</span>
        </div>
      </div>

      {/* Human Conclusion Header Strip (skipped when short single-line body matches headline identically) */}
      {!isRedundant && !isMutedNoise && (
        <div
          className="mb-1.5 px-2.5 py-1 rounded-[4px] border-l-2 text-[12.5px] font-semibold leading-[1.45] break-words"
          style={{
            backgroundColor: 'var(--mx-surface-inset)',
            borderColor: tone.color,
            color: 'var(--mx-text-primary)',
          }}
        >
          {item.headline}
        </div>
      )}

      {/* Markdown Body with >8 lines or >480 chars collapsible wrapper */}
      <div className={isRedundant ? 'font-medium' : undefined}>
        {isLongPost && !bodyExpanded ? (
          <div>
            <div className="relative max-h-[136px] overflow-hidden rounded-[3px]">
              <SwarmMarkdownBody
                body={rawBody}
                seq={item.seq}
                onJumpSeq={onJumpSeq}
                onSelectMember={onSelectMember}
                defaultCollapsed={false}
              />
              <div
                className="pointer-events-none absolute inset-x-0 bottom-0 h-12"
                style={{
                  background: `linear-gradient(to bottom, transparent, ${cardSurfaceBg})`,
                }}
              />
            </div>
            <button
              type="button"
              onClick={() => setBodyExpanded(true)}
              className="mt-1.5 px-2 py-0.5 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90"
              style={{
                backgroundColor: 'var(--mx-surface-inset)',
                borderColor: 'var(--mx-border-default)',
                color: 'var(--mx-accent-text)',
              }}
            >
              <ChevronDown size={11} />
              <span>
                展开全文（{lineCount} 行 · {rawBody.length} 字）
              </span>
            </button>
          </div>
        ) : (
          <div>
            <SwarmMarkdownBody
              body={rawBody}
              seq={item.seq}
              onJumpSeq={onJumpSeq}
              onSelectMember={onSelectMember}
              defaultCollapsed={false}
            />
            {isLongPost && (
              <button
                type="button"
                onClick={() => setBodyExpanded(false)}
                className="mt-1.5 px-2 py-0.5 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90"
                style={{
                  backgroundColor: 'var(--mx-surface-inset)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-accent-text)',
                }}
              >
                <ChevronUp size={11} />
                <span>收起长文</span>
              </button>
            )}
          </div>
        )}
      </div>

      {/* Bottom Technical Evidence & #refs Strip */}
      {(item.evidence.length > 0 || uniqueRefs.length > 0) && (
        <div
          className="mt-2 pt-1.5 border-t flex flex-wrap items-center gap-1.5 mx-mono text-[10px]"
          style={{ borderColor: 'var(--mx-border-subtle)' }}
        >
          {item.evidence.map((chip, idx) => {
            const evKey = `ev-${item.seq}-${idx}`;
            const st = evidenceChipStyle(chip.kind);
            const copied = copiedKey === evKey;
            return (
              <button
                key={evKey}
                type="button"
                onClick={() => onCopy(evKey, chip.copyValue)}
                className="px-1.5 py-[1px] rounded-[3px] border inline-flex items-center gap-1 hover:opacity-85 transition-opacity max-w-full"
                style={{
                  backgroundColor: copied ? 'var(--mx-ok-tint)' : st.bg,
                  borderColor: copied ? 'rgb(var(--mx-ok-rgb) / 0.45)' : st.border,
                  color: copied ? 'var(--mx-ok-text)' : st.color,
                }}
                title={`点击复制: ${chip.copyValue}`}
              >
                {copied ? <Check size={10} /> : renderEvidenceIcon(chip.kind)}
                <span className="truncate">{copied ? '已复制' : chip.label}</span>
              </button>
            );
          })}

          {uniqueRefs.length > 0 && (
            <div className="flex flex-wrap items-center gap-1 ml-auto">
              {uniqueRefs.map((r) => (
                <button
                  key={`ref-${r}`}
                  type="button"
                  onClick={() => onJumpSeq(r)}
                  className="px-1.5 py-[1px] rounded-[2px] border hover:opacity-85"
                  style={{
                    backgroundColor: 'var(--mx-surface-inset)',
                    borderColor: 'var(--mx-border-subtle)',
                    color: 'var(--mx-accent-text)',
                  }}
                  title={`跳转至 #${r}`}
                >
                  跳转 #{r}
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
};

interface RoundAccordionCardProps {
  block: Extract<SwarmStreamBlock, { kind: 'round' }>;
  highlightedSeq: number | null;
  copiedKey: string | null;
  onJumpSeq: (seq: number) => void;
  onSelectMember: (member: string) => void;
  onQuoteReply: (author: string, seq: number) => void;
  onCopy: (key: string, text: string) => void;
}

const RoundAccordionCard: React.FC<RoundAccordionCardProps> = ({
  block,
  highlightedSeq,
  copiedKey,
  onJumpSeq,
  onSelectMember,
  onQuoteReply,
  onCopy,
}) => {
  const containsHighlight = useMemo(
    () => highlightedSeq != null && block.items.some((it) => it.seq === highlightedSeq),
    [block.items, highlightedSeq]
  );
  const [expanded, setExpanded] = useState<boolean>(containsHighlight);

  useEffect(() => {
    if (containsHighlight) {
      setExpanded(true);
    }
  }, [containsHighlight]);

  const outcomeTone = verdictToneStyle(block.outcomeVerdict);
  const shownParticipants = block.participants.slice(0, 5);
  const extraParticipantCount = Math.max(0, block.participants.length - shownParticipants.length);

  return (
    <div
      data-round-start={block.startSeq}
      data-round-end={block.endSeq}
      className="rounded-[5px] border overflow-hidden transition-colors"
      style={{
        backgroundColor: 'var(--mx-surface-raised)',
        borderColor: containsHighlight ? 'var(--mx-accent)' : 'var(--mx-border-default)',
      }}
    >
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        className="w-full px-3 py-2 text-left flex flex-col gap-1.5 hover:opacity-95 transition-opacity"
        aria-expanded={expanded}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5 min-w-0">
            <span style={{ color: 'var(--mx-text-tertiary)' }} className="shrink-0">
              {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
            </span>
            <span
              className="text-[12px] font-semibold"
              style={{ color: 'var(--mx-text-primary)' }}
            >
              {block.title}
            </span>
            <span
              className="mx-mono text-[10px] px-1.5 py-[0.5px] rounded-[3px] border"
              style={{
                backgroundColor: 'var(--mx-surface-inset)',
                borderColor: 'var(--mx-border-subtle)',
                color: 'var(--mx-text-secondary)',
              }}
            >
              {block.items.length} 条交互
            </span>
            <span
              className="mx-mono text-[10px] px-1.5 py-[0.5px] rounded-[3px] border font-semibold"
              style={{
                backgroundColor: outcomeTone.bg,
                borderColor: outcomeTone.border,
                color: outcomeTone.color,
              }}
            >
              {block.outcomeLabel}
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-1">
            {shownParticipants.map((p) => (
              <span
                key={`part-${p}`}
                className="mx-mono text-[10px] px-1.5 py-[0.5px] rounded-[2px] border"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: 'var(--mx-border-subtle)',
                  color: 'var(--mx-text-secondary)',
                }}
              >
                @{p}
              </span>
            ))}
            {extraParticipantCount > 0 && (
              <span
                className="mx-mono text-[10px] px-1 py-[0.5px]"
                style={{ color: 'var(--mx-text-tertiary)' }}
              >
                +{extraParticipantCount}
              </span>
            )}
          </div>
        </div>

        <div
          className="pl-5 text-[11.5px] truncate w-full"
          style={{ color: 'var(--mx-text-secondary)' }}
          title={block.outcomeHeadline}
        >
          结论：{block.outcomeHeadline}
        </div>
      </button>

      {expanded && (
        <div
          className="px-3 pb-2.5 pt-1 border-t"
          style={{
            backgroundColor: 'var(--mx-bg-canvas)',
            borderColor: 'var(--mx-border-subtle)',
          }}
        >
          <div
            className="ml-2 pl-3 border-l-2 space-y-2 py-1"
            style={{ borderColor: 'rgb(var(--mx-accent-rgb) / 0.28)' }}
          >
            {block.items.map((item) => (
              <ReadablePostCard
                key={item.seq}
                item={item}
                highlightedSeq={highlightedSeq}
                copiedKey={copiedKey}
                nested
                onJumpSeq={onJumpSeq}
                onSelectMember={onSelectMember}
                onQuoteReply={onQuoteReply}
                onCopy={onCopy}
              />
            ))}
          </div>
          <div className="mt-1.5 flex justify-end">
            <button
              type="button"
              onClick={() => setExpanded(false)}
              className="px-2 py-0.5 rounded-[3px] border mx-mono text-[10px] inline-flex items-center gap-1 hover:opacity-90"
              style={{
                backgroundColor: 'var(--mx-surface)',
                borderColor: 'var(--mx-border-subtle)',
                color: 'var(--mx-text-secondary)',
              }}
            >
              <ChevronUp size={11} />
              <span>
                收起回合 #{block.startSeq}–#{block.endSeq}
              </span>
            </button>
          </div>
        </div>
      )}
    </div>
  );
};

export interface SwarmReadableStreamListProps {
  blocks: SwarmStreamBlock[];
  highlightedSeq: number | null;
  copiedKey: string | null;
  pairFilter: SwarmPairFilter | null;
  groupRounds: boolean;
  onToggleGroupRounds: () => void;
  onClearPairFilter: () => void;
  onJumpSeq: (seq: number) => void;
  onSelectMember: (member: string) => void;
  onQuoteReply: (author: string, seq: number) => void;
  onCopy: (key: string, text: string) => void;
}

export const SwarmReadableStreamList: React.FC<SwarmReadableStreamListProps> = ({
  blocks,
  highlightedSeq,
  copiedKey,
  pairFilter,
  groupRounds,
  onToggleGroupRounds,
  onClearPairFilter,
  onJumpSeq,
  onSelectMember,
  onQuoteReply,
  onCopy,
}) => {
  const roundCount = useMemo(
    () => blocks.filter((b) => b.kind === 'round').length,
    [blocks]
  );

  return (
    <div className="space-y-2.5">
      {/* Compact Stream Status Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          {pairFilter ? (
            <div
              className="px-2.5 py-1 rounded-[4px] border mx-mono text-[11px] inline-flex items-center gap-2"
              style={{
                backgroundColor: 'var(--mx-accent-tint)',
                borderColor: 'rgb(var(--mx-accent-rgb) / 0.42)',
                color: 'var(--mx-accent-text)',
              }}
            >
              <ArrowRightLeft size={12} className="shrink-0" />
              <span>
                对话边过滤中: @{pairFilter.a} ↔ @{pairFilter.b}
              </span>
              <button
                type="button"
                onClick={onClearPairFilter}
                className="pl-1.5 border-l inline-flex items-center gap-0.5 hover:opacity-80 font-semibold"
                style={{
                  borderColor: 'rgb(var(--mx-accent-rgb) / 0.35)',
                  color: 'var(--mx-text-primary)',
                }}
              >
                <X size={11} />
                <span>清除过滤</span>
              </button>
            </div>
          ) : (
            <span className="mx-mono text-[10.5px]" style={{ color: 'var(--mx-text-tertiary)' }}>
              {roundCount > 0
                ? `已聚合 ${roundCount} 个历史交互回合（展开或跳转 #seq 自动展开）`
                : `共 ${blocks.length} 条展示单元`}
            </span>
          )}
        </div>

        <div
          className="h-7 p-0.5 rounded-[4px] border inline-flex items-center mx-mono text-[10.5px] shrink-0"
          style={{
            backgroundColor: 'var(--mx-surface-inset)',
            borderColor: 'var(--mx-border-default)',
          }}
        >
          <button
            type="button"
            onClick={() => {
              if (!groupRounds) onToggleGroupRounds();
            }}
            className="h-full px-2 rounded-[3px] inline-flex items-center gap-1 transition-colors"
            style={{
              backgroundColor: groupRounds ? 'var(--mx-accent-tint)' : 'transparent',
              color: groupRounds ? 'var(--mx-accent-text)' : 'var(--mx-text-secondary)',
            }}
          >
            <Layers size={11} />
            <span>聚合往返回合</span>
          </button>
          <button
            type="button"
            onClick={() => {
              if (groupRounds) onToggleGroupRounds();
            }}
            className="h-full px-2 rounded-[3px] inline-flex items-center gap-1 transition-colors"
            style={{
              backgroundColor: !groupRounds ? 'var(--mx-accent-tint)' : 'transparent',
              color: !groupRounds ? 'var(--mx-accent-text)' : 'var(--mx-text-secondary)',
            }}
          >
            <List size={11} />
            <span>逐楼平铺</span>
          </button>
        </div>
      </div>

      {/* Blocks Stream */}
      {blocks.length === 0 ? (
        <div
          className="p-6 rounded-[5px] border text-center mx-mono text-[12px] space-y-2"
          style={{
            backgroundColor: 'var(--mx-surface)',
            borderColor: 'var(--mx-border-subtle)',
            color: 'var(--mx-text-tertiary)',
          }}
        >
          <div>当前筛选条件下暂无匹配消息</div>
          {pairFilter && (
            <button
              type="button"
              onClick={onClearPairFilter}
              className="px-2.5 py-1 rounded-[4px] border mx-mono text-[11px] hover:opacity-85"
              style={{
                backgroundColor: 'var(--mx-accent-tint)',
                borderColor: 'rgb(var(--mx-accent-rgb) / 0.40)',
                color: 'var(--mx-accent-text)',
              }}
            >
              清除对话边过滤
            </button>
          )}
        </div>
      ) : (
        <div className="space-y-2">
          {blocks.map((block) =>
            block.kind === 'round' ? (
              <RoundAccordionCard
                key={block.id}
                block={block}
                highlightedSeq={highlightedSeq}
                copiedKey={copiedKey}
                onJumpSeq={onJumpSeq}
                onSelectMember={onSelectMember}
                onQuoteReply={onQuoteReply}
                onCopy={onCopy}
              />
            ) : (
              <ReadablePostCard
                key={block.id}
                item={block.item}
                highlightedSeq={highlightedSeq}
                copiedKey={copiedKey}
                onJumpSeq={onJumpSeq}
                onSelectMember={onSelectMember}
                onQuoteReply={onQuoteReply}
                onCopy={onCopy}
              />
            )
          )}
        </div>
      )}
    </div>
  );
};
