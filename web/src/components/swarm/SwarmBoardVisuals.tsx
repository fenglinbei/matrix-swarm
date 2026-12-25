import React, { useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronUp,
  Columns,
  Copy,
  EyeOff,
  FileCode,
  Filter,
  GitBranch,
  GitCommitHorizontal,
  GitMerge,
  LayoutList,
  Link2,
  MessageSquarePlus,
  Play,
  Search,
  Sparkles,
  X,
} from 'lucide-react';
import type {
  AiQuotaNodeBinding,
  AiQuotaRoleRecommendation,
  SwarmCoordinatorPresence,
  SwarmDetailResponse,
  SwarmMember,
  SwarmMessage,
  SwarmSummary,
} from '../../types/telemetry';
import { formatDateTimeShort } from '../../utils/format';
import { resolveMemberWorkspaceTarget } from '../../utils/ideDeepLink';
import { IdeOpenMenu } from './IdeOpenMenu';
import { familyBadgeStyle } from './SwarmDiffDrawer';
import { resolveMemberTier } from './swarmVisualEngine';

export type SwarmBoardViewMode = 'cockpit' | 'timeline' | 'kanban';
export type SwarmTagFilter = 'all' | 'milestones' | 'briefs' | 'alerts' | 'peers';

/* ============================================================================
 * 1. 零依赖安全 GFM Markdown 富文本渲染器（支持表格、代码块一键复制、标题、列表、#seq 与 @mention 联动）
 * ========================================================================== */

interface InlineRenderContext {
  onJumpSeq: (seq: number) => void;
  onSelectMember?: (member: string) => void;
}

function renderInlineTokens(text: string, ctx: InlineRenderContext, keyPrefix: string): React.ReactNode[] {
  // 匹配 `code`, **bold**, #123, @member / @#channel
  const tokenRe = /(`[^`\n]+`|\*\*[^*\n]+\*\*|(?:^|(?<=\s)|(?<=[([{,;]))#\d+\b|(?:^|(?<=\s)|(?<=[([{,;]))@#?[a-z0-9][a-z0-9_-]{0,23}\b)/gi;
  const parts: React.ReactNode[] = [];
  let lastIdx = 0;
  let match: RegExpExecArray | null;
  let idx = 0;

  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIdx) {
      parts.push(text.slice(lastIdx, match.index));
    }
    const raw = match[0];
    const k = `${keyPrefix}-i-${idx++}`;

    if (raw.startsWith('`') && raw.endsWith('`') && raw.length >= 2) {
      parts.push(
        <code
          key={k}
          className="mx-mono text-[11.5px] px-1.5 py-[0.5px] rounded-[3px] border"
          style={{
            backgroundColor: 'var(--mx-surface-inset)',
            borderColor: 'var(--mx-border-subtle)',
            color: 'var(--mx-accent-text)',
          }}
        >
          {raw.slice(1, -1)}
        </code>
      );
    } else if (raw.startsWith('**') && raw.endsWith('**') && raw.length >= 4) {
      parts.push(
        <strong key={k} className="font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
          {renderInlineTokens(raw.slice(2, -2), ctx, k)}
        </strong>
      );
    } else if (raw.startsWith('#')) {
      const seqNum = parseInt(raw.slice(1), 10);
      if (!Number.isNaN(seqNum) && seqNum > 0) {
        parts.push(
          <button
            key={k}
            type="button"
            onClick={() => ctx.onJumpSeq(seqNum)}
            className="mx-mono text-[11px] px-1.5 py-[0.5px] mx-[1px] rounded-[3px] border inline-flex items-center hover:opacity-85 transition-opacity"
            style={{
              backgroundColor: 'var(--mx-accent-tint)',
              borderColor: 'rgb(var(--mx-accent-rgb) / 0.35)',
              color: 'var(--mx-accent-text)',
            }}
            title={`跳转至黑板 #${seqNum}`}
          >
            {raw}
          </button>
        );
      } else {
        parts.push(raw);
      }
    } else if (raw.startsWith('@')) {
      const mName = raw.replace(/^@#?/, '').toLowerCase();
      const isBroadcastAll = mName === 'all' && !raw.startsWith('@#');
      parts.push(
        <button
          key={k}
          type="button"
          onClick={() => ctx.onSelectMember?.(isBroadcastAll ? '' : mName)}
          className="mx-mono text-[11px] px-1.5 py-[0.5px] mx-[1px] rounded-[3px] font-medium inline-flex items-center hover:opacity-85"
          style={{
            backgroundColor: isBroadcastAll
              ? 'var(--mx-warn-tint)'
              : 'var(--mx-surface-raised)',
            color: isBroadcastAll ? 'var(--mx-warn-text)' : 'var(--mx-text-primary)',
            border: '1px solid var(--mx-border-default)',
          }}
          title={
            isBroadcastAll
              ? '全员广播 @all（点击显示全员消息）'
              : `点击按 ${raw} 筛选或关联`
          }
        >
          {raw}
        </button>
      );
    } else {
      parts.push(raw);
    }
    lastIdx = match.index + raw.length;
  }

  if (lastIdx < text.length) {
    parts.push(text.slice(lastIdx));
  }
  return parts;
}

function parseTableRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, '').replace(/\|$/, '');
  return trimmed.split('|').map((c) => c.trim());
}

function isTableSeparator(line: string): boolean {
  return /^\s*\|?(\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$/.test(line);
}

export interface SwarmMarkdownBodyProps {
  body: string;
  seq: number;
  onJumpSeq: (seq: number) => void;
  onSelectMember?: (member: string) => void;
  defaultCollapsed?: boolean;
}

export const SwarmMarkdownBody: React.FC<SwarmMarkdownBodyProps> = ({
  body,
  seq,
  onJumpSeq,
  onSelectMember,
  defaultCollapsed = true,
}) => {
  const lines = useMemo(() => (body || '').split('\n'), [body]);
  const isLong = lines.length > 18 || (body || '').length > 1050;
  const [expanded, setExpanded] = useState<boolean>(!defaultCollapsed || !isLong);
  const [copiedIdx, setCopiedIdx] = useState<number | null>(null);

  const activeLines = expanded || !isLong ? lines : lines.slice(0, 13);

  const blocks = useMemo(() => {
    const out: React.ReactNode[] = [];
    const ctx: InlineRenderContext = { onJumpSeq, onSelectMember };
    let i = 0;

    while (i < activeLines.length) {
      const line = activeLines[i];

      // 1. Fenced code block ```
      if (line.trimStart().startsWith('```')) {
        const lang = line.trim().slice(3).trim();
        const codeLines: string[] = [];
        const startIdx = i;
        i++;
        while (i < activeLines.length && !activeLines[i].trimStart().startsWith('```')) {
          codeLines.push(activeLines[i]);
          i++;
        }
        if (i < activeLines.length) i++;
        const codeText = codeLines.join('\n');
        out.push(
          <div
            key={`code-${seq}-${startIdx}`}
            className="my-1.5 rounded-[4px] border overflow-hidden"
            style={{
              backgroundColor: 'var(--mx-terminal)',
              borderColor: 'var(--mx-border-default)',
            }}
          >
            <div
              className="px-2.5 py-1 border-b flex items-center justify-between mx-mono text-[10px]"
              style={{
                borderColor: 'var(--mx-terminal-border)',
                color: 'var(--mx-terminal-muted)',
              }}
            >
              <span>{lang || 'code'}</span>
              <button
                type="button"
                onClick={() => {
                  void navigator.clipboard.writeText(codeText);
                  setCopiedIdx(startIdx);
                  window.setTimeout(() => setCopiedIdx((c) => (c === startIdx ? null : c)), 1500);
                }}
                className="inline-flex items-center gap-1 hover:opacity-80"
                style={{ color: 'var(--mx-terminal-text)' }}
              >
                {copiedIdx === startIdx ? <Check size={11} /> : <Copy size={11} />}
                <span>{copiedIdx === startIdx ? '已复制' : '复制'}</span>
              </button>
            </div>
            <pre
              className="p-2.5 mx-mono text-[11.5px] leading-[1.5] overflow-x-auto"
              style={{ color: 'var(--mx-terminal-text)' }}
            >
              {codeText}
            </pre>
          </div>
        );
        continue;
      }

      // 2. Markdown GFM Table
      if (
        line.includes('|') &&
        i + 1 < activeLines.length &&
        isTableSeparator(activeLines[i + 1])
      ) {
        const headers = parseTableRow(line);
        const tblStart = i;
        i += 2;
        const rows: string[][] = [];
        while (i < activeLines.length && activeLines[i].includes('|') && activeLines[i].trim() !== '') {
          rows.push(parseTableRow(activeLines[i]));
          i++;
        }
        out.push(
          <div
            key={`tbl-${seq}-${tblStart}`}
            className="my-2 overflow-x-auto rounded-[4px] border"
            style={{ borderColor: 'var(--mx-border-default)' }}
          >
            <table className="w-full text-left border-collapse text-[11.5px]">
              <thead>
                <tr
                  style={{
                    backgroundColor: 'var(--mx-surface-inset)',
                    borderBottom: '1px solid var(--mx-border-default)',
                  }}
                >
                  {headers.map((h, hIdx) => (
                    <th
                      key={`th-${hIdx}`}
                      className="px-2.5 py-1.5 font-semibold whitespace-nowrap"
                      style={{ color: 'var(--mx-text-secondary)' }}
                    >
                      {renderInlineTokens(h, ctx, `th-${seq}-${tblStart}-${hIdx}`)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y" style={{ borderColor: 'var(--mx-border-subtle)' }}>
                {rows.map((r, rIdx) => (
                  <tr
                    key={`tr-${rIdx}`}
                    style={{
                      backgroundColor:
                        rIdx % 2 === 0 ? 'var(--mx-surface)' : 'var(--mx-surface-raised)',
                    }}
                  >
                    {headers.map((_, cIdx) => (
                      <td
                        key={`td-${cIdx}`}
                        className="px-2.5 py-1.5 align-top"
                        style={{ color: 'var(--mx-text-primary)' }}
                      >
                        {renderInlineTokens(r[cIdx] || '', ctx, `td-${seq}-${tblStart}-${rIdx}-${cIdx}`)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
        continue;
      }

      // 3. Headings (# .. ####)
      const hMatch = /^(#{1,4})\s+(.+)$/.exec(line);
      if (hMatch) {
        const level = hMatch[1].length;
        const sizeCls =
          level === 1
            ? 'text-[14px] font-bold mt-2 mb-1'
            : level === 2
            ? 'text-[13.5px] font-semibold mt-2 mb-1'
            : 'text-[12.5px] font-semibold mt-1.5 mb-0.5';
        out.push(
          <div key={`h-${seq}-${i}`} className={sizeCls} style={{ color: 'var(--mx-text-primary)' }}>
            {renderInlineTokens(hMatch[2], ctx, `h-${seq}-${i}`)}
          </div>
        );
        i++;
        continue;
      }

      // 4. Blockquote (> ...)
      if (line.trimStart().startsWith('>')) {
        const quoteLines: string[] = [];
        const qStart = i;
        while (i < activeLines.length && activeLines[i].trimStart().startsWith('>')) {
          quoteLines.push(activeLines[i].trimStart().replace(/^>\s?/, ''));
          i++;
        }
        out.push(
          <blockquote
            key={`q-${seq}-${qStart}`}
            className="my-1.5 pl-2.5 py-1 border-l-2 text-[12px] space-y-0.5"
            style={{
              borderColor: 'var(--mx-accent)',
              backgroundColor: 'var(--mx-surface-inset)',
              color: 'var(--mx-text-secondary)',
            }}
          >
            {quoteLines.map((ql, qi) => (
              <div key={qi}>{renderInlineTokens(ql, ctx, `q-${seq}-${qStart}-${qi}`)}</div>
            ))}
          </blockquote>
        );
        continue;
      }

      // 5. Lists (- / * / 1.)
      if (/^\s*(?:[-*]|\d+\.)\s+/.test(line)) {
        const listItems: Array<{ bullet: string; text: string; indent: number }> = [];
        const lStart = i;
        while (i < activeLines.length && /^\s*(?:[-*]|\d+\.)\s+/.test(activeLines[i])) {
          const m = /^(\s*)([-*]|\d+\.)\s+(.*)$/.exec(activeLines[i]);
          if (m) {
            listItems.push({
              indent: Math.min(3, Math.floor(m[1].length / 2)),
              bullet: m[2],
              text: m[3],
            });
          }
          i++;
        }
        out.push(
          <ul key={`ul-${seq}-${lStart}`} className="my-1 space-y-1 text-[12.5px]">
            {listItems.map((li, liIdx) => (
              <li
                key={liIdx}
                className="flex items-start gap-1.5 leading-[1.55]"
                style={{ paddingLeft: `${li.indent * 12}px`, color: 'var(--mx-text-primary)' }}
              >
                <span
                  className="mx-mono text-[11px] shrink-0 mt-[2px]"
                  style={{ color: 'var(--mx-accent-text)' }}
                >
                  {li.bullet === '-' || li.bullet === '*' ? '•' : li.bullet}
                </span>
                <span className="min-w-0 break-words">
                  {renderInlineTokens(li.text, ctx, `li-${seq}-${lStart}-${liIdx}`)}
                </span>
              </li>
            ))}
          </ul>
        );
        continue;
      }

      // 6. Blank line
      if (line.trim() === '') {
        out.push(<div key={`br-${seq}-${i}`} className="h-1.5" />);
        i++;
        continue;
      }

      // 7. Standard paragraph line
      out.push(
        <div
          key={`p-${seq}-${i}`}
          className="text-[12.5px] leading-[1.58] break-words"
          style={{ color: 'var(--mx-text-primary)' }}
        >
          {renderInlineTokens(line, ctx, `p-${seq}-${i}`)}
        </div>
      );
      i++;
    }

    return out;
  }, [activeLines, copiedIdx, onJumpSeq, onSelectMember, seq]);

  return (
    <div>
      <div className="space-y-0.5">{blocks}</div>
      {isLong && (
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="mt-1.5 px-2 py-0.5 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1 hover:opacity-90"
          style={{
            backgroundColor: 'var(--mx-surface-inset)',
            borderColor: 'var(--mx-border-subtle)',
            color: 'var(--mx-accent-text)',
          }}
        >
          {expanded ? (
            <>
              <ChevronUp size={11} />
              <span>收起长帖</span>
            </>
          ) : (
            <>
              <ChevronDown size={11} />
              <span>展开全文（共 {lines.length} 行）</span>
            </>
          )}
        </button>
      )}
    </div>
  );
};

/* ============================================================================
 * 2. 顶部可视化流水线拓扑条 (Visual Workgroup Pipeline Strip)
 * ========================================================================== */

export interface SwarmPipelineStripProps {
  members: SwarmMember[];
  selectedMemberFilter: string;
  onSelectMemberFilter: (name: string) => void;
  onInspectMember: (name: string) => void;
  quotaByNodeProv: Record<string, number | null>;
}

export const SwarmPipelineStrip: React.FC<SwarmPipelineStripProps> = ({
  members,
  selectedMemberFilter,
  onSelectMemberFilter,
  onInspectMember,
  quotaByNodeProv,
}) => {
  const live = members.filter((m) => m.state !== 'killed');
  const peers = live.filter((m) => resolveMemberTier(m) === 0);
  const executors = live.filter((m) => resolveMemberTier(m) === 1);
  const verifiers = live.filter((m) => resolveMemberTier(m) === 2);

  const renderChip = (m: SwarmMember) => {
    const fam = familyBadgeStyle(m.model_family);
    const active = selectedMemberFilter === m.name;
    const prov = (m.provider_model || m.agent_kind).split('/')[0].toLowerCase();
    const qPct = quotaByNodeProv[`${m.node_id}:${prov}`];
    const isWorking = m.state === 'working' || m.state === 'spawning' || m.state === 'merging';
    const isBlocked = m.state === 'blocked' || Boolean(m.block_reason);
    const isExternalPeer =
      resolveMemberTier(m) === 0 && m.driver === 'attach' && m.name !== 'coordinator';

    return (
      <div
        key={m.name}
        className="px-2 py-1 rounded-[4px] border inline-flex items-center gap-1.5 mx-mono text-[11px] transition-colors"
        style={{
          backgroundColor: active ? 'var(--mx-accent-tint)' : 'var(--mx-surface-raised)',
          borderColor: active
            ? 'var(--mx-accent)'
            : isBlocked
            ? 'var(--mx-warn)'
            : 'var(--mx-border-subtle)',
        }}
      >
        <button
          type="button"
          onClick={() => onSelectMemberFilter(active ? '' : m.name)}
          className="inline-flex items-center gap-1.5 hover:opacity-90"
          title="点击按该成员筛选黑板消息"
        >
          <span
            className={`w-1.5 h-1.5 rounded-full shrink-0 ${isWorking ? 'animate-pulse' : ''}`}
            style={{
              backgroundColor: isBlocked
                ? 'var(--mx-warn)'
                : isWorking
                ? 'var(--mx-ok)'
                : isExternalPeer
                ? 'var(--mx-accent)'
                : 'var(--mx-text-tertiary)',
            }}
          />
          <span className="font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
            @{m.name}
          </span>
          <span
            className="text-[9.5px] px-1 rounded-[2px]"
            style={{ backgroundColor: fam.bg, color: fam.color }}
          >
            {isExternalPeer ? `外部会话·${fam.label}` : fam.label}
          </span>
          <span style={{ color: 'var(--mx-text-tertiary)' }}>{m.node_id}</span>
          {qPct != null && (
            <span
              className="text-[9.5px] px-1 rounded-[2px]"
              style={{
                backgroundColor:
                  qPct < 3
                    ? 'var(--mx-crit-tint)'
                    : qPct < 15
                    ? 'var(--mx-warn-tint)'
                    : 'var(--mx-surface-inset)',
                color:
                  qPct < 3
                    ? 'var(--mx-crit-text)'
                    : qPct < 15
                    ? 'var(--mx-warn-text)'
                    : 'var(--mx-text-secondary)',
              }}
            >
              {qPct.toFixed(0)}%
            </span>
          )}
        </button>
        {m.name !== 'coordinator' && (
          <button
            type="button"
            onClick={() => onInspectMember(m.name)}
            className="pl-1 border-l hover:opacity-80"
            style={{
              borderColor: 'var(--mx-border-subtle)',
              color: m.has_diff ? 'var(--mx-ok-text)' : 'var(--mx-text-tertiary)',
            }}
            title="打开切片 Diff 与终端日志"
          >
            <FileCode size={11} />
          </button>
        )}
      </div>
    );
  };

  return (
    <div
      className="px-3 py-2 rounded-[4px] border flex flex-wrap items-center gap-2 text-[11px]"
      style={{
        backgroundColor: 'var(--mx-surface)',
        borderColor: 'var(--mx-border-default)',
      }}
    >
      <span className="mx-mono uppercase tracking-wider text-[10px]" style={{ color: 'var(--mx-text-tertiary)' }}>
        工作群拓扑:
      </span>
      <div className="flex flex-wrap items-center gap-1.5">
        {peers.map(renderChip)}
      </div>
      {executors.length > 0 && (
        <>
          <span className="mx-mono" style={{ color: 'var(--mx-text-tertiary)' }}>
            ──▶
          </span>
          <div className="flex flex-wrap items-center gap-1.5">{executors.map(renderChip)}</div>
        </>
      )}
      {verifiers.length > 0 && (
        <>
          <span className="mx-mono" style={{ color: 'var(--mx-text-tertiary)' }}>
            ──▶
          </span>
          <div className="flex flex-wrap items-center gap-1.5">{verifiers.map(renderChip)}</div>
        </>
      )}
      {selectedMemberFilter && (
        <button
          type="button"
          onClick={() => onSelectMemberFilter('')}
          className="ml-auto px-2 py-0.5 rounded-[3px] mx-mono text-[10.5px] inline-flex items-center gap-1"
          style={{
            backgroundColor: 'var(--mx-accent-tint)',
            color: 'var(--mx-accent-text)',
          }}
        >
          <span>筛选中: @{selectedMemberFilter}</span>
          <X size={11} />
        </button>
      )}
    </div>
  );
};

/* ============================================================================
 * 3. 黑板多维筛选、搜索与静音巡检折叠栏 (SwarmFilterToolbar)
 * ========================================================================== */

export interface SwarmFilterToolbarProps {
  searchQuery: string;
  onSearchChange: (q: string) => void;
  tagFilter: SwarmTagFilter;
  onTagFilterChange: (f: SwarmTagFilter) => void;
  memberFilter: string;
  onMemberFilterChange: (m: string) => void;
  hideStallNoise: boolean;
  onToggleHideStallNoise: () => void;
  hiddenStallCount: number;
  members: SwarmMember[];
  totalCount: number;
  shownCount: number;
}

export const SwarmFilterToolbar: React.FC<SwarmFilterToolbarProps> = ({
  searchQuery,
  onSearchChange,
  tagFilter,
  onTagFilterChange,
  memberFilter,
  onMemberFilterChange,
  hideStallNoise,
  onToggleHideStallNoise,
  hiddenStallCount,
  members,
  totalCount,
  shownCount,
}) => {
  const pills: Array<{ id: SwarmTagFilter; label: string }> = [
    { id: 'all', label: '全部' },
    { id: 'milestones', label: '里程碑 [checkpoint/done]' },
    { id: 'briefs', label: '任务书 Brief' },
    { id: 'peers', label: '主控/外部会话' },
    { id: 'alerts', label: '告警/阻塞' },
  ];

  return (
    <div
      className="px-3 py-2 border-b space-y-1.5"
      style={{
        backgroundColor: 'var(--mx-surface-inset)',
        borderColor: 'var(--mx-border-subtle)',
      }}
    >
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative flex-1 min-w-[180px]">
          <Search
            size={12}
            className="absolute left-2.5 top-1/2 -translate-y-1/2"
            style={{ color: 'var(--mx-text-tertiary)' }}
          />
          <input
            type="text"
            value={searchQuery}
            onChange={(e) => onSearchChange(e.target.value)}
            placeholder="搜索黑板关键词、#seq 编号、文件名或 @成员..."
            className="w-full h-7 pl-7 pr-6 rounded-[3px] border text-[11.5px] focus:outline-none"
            style={{
              backgroundColor: 'var(--mx-surface)',
              borderColor: 'var(--mx-border-default)',
              color: 'var(--mx-text-primary)',
            }}
          />
          {searchQuery && (
            <button
              type="button"
              onClick={() => onSearchChange('')}
              className="absolute right-2 top-1/2 -translate-y-1/2"
              style={{ color: 'var(--mx-text-tertiary)' }}
            >
              <X size={11} />
            </button>
          )}
        </div>

        <select
          value={memberFilter}
          onChange={(e) => onMemberFilterChange(e.target.value)}
          className="h-7 px-2 rounded-[3px] border mx-mono text-[11px]"
          style={{
            backgroundColor: 'var(--mx-surface)',
            borderColor: 'var(--mx-border-default)',
            color: 'var(--mx-text-secondary)',
          }}
        >
          <option value="">全部成员</option>
          {members.map((m) => (
            <option key={m.name} value={m.name}>
              @{m.name} ({m.role})
            </option>
          ))}
        </select>

        <button
          type="button"
          onClick={onToggleHideStallNoise}
          className="h-7 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1"
          style={{
            backgroundColor: hideStallNoise ? 'var(--mx-accent-tint)' : 'var(--mx-surface)',
            borderColor: hideStallNoise ? 'var(--mx-accent)' : 'var(--mx-border-default)',
            color: hideStallNoise ? 'var(--mx-accent-text)' : 'var(--mx-text-tertiary)',
          }}
          title="自动折叠系统 90s [stall] 静默巡检通知，让讨论流保持清爽"
        >
          <EyeOff size={11} />
          <span>折叠巡检{hiddenStallCount > 0 ? ` (${hiddenStallCount})` : ''}</span>
        </button>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-1.5">
        <div className="flex flex-wrap items-center gap-1 mx-mono text-[10.5px]">
          <Filter size={10} style={{ color: 'var(--mx-text-tertiary)' }} />
          {pills.map((p) => {
            const active = tagFilter === p.id;
            return (
              <button
                key={p.id}
                type="button"
                onClick={() => onTagFilterChange(p.id)}
                className="px-2 py-[1.5px] rounded-[3px] transition-colors"
                style={{
                  backgroundColor: active ? 'var(--mx-accent-tint)' : 'transparent',
                  color: active ? 'var(--mx-accent-text)' : 'var(--mx-text-secondary)',
                  border: active ? '1px solid rgb(var(--mx-accent-rgb) / 0.35)' : '1px solid transparent',
                }}
              >
                {p.label}
              </button>
            );
          })}
        </div>
        <span className="mx-mono text-[10px]" style={{ color: 'var(--mx-text-tertiary)' }}>
          显示 {shownCount} / {totalCount} 条
        </span>
      </div>
    </div>
  );
};

/* ============================================================================
 * 4. 四列可视化阶段看板视图 (SwarmVisualKanban)
 * ========================================================================== */

export interface SwarmVisualKanbanProps {
  detail: SwarmDetailResponse;
  quotaByNodeProv: Record<string, number | null>;
  onInspectMember: (name: string) => void;
  onMemberAction: (
    memberName: string,
    action: 'wake' | 'stop' | 'kill' | 'switch_model' | 'refresh_diff' | 'approve_merge' | 'clear_block',
    extra?: { provider_model?: string; force?: boolean }
  ) => void;
  onJumpToPostInStream: (seq: number) => void;
  onMentionInStream: (name: string) => void;
  onOpenJoinModal: () => void;
  onOpenAddWorker: () => void;
  onPromoteToCoordinator?: (member: SwarmMember) => void;
  busyPromote?: boolean;
  onToast?: (msg: string, tone?: 'info' | 'ok' | 'warn' | 'crit') => void;
}

export const SwarmVisualKanban: React.FC<SwarmVisualKanbanProps> = ({
  detail,
  quotaByNodeProv,
  onInspectMember,
  onMemberAction,
  onJumpToPostInStream,
  onMentionInStream,
  onOpenJoinModal,
  onOpenAddWorker,
  onPromoteToCoordinator,
  busyPromote = false,
  onToast,
}) => {
  const notify = (msg: string, tone?: 'info' | 'ok' | 'warn' | 'crit') => {
    onToast?.(msg, tone);
  };
  const isCompletedSwarm =
    detail.swarm.status === 'completed' || detail.swarm.status === 'archived';
  const liveMembers = detail.members.filter((m) => m.state !== 'killed');

  const latestPostByAuthor = useMemo(() => {
    const map: Record<string, SwarmMessage> = {};
    for (const msg of detail.messages) {
      map[msg.author] = msg;
    }
    return map;
  }, [detail.messages]);

  // 四泳道智能归类（优先按功能角色判定，已结项工作群不把历史残留状态误标为活跃阻塞或执行中）
  const isTier0Peer = (m: SwarmMember) => resolveMemberTier(m) === 0;
  const lanePeers = isCompletedSwarm
    ? detail.members.filter((m) => isTier0Peer(m))
    : liveMembers.filter(
        (m) =>
          isTier0Peer(m) ||
          (m.state === 'waiting' && !m.has_diff && !m.block_reason && !m.merged_commit)
      );
  const laneExecuting = isCompletedSwarm
    ? []
    : liveMembers.filter(
        (m) =>
          !isTier0Peer(m) &&
          (m.state === 'working' || m.state === 'spawning' || m.state === 'merging')
      );
  const laneReviewBlocked = isCompletedSwarm
    ? []
    : liveMembers.filter(
        (m) =>
          !isTier0Peer(m) &&
          m.state !== 'working' &&
          m.state !== 'spawning' &&
          m.state !== 'merging' &&
          (Boolean(m.block_reason) || m.state === 'blocked' || (m.has_diff && !m.merged_commit))
      );
  const mergedMembers = detail.members.filter((m) => Boolean(m.merged_commit));
  const completedArchivedWorkers = isCompletedSwarm
    ? detail.members.filter(
        (m) =>
          !isTier0Peer(m) &&
          !m.merged_commit &&
          (Boolean(latestPostByAuthor[m.name]) || m.has_diff || m.last_seen_seq > 0)
      )
    : [];
  const milestonePosts = useMemo(
    () =>
      [...detail.messages]
        .filter(
          (msg) =>
            msg.tag === '[done]' ||
            msg.tag === '[checkpoint]' ||
            msg.tag === '[merged]' ||
            msg.tag === '[epoch]' ||
            msg.seq === 1
        )
        .slice(-8)
        .reverse(),
    [detail.messages]
  );

  const renderKanbanMemberCard = (m: SwarmMember, laneTone: 'peer' | 'exec' | 'review') => {
    const fam = familyBadgeStyle(m.model_family);
    const prov = (m.provider_model || m.agent_kind).split('/')[0].toLowerCase();
    const qPct = quotaByNodeProv[`${m.node_id}:${prov}`];
    const lastMsg = latestPostByAuthor[m.name];
    const isExternalPeer = isTier0Peer(m) && m.driver === 'attach' && m.name !== 'coordinator';
    const showActiveBlock = !isCompletedSwarm && Boolean(m.block_reason || m.state === 'blocked');
    const resolvedFilesCount =
      m.diff_stat?.files_count ??
      (m.diff_stat as { files_changed?: number } | undefined)?.files_changed ??
      m.diff_stat?.files?.length ??
      0;

    return (
      <div
        key={m.name}
        className="p-3 rounded-[4px] border space-y-2 transition-colors"
        style={{
          backgroundColor: 'var(--mx-surface-raised)',
          borderColor:
            laneTone === 'review' && showActiveBlock
              ? 'var(--mx-warn)'
              : laneTone === 'exec'
              ? 'rgb(var(--mx-ok-rgb) / 0.45)'
              : 'var(--mx-border-subtle)',
        }}
      >
        <div className="flex items-center justify-between gap-1.5">
          <div className="flex items-center gap-1.5 min-w-0">
            <span className="mx-mono text-[12.5px] font-semibold truncate" style={{ color: 'var(--mx-text-primary)' }}>
              @{m.name}
            </span>
            <span
              className="mx-mono text-[9.5px] px-1.5 py-[0.5px] rounded-[2px] font-semibold shrink-0"
              style={{ backgroundColor: fam.bg, color: fam.color }}
            >
              {isExternalPeer ? `外部接入·${fam.label}` : fam.label}
            </span>
          </div>
          <span
            className="mx-mono text-[9.5px] px-1.5 py-[0.5px] rounded-[2px] shrink-0"
            style={{
              backgroundColor:
                laneTone === 'exec'
                  ? 'var(--mx-ok-tint)'
                  : showActiveBlock
                  ? 'var(--mx-warn-tint)'
                  : 'var(--mx-surface-inset)',
              color:
                laneTone === 'exec'
                  ? 'var(--mx-ok-text)'
                  : showActiveBlock
                  ? 'var(--mx-warn-text)'
                  : 'var(--mx-text-secondary)',
            }}
          >
            {isCompletedSwarm
              ? `已结项 · ${m.role}`
              : m.block_reason
              ? `BLOCKED·${m.block_reason.toUpperCase()}`
              : m.role}
          </span>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-1 mx-mono text-[10.5px]" style={{ color: 'var(--mx-text-tertiary)' }}>
          <span className="truncate">
            {m.node_id} · {m.driver} · {m.provider_model || m.agent_kind}
          </span>
          <div className="flex items-center gap-1 shrink-0">
            {!isCompletedSwarm && m.name === 'coordinator' && detail.coordinator_presence && (
              <span
                className="mx-mono text-[9.5px] px-1.5 py-[0.5px] rounded-[2px]"
                style={{
                  backgroundColor:
                    detail.coordinator_presence.pending_attach || !detail.coordinator_presence.is_online
                      ? 'var(--mx-warn-tint)'
                      : 'var(--mx-ok-tint)',
                  color:
                    detail.coordinator_presence.pending_attach || !detail.coordinator_presence.is_online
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
            {!isCompletedSwarm && qPct != null && (
              <span
                className="px-1.5 py-[0.5px] rounded-[2px]"
                style={{
                  backgroundColor: qPct < 3 ? 'var(--mx-crit-tint)' : 'var(--mx-surface-inset)',
                  color:
                    qPct < 3
                      ? 'var(--mx-crit-text)'
                      : qPct < 15
                      ? 'var(--mx-warn-text)'
                      : 'var(--mx-ok-text)',
                }}
              >
                额度 {qPct.toFixed(1)}%
              </span>
            )}
          </div>
        </div>

        {m.owned_paths.length > 0 && (
          <div className="flex flex-wrap gap-1 mx-mono text-[10px]">
            {m.owned_paths.map((p) => (
              <span
                key={p}
                className="px-1.5 py-[1px] rounded-[2px]"
                style={{
                  backgroundColor: 'var(--mx-surface-inset)',
                  color: 'var(--mx-text-secondary)',
                }}
              >
                {p}
              </span>
            ))}
          </div>
        )}

        {(m.has_diff || resolvedFilesCount > 0) && (
          <div className="flex items-center justify-between mx-mono text-[10.5px] px-2 py-1 rounded-[3px]" style={{ backgroundColor: 'var(--mx-surface-inset)' }}>
            <span className="inline-flex items-center gap-1" style={{ color: 'var(--mx-text-secondary)' }}>
              <GitBranch size={11} />
              <span>{resolvedFilesCount} 文件</span>
            </span>
            <span>
              <span style={{ color: 'var(--mx-ok-text)' }}>+{m.diff_stat.insertions ?? 0}</span>{' '}
              <span style={{ color: 'var(--mx-crit-text)' }}>-{m.diff_stat.deletions ?? 0}</span>
            </span>
          </div>
        )}

        {lastMsg && (
          <button
            type="button"
            onClick={() => onJumpToPostInStream(lastMsg.seq)}
            className="w-full text-left p-2 rounded-[3px] border text-[11px] hover:opacity-90"
            style={{
              backgroundColor: 'var(--mx-surface)',
              borderColor: 'var(--mx-border-subtle)',
              color: 'var(--mx-text-secondary)',
            }}
          >
            <div className="mx-mono text-[10px] mb-0.5 flex items-center justify-between" style={{ color: 'var(--mx-accent-text)' }}>
              <span>最新发言 #{lastMsg.seq} {lastMsg.tag || ''}</span>
              <span style={{ color: 'var(--mx-text-tertiary)' }}>{formatDateTimeShort(lastMsg.created_at)}</span>
            </div>
            <div className="line-clamp-2 break-words">{lastMsg.body.slice(0, 140)}</div>
          </button>
        )}

        {!lastMsg && m.log_tail.length > 0 && (
          <div
            className="p-1.5 rounded-[3px] mx-mono text-[10px] truncate"
            style={{ backgroundColor: 'var(--mx-terminal)', color: 'var(--mx-terminal-muted)' }}
          >
            {m.log_tail[m.log_tail.length - 1]}
          </div>
        )}

        <div className="pt-1 flex flex-wrap items-center gap-1.5 mx-mono text-[10.5px]">
          {!isCompletedSwarm && (
            <button
              type="button"
              onClick={() => onMentionInStream(m.name)}
              className="h-6 px-2 rounded-[3px] border hover:opacity-90"
              style={{
                backgroundColor: 'var(--mx-surface)',
                borderColor: 'var(--mx-border-default)',
                color: 'var(--mx-text-primary)',
              }}
            >
              @派活
            </button>
          )}
          {!isCompletedSwarm &&
            m.name !== 'coordinator' &&
            m.driver === 'attach' &&
            detail.swarm.status === 'active' &&
            onPromoteToCoordinator && (
              <button
                type="button"
                disabled={busyPromote}
                onClick={() => onPromoteToCoordinator(m)}
                className="h-6 px-2 rounded-[3px] border inline-flex items-center gap-1 hover:opacity-90 disabled:opacity-50 disabled:cursor-not-allowed"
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
          {m.name !== 'coordinator' && (
            <button
              type="button"
              onClick={() => onInspectMember(m.name)}
              className="h-6 px-2 rounded-[3px] border inline-flex items-center gap-1 hover:opacity-90"
              style={{
                backgroundColor: 'var(--mx-surface)',
                borderColor: 'var(--mx-border-default)',
                color: 'var(--mx-text-secondary)',
              }}
            >
              <FileCode size={10} />
              <span>Diff/日志</span>
            </button>
          )}
          <IdeOpenMenu
            target={resolveMemberWorkspaceTarget(m, detail.swarm)}
            compact
            align="left"
            onToast={notify}
          />
          {!isCompletedSwarm && m.has_diff && !m.merged_commit && m.role === 'author' && (
            <button
              type="button"
              onClick={() => {
                if (m.out_of_scope_files.length > 0) {
                  onInspectMember(m.name);
                } else {
                  onMemberAction(m.name, 'approve_merge', { force: false });
                }
              }}
              className="h-6 px-2 rounded-[3px] border inline-flex items-center gap-1 hover:opacity-95"
              style={{
                backgroundColor:
                  m.out_of_scope_files.length > 0 ? 'var(--mx-warn-tint)' : 'var(--mx-ok-tint)',
                borderColor:
                  m.out_of_scope_files.length > 0 ? 'var(--mx-warn)' : 'var(--mx-ok)',
                color:
                  m.out_of_scope_files.length > 0
                    ? 'var(--mx-warn-text)'
                    : 'var(--mx-ok-text)',
              }}
              title={
                m.out_of_scope_files.length > 0
                  ? '存在越界文件，请先打开 Diff 抽屉核验后再确认合入'
                  : '无越界文件，直接批准合入'
              }
            >
              <GitMerge size={10} />
              <span>{m.out_of_scope_files.length > 0 ? '核验越界并合入' : '合入'}</span>
            </button>
          )}
          {!isCompletedSwarm &&
            m.driver !== 'attach' &&
            m.state !== 'working' &&
            m.name !== 'coordinator' && (
              <button
                type="button"
                onClick={() => onMemberAction(m.name, 'wake')}
                className="h-6 px-2 rounded-[3px] border inline-flex items-center gap-1 hover:opacity-90"
                style={{
                  backgroundColor: 'var(--mx-surface)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-accent-text)',
                }}
              >
                <Play size={10} />
                <span>唤醒</span>
              </button>
            )}
        </div>
      </div>
    );
  };

  return (
    <div className="space-y-3">
      {/* 智能额度路由建议横幅（仅活跃工作群展示） */}
      {!isCompletedSwarm && detail.quota_recommendations && detail.quota_recommendations.length > 0 && (
        <div
          className="p-3 rounded-[4px] border space-y-2"
          style={{
            backgroundColor: 'var(--mx-surface)',
            borderColor: 'var(--mx-border-default)',
          }}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 mx-mono text-[11.5px] font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
              <Sparkles size={13} style={{ color: 'var(--mx-accent-text)' }} />
              <span>当前工作群 · 实时额度感知子代理分配建议</span>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={onOpenJoinModal}
                className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px] inline-flex items-center gap-1"
                style={{
                  backgroundColor: 'var(--mx-accent-tint)',
                  borderColor: 'var(--mx-accent)',
                  color: 'var(--mx-accent-text)',
                }}
              >
                <Link2 size={11} />
                <span>外部会话接入口令</span>
              </button>
              <button
                type="button"
                onClick={onOpenAddWorker}
                className="h-6 px-2 rounded-[3px] border mx-mono text-[10.5px]"
                style={{
                  backgroundColor: 'var(--mx-surface-raised)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-primary)',
                }}
              >
                + 按建议添加 Worker
              </button>
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-2">
            {detail.quota_recommendations.map((rec: AiQuotaRoleRecommendation) => (
              <div
                key={rec.role}
                className="p-2.5 rounded-[4px] border space-y-1 text-[11px]"
                style={{
                  backgroundColor: 'var(--mx-surface-inset)',
                  borderColor: 'var(--mx-border-subtle)',
                }}
              >
                <div className="flex items-center justify-between gap-1 mx-mono">
                  <span className="font-semibold truncate" style={{ color: 'var(--mx-text-primary)' }}>
                    {rec.role_label.split(' ')[0]}
                  </span>
                  {rec.remaining_pct != null && (
                    <span
                      className="px-1.5 py-[0.5px] rounded-[2px] text-[10px]"
                      style={{
                        backgroundColor: 'var(--mx-ok-tint)',
                        color: 'var(--mx-ok-text)',
                      }}
                    >
                      剩 {rec.remaining_pct.toFixed(0)}%
                    </span>
                  )}
                </div>
                <div className="mx-mono text-[11px] truncate" style={{ color: 'var(--mx-accent-text)' }}>
                  {rec.recommended_node || 'auto'} · {rec.recommended_model}
                </div>
                {rec.avoided_nodes.length > 0 && (
                  <div className="mx-mono text-[10px] truncate" style={{ color: 'var(--mx-warn-text)' }}>
                    已避开: {rec.avoided_nodes.map((a) => `${a.node_id}(${a.remaining_pct != null ? `${a.remaining_pct.toFixed(1)}%` : '受限'})`).join(', ')}
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* 四泳道可视化阶段看板 */}
      <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3 items-start">
        {/* Lane 1 */}
        <div
          className="rounded-[4px] border overflow-hidden"
          style={{ backgroundColor: 'var(--mx-surface)', borderColor: 'var(--mx-border-default)' }}
        >
          <div className="px-3 py-2 border-b flex items-center justify-between mx-mono text-[11px]" style={{ borderColor: 'var(--mx-border-subtle)' }}>
            <span className="font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
              1. 主控 & 外部接入会话
            </span>
            <span style={{ color: 'var(--mx-text-tertiary)' }}>{lanePeers.length}</span>
          </div>
          <div className="p-2.5 space-y-2 max-h-[580px] overflow-y-auto">
            {lanePeers.map((m) => renderKanbanMemberCard(m, 'peer'))}
            {!isCompletedSwarm && (
              <button
                type="button"
                onClick={onOpenJoinModal}
                className="w-full py-2 px-2.5 rounded-[4px] border border-dashed mx-mono text-[11px] inline-flex items-center justify-center gap-1.5 hover:opacity-90"
                style={{
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-accent-text)',
                }}
              >
                <MessageSquarePlus size={12} />
                <span>接入外部新会话 (Codex / Claude / AGY)</span>
              </button>
            )}
          </div>
        </div>

        {/* Lane 2 */}
        <div
          className="rounded-[4px] border overflow-hidden"
          style={{ backgroundColor: 'var(--mx-surface)', borderColor: 'var(--mx-border-default)' }}
        >
          <div className="px-3 py-2 border-b flex items-center justify-between mx-mono text-[11px]" style={{ borderColor: 'var(--mx-border-subtle)' }}>
            <span className="font-semibold" style={{ color: 'var(--mx-ok-text)' }}>
              2. 执行中 (Working Worktrees)
            </span>
            <span style={{ color: 'var(--mx-text-tertiary)' }}>{laneExecuting.length}</span>
          </div>
          <div className="p-2.5 space-y-2 max-h-[580px] overflow-y-auto">
            {laneExecuting.length === 0 ? (
              <div className="p-6 text-center mx-mono text-[11px]" style={{ color: 'var(--mx-text-tertiary)' }}>
                {isCompletedSwarm
                  ? '工作群已结项归档（0 Token 静态只读）'
                  : '当前无运行中后台回合（0 Token 休眠待命）'}
              </div>
            ) : (
              laneExecuting.map((m) => renderKanbanMemberCard(m, 'exec'))
            )}
          </div>
        </div>

        {/* Lane 3 */}
        <div
          className="rounded-[4px] border overflow-hidden"
          style={{ backgroundColor: 'var(--mx-surface)', borderColor: 'var(--mx-border-default)' }}
        >
          <div className="px-3 py-2 border-b flex items-center justify-between mx-mono text-[11px]" style={{ borderColor: 'var(--mx-border-subtle)' }}>
            <span className="font-semibold" style={{ color: 'var(--mx-warn-text)' }}>
              3. 待审阅 Diff / 阻塞拦截
            </span>
            <span style={{ color: 'var(--mx-text-tertiary)' }}>{laneReviewBlocked.length}</span>
          </div>
          <div className="p-2.5 space-y-2 max-h-[580px] overflow-y-auto">
            {laneReviewBlocked.length === 0 ? (
              <div className="p-6 text-center mx-mono text-[11px]" style={{ color: 'var(--mx-text-tertiary)' }}>
                {isCompletedSwarm
                  ? '工作群已结项，无待处理阻塞项'
                  : '无待合入切片或配额阻塞项'}
              </div>
            ) : (
              laneReviewBlocked.map((m) => renderKanbanMemberCard(m, 'review'))
            )}
          </div>
        </div>

        {/* Lane 4 */}
        <div
          className="rounded-[4px] border overflow-hidden"
          style={{ backgroundColor: 'var(--mx-surface)', borderColor: 'var(--mx-border-default)' }}
        >
          <div className="px-3 py-2 border-b flex items-center justify-between mx-mono text-[11px]" style={{ borderColor: 'var(--mx-border-subtle)' }}>
            <span className="font-semibold" style={{ color: 'var(--mx-accent-text)' }}>
              4. 已合入 & 关键里程碑
            </span>
            <span style={{ color: 'var(--mx-text-tertiary)' }}>
              {mergedMembers.length + completedArchivedWorkers.length + milestonePosts.length}
            </span>
          </div>
          <div className="p-2.5 space-y-2 max-h-[580px] overflow-y-auto">
            {mergedMembers.map((mm) => (
              <div
                key={`merged-${mm.name}`}
                className="p-2.5 rounded-[4px] border space-y-1 mx-mono text-[11px]"
                style={{
                  backgroundColor: 'var(--mx-ok-tint)',
                  borderColor: 'rgb(var(--mx-ok-rgb) / 0.35)',
                }}
              >
                <div className="flex items-center justify-between">
                  <span className="font-semibold" style={{ color: 'var(--mx-ok-text)' }}>
                    @{mm.name} 已合入
                  </span>
                  <span style={{ color: 'var(--mx-text-secondary)' }}>
                    {mm.merged_commit?.slice(0, 8)}
                  </span>
                </div>
                <div className="text-[10px] truncate" style={{ color: 'var(--mx-text-secondary)' }}>
                  {mm.owned_paths.join(', ') || mm.provider_model}
                </div>
              </div>
            ))}

            {completedArchivedWorkers.map((cw) => {
              const lastPost = latestPostByAuthor[cw.name];
              return (
                <div
                  key={`archived-${cw.name}`}
                  className="p-2.5 rounded-[4px] border space-y-1 mx-mono text-[11px]"
                  style={{
                    backgroundColor: 'var(--mx-surface-inset)',
                    borderColor: 'var(--mx-border-subtle)',
                  }}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold truncate" style={{ color: 'var(--mx-text-primary)' }}>
                      @{cw.name} ({cw.role})
                    </span>
                    <button
                      type="button"
                      onClick={() => onInspectMember(cw.name)}
                      className="px-1.5 py-[0.5px] rounded-[2px] border text-[10px] hover:opacity-85 shrink-0"
                      style={{
                        backgroundColor: 'var(--mx-surface)',
                        borderColor: 'var(--mx-border-default)',
                        color: 'var(--mx-text-secondary)',
                      }}
                    >
                      完结归档{lastPost ? ` · #${lastPost.seq}` : ''}
                    </button>
                  </div>
                  <div className="text-[10px] truncate" style={{ color: 'var(--mx-text-tertiary)' }}>
                    {cw.owned_paths.join(', ') || cw.provider_model || cw.agent_kind}
                  </div>
                </div>
              );
            })}

            {milestonePosts.map((mp) => (
              <button
                key={`ms-${mp.seq}`}
                type="button"
                onClick={() => onJumpToPostInStream(mp.seq)}
                className="w-full text-left p-2.5 rounded-[4px] border space-y-1 hover:opacity-90"
                style={{
                  backgroundColor: 'var(--mx-surface-raised)',
                  borderColor: 'var(--mx-border-subtle)',
                }}
              >
                <div className="flex items-center justify-between mx-mono text-[10.5px]">
                  <span style={{ color: 'var(--mx-accent-text)' }}>
                    #{mp.seq} @{mp.author}
                  </span>
                  <span
                    className="px-1.5 py-[0.5px] rounded-[2px] text-[9.5px]"
                    style={{
                      backgroundColor:
                        mp.tag === '[done]' ? 'var(--mx-ok-tint)' : 'var(--mx-accent-tint)',
                      color: mp.tag === '[done]' ? 'var(--mx-ok-text)' : 'var(--mx-accent-text)',
                    }}
                  >
                    {(mp.tag || 'CONTRACT').toUpperCase()}
                  </span>
                </div>
                <div className="text-[11.5px] line-clamp-3 break-words" style={{ color: 'var(--mx-text-primary)' }}>
                  {mp.body.replace(/^\[(checkpoint|done|merged)\]\s*/i, '').slice(0, 180)}
                </div>
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
};

/* ============================================================================
 * 5. 外部新会话一键接入“工作群”弹窗 (WorkgroupJoinModal)
 * ========================================================================== */

function formatIdleAgeZh(sec: number): string {
  if (!Number.isFinite(sec) || sec < 60) return '刚刚';
  if (sec < 3600) return `${Math.floor(sec / 60)}m`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ${Math.floor((sec % 3600) / 60)}m`;
  return `${Math.floor(sec / 86400)}d ${Math.floor((sec % 86400) / 3600)}h`;
}

export interface WorkgroupJoinModalProps {
  open: boolean;
  swarm: SwarmSummary | null;
  coordinatorPresence?: SwarmCoordinatorPresence;
  onClose: () => void;
  copiedKey: string | null;
  onCopy: (key: string, text: string) => void;
}

export const WorkgroupJoinModal: React.FC<WorkgroupJoinModalProps> = ({
  open,
  swarm,
  coordinatorPresence,
  onClose,
  copiedKey,
  onCopy,
}) => {
  const [peerRole, setPeerRole] = useState<'verifier' | 'author' | 'researcher' | 'visual-verifier'>('verifier');
  const [peerHandle, setPeerHandle] = useState<string>('');
  const [takeoverMode, setTakeoverMode] = useState<'auto' | 'never' | 'takeover'>('auto');
  const [forceTakeover, setForceTakeover] = useState<boolean>(false);

  useEffect(() => {
    if (open) {
      setTakeoverMode('auto');
      setForceTakeover(false);
      setPeerHandle('');
      setPeerRole('verifier');
    }
  }, [open, swarm?.swarm_id]);

  if (!open || !swarm) return null;

  const isCoordOnline = coordinatorPresence ? coordinatorPresence.is_online : true;
  const idleLabel = coordinatorPresence ? formatIdleAgeZh(coordinatorPresence.idle_sec) : '刚刚';
  const rawCleanHandle = peerHandle.trim().toLowerCase();
  const reservedJoinHandles = new Set([
    'coordinator',
    'coordinator-force',
    'auto',
    'peer',
    'system',
    'monitor',
    'all',
  ]);
  const handleError =
    takeoverMode === 'takeover' || !rawCleanHandle
      ? null
      : reservedJoinHandles.has(rawCleanHandle) || rawCleanHandle.startsWith('claim:')
      ? '不能使用系统保留名或接管哨兵 (coordinator / auto / peer / claim:... 等)'
      : !/^[a-z0-9][a-z0-9_-]{0,23}$/.test(rawCleanHandle)
      ? '昵称需以小写字母或数字开头，仅含 a-z、0-9、_、-（最长 24 字符）'
      : null;
  const cleanHandle = handleError ? '' : rawCleanHandle;
  const useForce = takeoverMode === 'takeover' && (!isCoordOnline ? false : forceTakeover);

  const coordSentinelName = useForce ? 'coordinator-force' : 'coordinator';
  const neverEffectiveName = cleanHandle || 'peer';
  const handleArg =
    takeoverMode === 'takeover'
      ? `, "name": "${coordSentinelName}"`
      : takeoverMode === 'never'
      ? `, "name": "${neverEffectiveName}"`
      : cleanHandle
      ? `, "name": "${cleanHandle}"`
      : '';
  const handlePromptNote =
    takeoverMode !== 'takeover' && cleanHandle ? `，指定群昵称 name="${cleanHandle}"` : '';
  const modeMcpArg =
    takeoverMode === 'takeover'
      ? `, "takeover": true${useForce ? ', "force": true' : ''}`
      : takeoverMode === 'never'
      ? `, "takeover_mode": "never"`
      : '';
  const cliAsArg =
    takeoverMode === 'takeover'
      ? ` --as ${coordSentinelName}`
      : takeoverMode === 'never'
      ? ` --as ${neverEffectiveName}`
      : cleanHandle
      ? ` --as ${cleanHandle}`
      : '';
  const mcpRoleVal = takeoverMode === 'takeover' ? 'coordinator' : peerRole;

  const naturalPrompt =
    takeoverMode === 'takeover'
      ? `请调用 matrix-swarm 接入并接管工作群 ${swarm.swarm_id}（项目: ${swarm.project}，主题:「${swarm.title}」）的总控席位（action="join", swarm_id="${swarm.swarm_id}", name="${coordSentinelName}"），阅读返回的 join_digest 黑板上下文，以 @coordinator 身份继续统筹调度。`
      : takeoverMode === 'never'
      ? `请调用 matrix-swarm 以对等协作者身份接入工作群 ${swarm.swarm_id}（项目: ${swarm.project}，action="join", swarm_id="${swarm.swarm_id}", role="${peerRole}", name="${neverEffectiveName}"），阅读 join_digest 后把我们当前会话的发现同步到黑板（保持原总控不变）。`
      : cleanHandle
      ? `请调用 matrix-swarm 以指定对等昵称 @${cleanHandle} 接入工作群 ${swarm.swarm_id}（项目: ${swarm.project}，action="join", swarm_id="${swarm.swarm_id}", role="${peerRole}", name="${cleanHandle}"），阅读 join_digest 并同步我们的讨论结论。`
      : `请调用 matrix-swarm 接入工作群 ${swarm.swarm_id}（项目: ${swarm.project}，主题:「${swarm.title}」，action="join", swarm_id="${swarm.swarm_id}", role="${peerRole}"）：若原总控仍在线则作为对等席位共创，若原总控已离线则自动接管 @coordinator，阅读 join_digest 并同步我们的讨论结论。`;
  const fuzzyPrompt =
    takeoverMode === 'takeover'
      ? `请用 matrix-swarm 查找并接管「${swarm.project}」项目工作群的总控席位（action="join", query="${swarm.project}", name="${coordSentinelName}"），先看黑板最新进展再继续统筹。`
      : takeoverMode === 'never'
      ? `请用 matrix-swarm 查找并以对等协作者身份接入「${swarm.project}」项目工作群（action="join", query="${swarm.project}", role="${peerRole}", name="${neverEffectiveName}"），保持原总控不变并同步我们的结论。`
      : `请用 matrix-swarm 查找并接入「${swarm.project}」项目的活跃工作群（action="join", query="${swarm.project}", role="${peerRole}"${handlePromptNote}），先看黑板最新进展再同步我们的结论。`;
  const mcpSnippet =
    takeoverMode === 'takeover'
      ? `swarm({ "action": "join", "swarm_id": "${swarm.swarm_id}"${handleArg}${modeMcpArg} })`
      : `swarm({ "action": "join", "swarm_id": "${swarm.swarm_id}", "role": "${mcpRoleVal}"${handleArg}${modeMcpArg} })`;
  const cliSnippet =
    takeoverMode === 'takeover'
      ? `matrix-swarm join ${swarm.swarm_id}${cliAsArg} --intro "新总控已接手..."`
      : `matrix-swarm join ${swarm.swarm_id} --role ${peerRole}${cliAsArg} --intro "来自外部会话的同步结论..."`;

  const subtitleText =
    takeoverMode === 'takeover'
      ? '显式接管模式：新会话将递增总控代际 (epoch) 并接替 @coordinator 门铃、阶段归档与结项权限。'
      : takeoverMode === 'never'
      ? '纯对等协作模式：无论原总控是否在线，均分配独立身份进群共创，绝不改动原 @coordinator 席位。'
      : '智能自适应模式：原总控在线时自动分配对等身份防抢占；原总控离线 (>10m) 时自动平滑接管 @coordinator。';

  const statusActionHint =
    takeoverMode === 'takeover'
      ? isCoordOnline
        ? useForce
          ? '已勾选 force=true：执行后将立即强制夺取总控席位并令原会话退位'
          : '原总控当前在线，未勾选 force=true 时中枢将以 409 拦截防误抢占'
        : '原总控已离线，执行后将直接平滑接管 @coordinator'
      : takeoverMode === 'never'
      ? '当前已锁定对等协作模式，进群不会触碰原总控席位'
      : cleanHandle
      ? `已指定自定义昵称 @${cleanHandle}，将以对等协作者身份进群`
      : isCoordOnline
      ? '当前进群将自动分配独立对等身份防抢占'
      : '当前进群将自动平滑接管 @coordinator 席位';

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4"
      style={{ backgroundColor: 'var(--mx-scrim)' }}
      onClick={onClose}
    >
      <div
        className="w-full max-w-2xl max-h-[88vh] overflow-y-auto rounded-[6px] border p-4 space-y-3"
        style={{
          backgroundColor: 'var(--mx-surface)',
          borderColor: 'var(--mx-border-default)',
        }}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between">
          <div>
            <div className="mx-mono text-[13px] font-semibold" style={{ color: 'var(--mx-text-primary)' }}>
              让任意外部新会话接入当前“工作群” ({swarm.swarm_id})
            </div>
            <div className="text-[11.5px] mt-0.5" style={{ color: 'var(--mx-text-secondary)' }}>
              {subtitleText}
            </div>
          </div>
          <button type="button" onClick={onClose} style={{ color: 'var(--mx-text-tertiary)' }}>
            <X size={15} />
          </button>
        </div>

        {coordinatorPresence && (
          <div
            className="px-2.5 py-2 rounded-[4px] border mx-mono text-[11px] flex flex-wrap items-center justify-between gap-2"
            style={{
              backgroundColor:
                takeoverMode === 'takeover' && isCoordOnline && useForce
                  ? 'var(--mx-warn-tint)'
                  : isCoordOnline
                  ? 'var(--mx-ok-tint)'
                  : 'var(--mx-warn-tint)',
              borderColor:
                takeoverMode === 'takeover' && isCoordOnline && useForce
                  ? 'var(--mx-warn)'
                  : isCoordOnline
                  ? 'rgb(var(--mx-ok-rgb) / 0.35)'
                  : 'var(--mx-warn)',
              color:
                takeoverMode === 'takeover' && isCoordOnline && useForce
                  ? 'var(--mx-warn-text)'
                  : isCoordOnline
                  ? 'var(--mx-ok-text)'
                  : 'var(--mx-warn-text)',
            }}
          >
            <span>
              当前总控 @coordinator ({coordinatorPresence.node_id}/{coordinatorPresence.agent_kind} · EPOCH #{coordinatorPresence.epoch})：
              {coordinatorPresence.listening
                ? ' 正在长轮询实时监听门铃'
                : coordinatorPresence.pending_attach
                ? ` 待 @${coordinatorPresence.pending_from || '新总控'} 窗口首次响应接手`
                : isCoordOnline
                ? ` 在线活跃（${idleLabel} 前心跳）`
                : ` 已离线静默 ${idleLabel}`}
              {' — '}
              {statusActionHint}
            </span>
          </div>
        )}

        <div className="space-y-2 text-[11.5px]">
          <div className="flex flex-wrap items-end justify-between gap-2">
            <div className="flex-1 min-w-[240px]">
              <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                总控接管策略 (takeover_mode)
              </label>
              <select
                value={takeoverMode}
                onChange={(e) => {
                  const next = e.target.value as typeof takeoverMode;
                  setTakeoverMode(next);
                  if (next !== 'takeover') setForceTakeover(false);
                }}
                className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                style={{
                  backgroundColor: 'var(--mx-surface-inset)',
                  borderColor: 'var(--mx-border-default)',
                  color: 'var(--mx-text-primary)',
                }}
              >
                <option value="auto">auto (推荐 · 原总控在线则对等协作，已离线则自动接管)</option>
                <option value="never">never (仅作为对等协作者进群，保持原总控不变)</option>
                <option value="takeover">takeover (立即显式接管 @coordinator 总控席位)</option>
              </select>
            </div>
            {takeoverMode === 'takeover' && isCoordOnline && (
              <label
                className="h-8 px-2.5 rounded-[4px] border mx-mono text-[11px] inline-flex items-center gap-1.5 cursor-pointer select-none"
                style={{
                  backgroundColor: forceTakeover ? 'var(--mx-warn-tint)' : 'var(--mx-surface-inset)',
                  borderColor: forceTakeover ? 'var(--mx-warn)' : 'var(--mx-border-default)',
                  color: forceTakeover ? 'var(--mx-warn-text)' : 'var(--mx-text-secondary)',
                }}
              >
                <input
                  type="checkbox"
                  checked={forceTakeover}
                  onChange={(e) => setForceTakeover(e.target.checked)}
                />
                <span>确认强制顶替在线总控 (force=true)</span>
              </label>
            )}
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
            <div>
              <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                外部会话进群角色
              </label>
              {takeoverMode === 'takeover' ? (
                <input
                  type="text"
                  disabled
                  value="coordinator (总控调度席位)"
                  className="w-full h-8 px-2 rounded-[4px] border mx-mono opacity-60 cursor-not-allowed"
                  style={{
                    backgroundColor: 'var(--mx-surface-inset)',
                    borderColor: 'var(--mx-border-default)',
                    color: 'var(--mx-text-secondary)',
                  }}
                />
              ) : (
                <select
                  value={peerRole}
                  onChange={(e) => setPeerRole(e.target.value as typeof peerRole)}
                  className="w-full h-8 px-2 rounded-[4px] border mx-mono"
                  style={{
                    backgroundColor: 'var(--mx-surface-inset)',
                    borderColor: 'var(--mx-border-default)',
                    color: 'var(--mx-text-primary)',
                  }}
                >
                  <option value="verifier">verifier (代码/方案联合审查 · 只读安全)</option>
                  <option value="researcher">researcher (调研讨论协作者 · 只读)</option>
                  <option value="visual-verifier">visual-verifier (UI/交互审查协作者)</option>
                  <option value="author">author (联合编码执行者)</option>
                </select>
              )}
            </div>
            <div>
              <label className="block mb-1" style={{ color: 'var(--mx-text-secondary)' }}>
                自定义群昵称 (留空自动命名)
              </label>
              <input
                type="text"
                value={takeoverMode === 'takeover' ? '@coordinator' : peerHandle}
                disabled={takeoverMode === 'takeover'}
                onChange={(e) => setPeerHandle(e.target.value)}
                placeholder="如 codex-peer / claude-arch (可选)"
                className={`w-full h-8 px-2 rounded-[4px] border mx-mono ${
                  takeoverMode === 'takeover' ? 'opacity-60 cursor-not-allowed' : ''
                }`}
                style={{
                  backgroundColor: 'var(--mx-surface-inset)',
                  borderColor: handleError ? 'var(--mx-crit)' : 'var(--mx-border-default)',
                  color:
                    takeoverMode === 'takeover'
                      ? 'var(--mx-text-secondary)'
                      : 'var(--mx-text-primary)',
                }}
              />
              {handleError && (
                <div className="mt-1 mx-mono text-[10.5px]" style={{ color: 'var(--mx-crit-text)' }}>
                  {handleError}
                </div>
              )}
            </div>
          </div>
        </div>

        <div className="space-y-2.5 text-[12px]">
          {[
            {
              key: 'join-natural',
              badge: '推荐 · 直接粘贴到外部聊天框',
              label: '1. 精确工作群接入口令（自动拉取里程碑摘要 + 同步讨论结论）',
              cmd: naturalPrompt,
            },
            {
              key: 'join-fuzzy',
              badge: '免记 ID',
              label: '2. 按项目名模糊口令（适合随口让新会话按项目名进群）',
              cmd: fuzzyPrompt,
            },
            {
              key: 'join-mcp',
              badge: 'MCP 直调',
              label: '3. 标准 MCP 工具调用参数',
              cmd: mcpSnippet,
            },
            {
              key: 'join-cli',
              badge: 'Shell CLI',
              label: '4. 终端命令行一键接入并发言（无需重启旧会话 MCP）',
              cmd: cliSnippet,
            },
          ].map((item) => (
            <div key={item.key} className="space-y-1">
              <div className="flex items-center justify-between gap-2">
                <span className="font-medium text-[11.5px]" style={{ color: 'var(--mx-text-primary)' }}>
                  {item.label}
                </span>
                <span
                  className="mx-mono text-[10px] px-1.5 py-[0.5px] rounded-[2px]"
                  style={{
                    backgroundColor: 'var(--mx-accent-tint)',
                    color: 'var(--mx-accent-text)',
                  }}
                >
                  {item.badge}
                </span>
              </div>
              <div
                className="p-2.5 rounded-[4px] border mx-mono text-[11px] flex items-start justify-between gap-2"
                style={{
                  backgroundColor: 'var(--mx-terminal)',
                  borderColor: 'var(--mx-border-default)',
                  color: '#2DD4E6',
                }}
              >
                <code className="whitespace-pre-wrap break-all leading-[1.45]">{item.cmd}</code>
                <button
                  type="button"
                  disabled={Boolean(handleError)}
                  onClick={() => onCopy(item.key, item.cmd)}
                  className="px-2 py-1 rounded border inline-flex items-center gap-1 hover:opacity-85 disabled:opacity-45 disabled:cursor-not-allowed shrink-0 text-[10.5px]"
                  style={{
                    backgroundColor: 'var(--mx-surface)',
                    borderColor: 'var(--mx-border-subtle)',
                    color: 'var(--mx-text-primary)',
                  }}
                >
                  {copiedKey === item.key ? <Check size={12} /> : <Copy size={12} />}
                  <span>{copiedKey === item.key ? '已复制' : '复制'}</span>
                </button>
              </div>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
};

/* ============================================================================
 * 6. 顶栏视图模式切换胶囊 (Cockpit vs Visual Kanban) & 节点额度速查辅助
 * ========================================================================== */

export const SwarmViewModeToggle: React.FC<{
  mode: SwarmBoardViewMode;
  onChange: (m: SwarmBoardViewMode) => void;
}> = ({ mode, onChange }) => (
  <div
    className="h-7 p-0.5 rounded-[4px] border inline-flex items-center mx-mono text-[11px]"
    style={{
      backgroundColor: 'var(--mx-surface-inset)',
      borderColor: 'var(--mx-border-default)',
    }}
  >
    <button
      type="button"
      onClick={() => onChange('cockpit')}
      className="h-full px-2 rounded-[3px] inline-flex items-center gap-1 transition-colors"
      style={{
        backgroundColor: mode === 'cockpit' ? 'var(--mx-accent-tint)' : 'transparent',
        color: mode === 'cockpit' ? 'var(--mx-accent-text)' : 'var(--mx-text-secondary)',
      }}
      title="三栏协同黑板：TL;DR 态势速览、回合折叠阅读流与成员工作区管理"
    >
      <LayoutList size={12} />
      <span>分栏黑板</span>
    </button>
    <button
      type="button"
      onClick={() => onChange('timeline')}
      className="h-full px-2 rounded-[3px] inline-flex items-center gap-1 transition-colors"
      style={{
        backgroundColor: mode === 'timeline' ? 'var(--mx-accent-tint)' : 'transparent',
        color: mode === 'timeline' ? 'var(--mx-accent-text)' : 'var(--mx-text-secondary)',
      }}
      title="多泳道过程时序图：按时间轴直观还原跨成员派单、审查、NO-GO/GO 因果流"
    >
      <GitCommitHorizontal size={12} />
      <span>过程时序图</span>
    </button>
    <button
      type="button"
      onClick={() => onChange('kanban')}
      className="h-full px-2 rounded-[3px] inline-flex items-center gap-1 transition-colors"
      style={{
        backgroundColor: mode === 'kanban' ? 'var(--mx-accent-tint)' : 'transparent',
        color: mode === 'kanban' ? 'var(--mx-accent-text)' : 'var(--mx-text-secondary)',
      }}
      title="四列阶段看板：按统筹席位、执行中、待审阻塞与已合入里程碑浏览"
    >
      <Columns size={12} />
      <span>阶段看板</span>
    </button>
  </div>
);

export function buildQuotaMapFromBindings(
  bindings: AiQuotaNodeBinding[],
  pctByAccountId: Record<string, number | null>
): Record<string, number | null> {
  const out: Record<string, number | null> = {};
  for (const b of bindings) {
    out[`${b.node_id}:${b.provider.toLowerCase()}`] = pctByAccountId[b.account_id] ?? null;
  }
  return out;
}

export const NodeQuotaHintStrip: React.FC<{
  selectedNode: string;
  quotaByNodeProv: Record<string, number | null>;
}> = ({ selectedNode, quotaByNodeProv }) => {
  if (selectedNode === 'auto') {
    return (
      <div
        className="px-2.5 py-1.5 rounded-[4px] border mx-mono text-[10.5px] flex items-center gap-1.5"
        style={{
          backgroundColor: 'var(--mx-ok-tint)',
          borderColor: 'rgb(var(--mx-ok-rgb) / 0.35)',
          color: 'var(--mx-ok-text)',
        }}
      >
        <Sparkles size={12} />
        <span>智能选路已开启：中枢将按实时在线状态与剩余额度自动派单，严格避开 &lt;3% 耗尽节点。</span>
      </div>
    );
  }

  const items = (['antigravity', 'codex', 'claude'] as const)
    .map((p) => ({ provider: p, pct: quotaByNodeProv[`${selectedNode}:${p}`] }))
    .filter((x) => x.pct !== undefined);

  if (items.length === 0) return null;
  const hasLow = items.some((x) => x.pct != null && x.pct < 3);

  return (
    <div
      className="px-2.5 py-1.5 rounded-[4px] border mx-mono text-[10.5px] flex flex-wrap items-center justify-between gap-2"
      style={{
        backgroundColor: hasLow ? 'var(--mx-warn-tint)' : 'var(--mx-surface-inset)',
        borderColor: hasLow ? 'var(--mx-warn)' : 'var(--mx-border-subtle)',
        color: 'var(--mx-text-secondary)',
      }}
    >
      <span className="inline-flex items-center gap-1">
        {hasLow && <AlertTriangle size={12} style={{ color: 'var(--mx-warn-text)' }} />}
        <span>节点 {selectedNode} 实时剩余额度:</span>
      </span>
      <div className="flex flex-wrap items-center gap-2">
        {items.map((it) => (
          <span
            key={it.provider}
            style={{
              color:
                it.pct != null && it.pct < 3
                  ? 'var(--mx-crit-text)'
                  : it.pct != null && it.pct < 15
                  ? 'var(--mx-warn-text)'
                  : 'var(--mx-ok-text)',
            }}
          >
            {it.provider}: {it.pct != null ? `${it.pct.toFixed(1)}%` : '—'}
          </span>
        ))}
      </div>
    </div>
  );
};
